"""Opt-in loopback HTTP benchmark. Use only local checkouts and synthetic inputs."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from hashlib import sha256
from http.client import HTTPConnection
import json
from math import ceil
import os
from pathlib import Path
import secrets
import socket
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
from time import perf_counter_ns

from run_spring_wire_contract import wait_for_fastapi


ROOT = Path(__file__).resolve().parents[1]
SEARCH = "/api/v1/ai/search/rag"
SOURCE = "/api/v1/ai/policies/source"
RECOMMEND = "/api/v1/ai/common-spaces/recommendations"
TEXT = "입주검증자료 회의실은 두 시간씩 예약할 수 있습니다."
QUERY = {"prompt": "입주검증자료"}
REFERENCE = {"slots": {"path": "tenant/resident.txt", "revision": sha256(TEXT.encode()).hexdigest(), "entry": 0}}


@contextmanager
def serve(checkout, root, token):
    env = dict(os.environ, RAG_SOURCE_DIR=str(root), RAG_MANIFEST_PATH=str(root.parent / "manifest.json"),
               MILVUS_URI="", SPRING_BASE_URL="", ACTION_WEBHOOK_URL="", AI_INTERNAL_TOKEN=token,
               LLM_PROVIDER="openai", OPENAI_API_KEY="", PYTHONDONTWRITEBYTECODE="1")
    with socket.socket() as listener:
        # Avoid delayed ACKs between the response headers and body on a passed TCP socket.
        listener.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        fd = listener.fileno()
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--fd", str(fd),
             "--lifespan", "off", "--log-level", "warning", "--no-access-log"],
            pass_fds=(fd,), cwd=checkout, env=env, stdout=subprocess.DEVNULL,
        )
        try:
            wait_for_fastapi(server, f"http://127.0.0.1:{port}")
            yield port
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()


def fixtures(root):
    (root / "tenant").mkdir(parents=True)
    (root / "admin").mkdir()
    (root / "admin/operations.txt").write_text("입주검증자료 관리자 전용", encoding="utf-8")
    for index in range(48):
        (root / f"notice{index}.txt").write_text(f"일반 공지 {index} 회의실 사용 예절", encoding="utf-8")
    (root.parent / "manifest.json").write_text("{}", encoding="utf-8")
    policy = root / REFERENCE["slots"]["path"]
    policy.write_text(TEXT, encoding="utf-8")
    return policy


def requests():
    for count in (5, 50):
        items = [{"space_id": i, "building_id": 1, "space_name": f"회의실 {i}", "capacity": 8,
                  "available_slots": [{"start_at": f"2099-01-01T{h:02}:00", "end_at": f"2099-01-01T{h+2:02}:00"}
                                      for h in (8, 14, 16, 18)]} for i in range(1, count + 1)]
        payload = {"userId": "fixture-tenant", "slots": {"date": "2099-01-01", "items": items, "usage_pattern": "evening"}}
        yield f"recommend_{count}", RECOMMEND, payload
    yield "policy_search", SEARCH, QUERY
    yield "policy_source", SOURCE, REFERENCE


def post(client, path, payload, headers, expected=200):
    start = perf_counter_ns()
    client.request("POST", path, payload, {"Content-Type": "application/json", **headers})
    response = client.getresponse()
    body = response.read()
    elapsed = (perf_counter_ns() - start) / 1e6
    if response.status != expected:
        raise AssertionError(f"{path} returned {response.status}, expected {expected}")
    return body, elapsed


def verify(path, payload, body):
    data = json.loads(body)
    if path == RECOMMEND:
        expected = [{"space_id": item["space_id"], "building_id": 1, "space_name": item["space_name"],
                     **item["available_slots"][-1]} for item in payload["slots"]["items"][:3]]
        if data["metadata"]["recommendations"] != expected:
            raise AssertionError("Expected the first three available evening slots")
    elif path == SOURCE:
        if data["answer"] != TEXT:
            raise AssertionError("Wrong source text")
    else:
        sources = data["metadata"]["policy_sources"]
        if len(sources) != 1 or any(sources[0][k] != v for k, v in REFERENCE["slots"].items()):
            raise AssertionError("Search returned an unexpected source or revision")
        if TEXT not in data["answer"] or "관리자 전용" in data["answer"]:
            raise AssertionError("Tenant search returned the wrong audience")


def verify_access(client, headers, policy):
    def check_hidden(auth):
        data = json.loads(post(client, SEARCH, json.dumps(QUERY), auth)[0])
        if data["metadata"]["policy_sources"] or TEXT in data["answer"] or "관리자 전용" in data["answer"]:
            raise AssertionError("A hidden source appeared in search")
        post(client, SOURCE, json.dumps(REFERENCE), auth, 404)

    check_hidden({})
    check_hidden({"X-Policy-Role": "admin"})
    try:
        policy.write_text("개정된 문서", encoding="utf-8")
        post(client, SOURCE, json.dumps(REFERENCE), headers, 409)
        policy.unlink()
        check_hidden(headers)
    finally:
        policy.write_text(TEXT, encoding="utf-8")


def measure(port, path, payload, headers, reference, concurrency, batch_size):
    ready = Barrier(concurrency, timeout=20)

    def worker():
        with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as client:
            if post(client, path, payload, headers)[0] != reference:
                raise AssertionError("Warm-up response changed")
            ready.wait()
            times = []
            for _ in range(batch_size // concurrency):
                body, elapsed = post(client, path, payload, headers)
                if body != reference:
                    raise AssertionError(f"{path} response changed during measurement")
                times.append(elapsed)
            return times

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(worker) for _ in range(concurrency)]
        return [ms for result in futures for ms in result.result()]


def benchmark(ports, headers, policy, batch_size):
    results = []
    for name, path, payload in requests():
        encoded = json.dumps(payload, ensure_ascii=False).encode()
        bodies = set()
        for port in ports.values():
            with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as client:
                body, _ = post(client, path, encoded, headers)
                verify(path, payload, body)
                bodies.add(body)
                for _ in range(16):
                    if post(client, path, encoded, headers)[0] != body:
                        raise AssertionError(f"{name} warm-up returned inconsistent responses")
        if len(bodies) != 1:
            raise AssertionError(f"{name} responses differ between checkouts")
        reference = bodies.pop()
        for concurrency in (1, 8):
            samples = {version: [] for version in ports}
            for lap in range(4):
                for version in reversed(ports) if lap % 2 else ports:
                    samples[version].extend(measure(ports[version], path, encoded, headers, reference,
                                                    concurrency, batch_size))
            for version, times in samples.items():
                results.append({"case": name, "version": version, "concurrency": concurrency, "requests": len(times),
                                "p50_ms": round(median(times), 3),
                                "p95_ms": round(sorted(times)[ceil(len(times) * 0.95) - 1], 3),
                                "response_sha256": sha256(reference).hexdigest()})
    for port in ports.values():
        with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as client:
            verify_access(client, headers, policy)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, help="Optional second checkout to compare on alternating runs")
    parser.add_argument("--batch-size", type=int, default=40, help="Requests per round, divisible by eight")
    args = parser.parse_args()
    if args.batch_size <= 0 or args.batch_size % 8:
        parser.error("--batch-size must be a positive multiple of eight")
    with TemporaryDirectory(prefix="uniplace-benchmark-") as scratch, ExitStack() as stack:
        root = Path(scratch) / "policies"
        policy = fixtures(root)
        token = secrets.token_hex(32)
        headers = {"X-Policy-Role": "tenant", "X-Internal-Token": token}
        ports = {}
        if args.baseline:
            ports["baseline"] = stack.enter_context(serve(args.baseline.resolve(), root, token))
        ports["current"] = stack.enter_context(serve(ROOT, root, token))
        print(json.dumps(benchmark(ports, headers, policy, args.batch_size), indent=2))


if __name__ == "__main__":
    main()

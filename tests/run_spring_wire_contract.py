"""Run the Spring/FastAPI JSON contract test against an isolated local FastAPI process."""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen


def wait_for_fastapi(process: subprocess.Popen, base_url: str) -> None:
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline and process.poll() is None:
        try:
            with urlopen(base_url + "/openapi.json", timeout=1) as response:
                if response.status == 200:
                    return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError("The local FastAPI server did not become ready.")


def run(backend: Path, gradle_options: list[str]) -> int:
    ai_repo = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="uniplace-wire-") as scratch, socket.socket() as listener:
        policies = Path(scratch) / "policies"
        for name, text in {
            "공개.txt": "공개정책검증 공개된 이용 기준",
            "tenant/입주.json": json.dumps({"documents": [{
                "content": "입주정책검증 입주자 전용 기준", "version": "wire-tenant-1",
            }]}, ensure_ascii=False),
            "tenant/시설.jsonl": "\n".join(
                json.dumps({"content": text, "version": "wire-facilities-1"}, ensure_ascii=False)
                for text in ("항목연동검증 회의실 운영 기준", "항목연동검증 세탁실 운영 기준")
            ),
            "admin/운영.txt": "운영정책검증 제한된 운영 기준",
        }.items():
            document = policies / name
            document.parent.mkdir(parents=True, exist_ok=True)
            document.write_text(text, encoding="utf-8")
        internal_token = "wire-contract-synthetic-token"
        listener.bind(("127.0.0.1", 0))
        base_url = "http://127.0.0.1:" + str(listener.getsockname()[1])
        env = {**os.environ,
               "AI_INTERNAL_TOKEN": internal_token,
               "SPRING_BASE_URL": "",
               "ACTION_WEBHOOK_URL": "",
               "MILVUS_URI": "",
               "LLM_PROVIDER": "openai",
               "OPENAI_API_KEY": "",
               "RAG_SOURCE_DIR": str(policies),
               "LEGACY_EXECUTE_ENABLED": os.environ.get("LEGACY_EXECUTE_ENABLED", "true"),
               "DOCUMENT_OUTPUT_DIR": str(Path(scratch) / "drafts"),
               "PAYMENT_ORDER_OUTPUT_DIR": str(Path(scratch) / "workbooks")}
        app = subprocess.Popen(
            [sys.executable, "-c", """
import socket
import sys
import uvicorn

with socket.socket(fileno=int(sys.argv[1])) as listener:
    server = uvicorn.Server(uvicorn.Config("app.main:app", lifespan="off", log_level="warning"))
    server.run(sockets=[listener])
""", str(listener.fileno())],
            cwd=ai_repo, env=env, pass_fds=(listener.fileno(),),
        )
        try:
            wait_for_fastapi(app, base_url)
            result = subprocess.run(
                ["bash", "gradlew", *gradle_options, "test", "--rerun", "--tests", "*AiWireContractTest"],
                cwd=backend, env={**os.environ, "UNIPLACE_AI_CONTRACT_URL": base_url,
                                  "UNIPLACE_AI_CONTRACT_INTERNAL_TOKEN": internal_token,
                                  "UNIPLACE_AI_CONTRACT_ORDER_DIR": env["PAYMENT_ORDER_OUTPUT_DIR"]},
            )
            return result.returncode
        finally:
            app.terminate()
            try:
                app.wait(timeout=5)
            except subprocess.TimeoutExpired:
                app.kill()
                app.wait()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit("Usage: python tests/run_spring_wire_contract.py /path/to/uni-place-backend [Gradle options]")
    backend = Path(sys.argv[1]).resolve()
    if not (backend / "gradlew").is_file():
        raise SystemExit("Pass the uni-place-backend directory that contains gradlew.")
    raise SystemExit(run(backend, sys.argv[2:]))

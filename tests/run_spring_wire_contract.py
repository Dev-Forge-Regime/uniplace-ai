"""Run the Spring/FastAPI JSON contract test against an isolated local FastAPI process."""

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
        listener.bind(("127.0.0.1", 0))
        base_url = "http://127.0.0.1:" + str(listener.getsockname()[1])
        env = {**os.environ,
               "AI_INTERNAL_TOKEN": "",
               "SPRING_BASE_URL": "",
               "ACTION_WEBHOOK_URL": "",
               "LEGACY_EXECUTE_ENABLED": "true",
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
                cwd=backend, env={**os.environ, "UNIPLACE_AI_CONTRACT_URL": base_url},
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

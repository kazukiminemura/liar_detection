"""Launch the local Echo viewer with this project's Python environment."""

from pathlib import Path
import os
import subprocess
import time
import urllib.request
import webbrowser

ROOT = Path(__file__).resolve().parent
URL = "http://127.0.0.1:8769/"


def ready():
    try:
        with urllib.request.urlopen(URL, timeout=1) as response:
            return b'id="importer"' in response.read()
    except OSError:
        return False


if __name__ == "__main__":
    if not ready():
        (ROOT / "data").mkdir(exist_ok=True)
        with (ROOT / "data" / "echo.log").open("a", encoding="utf8") as log:
            process = subprocess.Popen(
                [
                    str(ROOT / ".venv" / "Scripts" / "python.exe"),
                    "-m",
                    "uvicorn",
                    "server:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "8769",
                ],
                cwd=ROOT,
                stdout=log,
                stderr=log,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                env={**os.environ, "PYTHONUTF8": "1"},
            )
            for _ in range(60):
                if ready():
                    break
                if process.poll() is not None:
                    raise RuntimeError("See data/echo.log")
                time.sleep(0.25)
            else:
                raise TimeoutError("See data/echo.log")
    webbrowser.open(URL)

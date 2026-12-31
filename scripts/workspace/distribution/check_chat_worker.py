"""Check the default chat worker inside a disposable deployment."""
from pathlib import Path
import time

for path in ("/var/run/docker.sock", "/run/centaeris-local/worker.sock", "/run/centaeris-host/control.sock"):
    if Path(path).exists():
        raise SystemExit(f"Unexpected host access in the default chat worker: {path}")

for _ in range(20):
    for proc in Path("/proc").glob("[0-9]*/comm"):
        try:
            if proc.read_text().strip() == "node":
                raise SystemExit(0)
        except FileNotFoundError:
            continue
    time.sleep(1)
raise SystemExit("No chat worker process after first installation")

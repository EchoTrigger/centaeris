"""Build selected hosted images serially with the actual source revision."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from distribution.compose import ROLES, template

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
try:
    from products import source_revision
finally:
    sys.path.pop(0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("services", nargs="*")
    parser.add_argument("--env-file", type=Path)
    args = parser.parse_args()
    if set(args.services) - set(ROLES):
        parser.error("Unknown hosted service")
    env = {**os.environ, "CENTAERIS_SOURCE_REVISION": source_revision()}
    with tempfile.TemporaryDirectory(prefix="workspace-build-") as tmp:
        settings = args.env_file
        if settings is None:
            # Compose validates the entire graph even for a single image build.
            settings = Path(tmp) / "build.env"
            settings.write_text(template(), encoding="utf-8")
        for service in args.services or ROLES:
            subprocess.run(["docker", "compose", "--parallel", "1", "--env-file", str(settings),
                            "-f", "docker-compose.yml", "build", service], cwd=ROOT, env=env, check=True)


if __name__ == "__main__":
    main()

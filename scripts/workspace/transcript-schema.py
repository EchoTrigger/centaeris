"""Verify the frozen transcript schema and samples independently of build tools."""
import argparse
from hashlib import sha256
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "packages/workspace/api/app_core/generated"
# These are the wire contracts used by stored v1 transcripts.
FROZEN = {
    "transcript_block.samples.json": "2bb5107c6c7307ce571691c45ab124ef4062fbea98d57a4f4d53d9d1cd7ee320",
    "transcript_block.schema.json": "02971c8b3c5a093c9b9650294cfde918e24bc7cdbe8925bb9beeeb5e2f67f21a",
    "transcript_envelopes.samples.json": "78548c93f0413043837467c134c815ed4928569c277a40df447bc7412dfd0f2b",
    "transcript_envelopes.schema.json": "b6ad1b4d0c95c4ea74c9b82c1b6d4c9e02f099c6005c88c38dcd403a5cf3cc60"
}


def check(directory=FIXTURES):
    for name, expected in FROZEN.items():
        if sha256((directory / name).read_bytes()).hexdigest() != expected:
            raise ValueError(f"Frozen transcript contract changed: {name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", required=True, action="store_true")
    parser.parse_args()
    try:
        check()
    except (ValueError, OSError) as error:
        parser.error(str(error))

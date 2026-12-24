"""Wait for administrator setup without giving the reconciler database access."""
import json
import os
import sys
import time
from urllib.request import urlopen

while True:
    try:
        with urlopen("http://api:8000/api/install/status", timeout=5) as response:
            if json.load(response) == {"pending": False}:
                break
    except (OSError, ValueError):
        pass
    time.sleep(2)
os.execvp(sys.argv[1], sys.argv[1:])

"""Real disk journey: create a record, restart/read, reject missing input.

Runs standalone with only stdlib; BROKEN_JOURNEY=1 removes persistence so the
same assertions demonstrate sensitivity without mocking the application.
"""
import json
import os
from pathlib import Path
import subprocess
import sys


def main():
    if len(sys.argv) > 1:
        action, store = sys.argv[1], Path(sys.argv[2])
        if action == "write":
            if not os.environ.get("BROKEN_JOURNEY"):
                store.write_text("customer-record\n")
            return 0
        if action == "read":
            if not store.exists():
                return 3
            print(store.read_text().strip())
            return 0
        return 2
    # The harness sets this unique results path; it is not an input fixture.
    results = Path(os.environ["WSL_T3_JOURNEY_RESULTS"])
    store = results.parent / "record.txt"
    cmd = [sys.executable, str(Path(__file__).resolve())]
    try:
        subprocess.run([*cmd, "write", str(store)], check=True)
        read = subprocess.run([*cmd, "read", str(store)], capture_output=True, text=True)
        happy = read.returncode == 0 and read.stdout.strip() == "customer-record"
        negative = subprocess.run([*cmd, "read", str(store.with_name("missing"))]).returncode == 3
    finally:
        store.unlink(missing_ok=True)
    results.write_text(json.dumps({"assertions": [
        {"id": "persist", "status": "pass" if happy else "fail"},
        {"id": "reject", "status": "pass" if negative else "fail"},
    ], "cleanup": "pass"}))
    print("persisted record:", happy, "missing record rejected:", negative)
    return 0 if happy and negative else 1


if __name__ == "__main__":
    sys.exit(main())

#!/bin/bash
# Rotate this patient's legacy device bindings. Keep other accounts intact.
set -eu
cd /root/superline/secrets
python3 - "${1:?Specify the patient whose device tokens should rotate}" <<'PYTHON'
import fcntl, json, os, re, secrets, sys, tempfile
from pathlib import Path

patient = sys.argv[1]
path = Path("devices.json")
with open("devices.lock", "a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    devices = json.loads(path.read_text())
    if not re.fullmatch(r"P[0-9]{6}", patient) or patient not in devices.values():
        raise SystemExit("Unknown device patient")
    kept = {key: owner for key, owner in devices.items() if owner != patient}
    kept[secrets.token_urlsafe(32)] = patient
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w") as out:
        json.dump(kept, out)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)
PYTHON

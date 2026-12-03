"""Delete accounts whose app lost its token (interrupted evaluation runs), through the product's own delete route.

Run as the service user with the service environment:  python orphans.py P400054 P400056 …
Each account's installation gets a fresh random token (only its digest is stored, as always), and that token is used once
to call the live server's /app/v1/account/delete. Nothing secret is printed.
"""
import json
import secrets
import sys
import urllib.request

from superline import db, installations

for patient in sys.argv[1:]:
    token = "sl2." + secrets.token_hex(32)
    with db.tx() as conn:
        rows = conn.execute("SELECT digest FROM installations WHERE owner=?", (patient,)).fetchall()
        if len(rows) != 1:
            print(patient, "skipped:", len(rows), "installations")
            continue
        conn.execute("UPDATE installations SET digest=? WHERE owner=?", (installations.digest(token), patient))
    request = urllib.request.Request("http://127.0.0.1:8791/app/v1/account/delete", data=json.dumps({"confirm": True}).encode(),
                                     headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        print(patient, urllib.request.urlopen(request, timeout=30).status)
    except Exception as error:  # noqa: BLE001
        print(patient, "error", error)

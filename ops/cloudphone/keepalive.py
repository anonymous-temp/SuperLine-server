"""Keep the SuperLine executor alive on a Wuying cloud phone (eds-aic 2023-09-30 API).

Runs `sh /data/local/tmp/sl-keepalive.sh` on the instance through the cloud phone's remote command channel (root) and
prints its one-line answer. The device script restores what is missing: the app, its accessibility service and its phone
helper (which must run as shell, uid 2000; see Drop.java). Meant for a systemd timer on the production host.

Config (root-only files): /etc/superline/cloudphone/{ak_id,ak_secret,instance}. Nothing secret is printed.
"""
import base64
import sys
import time
from pathlib import Path

from alibabacloud_eds_aic20230930 import models
from alibabacloud_eds_aic20230930.client import Client
from alibabacloud_tea_openapi import models as openapi

CONF = Path("/etc/superline/cloudphone")
ENDPOINT = "eds-aic.cn-shanghai.aliyuncs.com"
COMMAND = "sh /data/local/tmp/sl-keepalive.sh 2>&1 || echo keepalive: device script missing"
TIMEOUT_S = 120


def read(name: str) -> str:
    return (CONF / name).read_text().strip()


def main() -> int:
    client = Client(openapi.Config(access_key_id=read("ak_id"), access_key_secret=read("ak_secret"),
                                   region_id="cn-shanghai", endpoint=ENDPOINT))
    instance = read("instance")
    started = client.run_command(models.RunCommandRequest(command_content=COMMAND, instance_ids=[instance],
                                                          timeout=TIMEOUT_S))
    invocation = started.body.invoke_id
    deadline = time.time() + TIMEOUT_S + 30
    while time.time() < deadline:
        time.sleep(3)
        rows = client.describe_invocations(models.DescribeInvocationsRequest(
            instance_ids=[instance], invocation_id=invocation)).body.to_map().get("Data") or []
        status = rows[0].get("InvocationStatus") if rows else None
        if status in (None, "Running", "Pending", "Scheduled", "RUNNING", "PENDING"):
            continue
        output = rows[0].get("Output") or ""
        try:
            output = base64.b64decode(output, validate=True).decode("utf-8")
        except Exception:
            pass
        line = " ".join(output.split())[:300]
        print(f"{instance} {status}: {line}")
        return 0 if status == "Success" and "failed" not in line and "missing" not in line else 1
    print(f"{instance} no result within {TIMEOUT_S + 30} s (invocation {invocation})")
    return 1


if __name__ == "__main__":
    sys.exit(main())

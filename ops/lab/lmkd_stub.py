#!/usr/bin/env python3
"""Stand-in for Android lmkd inside the redroid container (host side).
With the real lmkd stopped, ActivityManager blocks (holding its lock) in LmkdConnection.waitForConnection
for every oom-adj write, and the system_server watchdog kills it after 60 s -> userspace crash loops.
This stub listens on the containers /dev/socket/lmkd, accepts ActivityManagers connection, swallows
priority updates and answers the few requests that expect a reply. It never kills anything."""
import os, socket, struct, subprocess, sys, threading, time, collections
C = "mingri-android"
REPLY = {4: 0, 7: 0, 11: 0}  # LMK_GETKILLCNT -> 0 kills, LMK_UPDATE_PROPS -> ok, LMK_BOOT_COMPLETED -> ok
counts = collections.Counter()
def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)
def serve(conn):
    try:
        while True:
            data = conn.recv(4096)
            if not data: break
            cmd = struct.unpack(">i", data[:4])[0] if len(data) >= 4 else -1
            counts[cmd] += 1
            if cmd in REPLY:
                conn.send(struct.pack(">ii", cmd, REPLY[cmd]))
    except OSError as e:
        log("conn error", e)
    finally:
        conn.close(); log("client closed", dict(counts))
def main():
    while True:
        pid = subprocess.run(["docker", "inspect", "-f", "{{.State.Pid}}", C], capture_output=True, text=True).stdout.strip()
        path = f"/proc/{pid}/root/dev/socket/lmkd"
        if pid in ("", "0") or not os.path.isdir(f"/proc/{pid}/root/dev/socket"):
            time.sleep(3); continue
        if os.path.exists(path):
            time.sleep(3); continue  # real lmkd (or a previous stub) owns it
        s = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            s.bind(path); os.chmod(path, 0o666); s.listen(8)
        except OSError as e:
            log("bind failed", e); s.close(); time.sleep(3); continue
        log("listening", path)
        s.settimeout(3)
        while os.path.exists(path) and subprocess.run(["docker", "inspect", "-f", "{{.State.Pid}}", C], capture_output=True, text=True).stdout.strip() == pid:
            try:
                conn, _ = s.accept()
            except socket.timeout:
                continue
            log("client connected")
            threading.Thread(target=serve, args=(conn,), daemon=True).start()
        log("container restarted or socket gone; rebinding"); s.close()
if __name__ == "__main__":
    main()

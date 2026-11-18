"""Wait until the phone screen stops changing: settle.py <max_s> [quiet_s]. Prints the visible texts at the end."""
import subprocess, sys, time
mx, quiet = float(sys.argv[1]), float(sys.argv[2]) if len(sys.argv) > 2 else 8
t0 = last_change = time.time(); prev = None
while time.time() - t0 < mx:
    cur = subprocess.run(["python3", "/root/superline-legacy/ui.py", "texts"], capture_output=True, text=True).stdout
    if cur != prev:
        prev, last_change = cur, time.time()
    elif time.time() - last_change >= quiet and "已完成" in cur.split("发送")[0][-400:] + cur:
        break
    time.sleep(2)
print("settled after %.0f s" % (time.time() - t0)); print(prev)

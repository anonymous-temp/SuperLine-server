"""Wait for the task's question banner (or for the task to finish) on the personal screen: waitq.py <max_s>
Prints BANNER <text> or DONE or TIMEOUT."""
import subprocess, sys, time, re
t0 = time.time()
while time.time() - t0 < float(sys.argv[1]):
    out = subprocess.run(["python3", "/root/superline-legacy/ui.py", "texts"], capture_output=True, text=True).stdout
    rows = [(int(m.group(2)), m.group(3)) for m in (re.match(r"\s*(\d+),\s*(\d+) \S+\s+C?\s*(.*)", l) for l in out.splitlines()) if m]
    ban = [t for y, t in rows if 330 < y < 400 and len(t) > 8 and re.search("[？?]|第.题|吗", t)]
    if ban:
        print("BANNER", ban[0]); sys.exit(0)
    if any("已完成" in t for _, t in rows) and any("查看任务" in t for _, t in rows):
        print("DONE"); sys.exit(0)
    time.sleep(2)
print("TIMEOUT")

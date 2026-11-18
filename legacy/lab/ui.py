"""Tiny UI driver for the Android container: list texts, tap by text, screenshot.

    python3 ui.py texts            # visible texts with centers
    python3 ui.py tap "<text>"     # tap the first node whose text or description contains <text>
    python3 ui.py shot <name>      # screenshot to shots/<name>.png
    python3 ui.py type             # type the text read from stdin (kept out of host argv)
"""
import re
import subprocess
import sys
import xml.etree.ElementTree as ET

ADB = ["/root/superline-legacy/platform-tools/adb", "-s", "127.0.0.1:5555"]


def sh(cmd, inp=None):
    return subprocess.run(ADB + ["shell"] + ([cmd] if cmd else []), input=inp if inp is not None else "", capture_output=True, text=True, timeout=60).stdout


def nodes():
    sh("uiautomator dump /sdcard/ui.xml >/dev/null 2>&1")
    xml = subprocess.run(ADB + ["exec-out", "cat", "/sdcard/ui.xml"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60).stdout
    out = []
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return out
    for n in root.iter("node"):
        label = n.get("text") or n.get("content-desc") or ""
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", n.get("bounds", ""))
        if not m:
            continue
        x1, y1, x2, y2 = map(int, m.groups())
        out.append({"label": label, "cx": (x1 + x2) // 2, "cy": (y1 + y2) // 2, "cls": n.get("class", "").split(".")[-1],
                    "click": n.get("clickable") == "true", "w": x2 - x1, "h": y2 - y1})
    return out


cmd = sys.argv[1]
if cmd == "texts":
    for n in nodes():
        if n["label"] or n["cls"] == "EditText":
            print(f'{n["cx"]:5d},{n["cy"]:5d} {n["cls"][:12]:12s} {"C" if n["click"] else " "} {n["label"][:70]}')
elif cmd == "tap":
    want = sys.argv[2]
    hits = [n for n in nodes() if want in n["label"]]
    if not hits:
        print("not found:", want)
        sys.exit(1)
    n = hits[int(sys.argv[3]) if len(sys.argv) > 3 else 0]
    sh(f'input tap {n["cx"]} {n["cy"]}')
    print("tapped", n["label"][:40], n["cx"], n["cy"])
elif cmd == "tapedit":
    # tap the n-th text field (top to bottom) of the current screen
    eds = sorted([n for n in nodes() if n["cls"] == "EditText"], key=lambda n: n["cy"])
    n = eds[int(sys.argv[2])]
    sh(f'input tap {n["cx"]} {n["cy"]}')
    print("tapped field", sys.argv[2], "of", len(eds))
elif cmd == "tapxy":
    sh(f"input tap {sys.argv[2]} {sys.argv[3]}")
elif cmd == "shot":
    png = subprocess.run(ADB + ["exec-out", "screencap", "-p"], stdin=subprocess.DEVNULL, capture_output=True, timeout=60).stdout
    open(f"/root/superline-legacy/shots/{sys.argv[2]}.png", "wb").write(png)
    print("shot", sys.argv[2], len(png))
elif cmd == "type":
    text = sys.stdin.read().strip("\r\n")
    # the text travels over the shell's stdin, so it never shows in a host process list
    subprocess.run(ADB + ["shell"], input="input text '" + text.replace("'", "'\\''") + "'\nexit\n", capture_output=True, text=True, timeout=60)
    print("typed", len(text), "chars")

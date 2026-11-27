"""Super-Line remote Android compile service (runs on the lab, binds 127.0.0.1 only; reached from the
dev box through an ssh tunnel). Workers POST a tar.gz of the app tree; the service syncs it into a
per-lane workspace (incremental), runs Gradle under a global lock, and returns status + log tail.
It never installs anything on a device.

  POST /build?lane=a1&task=compile|assemble|release   body: tar.gz of the repo (without build/, .gradle/, .git/)
  GET  /apk?lane=a1                           the last assembled debug APK (for the commander)
  GET  /health
"""
import io, json, os, shutil, subprocess, tarfile, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = "/root/superline/buildd"
SEED = "/root/superline/mika-stock"   # a lane's first build starts from the stock tree (incl. large assets)
KEEP = ["app/src/main/assets/runtime/rootfs.tar.xz", "docs", "eval", "examples", "openspec", "tools", "licenses"]  # not sent by clients; kept from the seed
LOCK = threading.Lock()
ENV = dict(os.environ, JAVA_HOME="/opt/jdk17", ANDROID_HOME="/opt/android-sdk", ANDROID_SDK_ROOT="/opt/android-sdk",
           PATH="/opt/jdk17/bin:/opt/android-sdk/platform-tools:" + os.environ.get("PATH", ""))
TASKS = {"compile": [":app:compileDebugKotlin", "-PdevInstall"], "assemble": [":app:assembleDebug", "-PdevInstall"],
         "test": [":core:testDebugUnitTest", "-PdevInstall"], "apptest": [":app:testDebugUnitTest", "-PdevInstall"],
         "release": [":app:assembleRelease", "-PsuperlineOpenEnrollment=true"],
         "alltest": [":core:testDebugUnitTest", ":app:testDebugUnitTest", "-PdevInstall"]}
import re as _re
PROP_RE = _re.compile(r"^superline[A-Za-z]{1,40}=[A-Za-z0-9_.:/\-]{0,200}$")


def safe_lane(s):
    return "".join(c for c in (s or "x") if c.isalnum() or c in "-_")[:40] or "x"


def junit_failures(ws, limit=40):
    """Failing tests from JUnit XML (name + first lines of the failure message)."""
    import glob, xml.etree.ElementTree as ET
    out = []
    for f in glob.glob(os.path.join(ws, "*", "build", "test-results", "**", "*.xml"), recursive=True):
        try:
            root = ET.parse(f).getroot()
        except Exception:
            continue
        for tc in root.iter("testcase"):
            for tag in ("failure", "error"):
                el = tc.find(tag)
                if el is not None:
                    msg = (el.get("message") or el.text or "").strip().splitlines()
                    out.append(f"{tc.get('classname')}.{tc.get('name')}: {' | '.join(msg[:4])[:600]}")
        if len(out) >= limit:
            break
    return out[:limit]


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, obj=None, raw=None, ctype="application/json"):
        body = raw if raw is not None else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        from urllib.parse import urlparse, parse_qs
        u = urlparse(self.path); q = parse_qs(u.query)
        if u.path == "/health":
            return self.reply(200, {"ok": True, "busy": LOCK.locked()})
        if u.path == "/apk":
            lane = safe_lane(q.get("lane", [""])[0])
            p = os.path.join(ROOT, lane, "app/build/outputs/apk/debug")
            apks = [os.path.join(p, f) for f in os.listdir(p)] if os.path.isdir(p) else []
            apks = [a for a in apks if a.endswith(".apk")]
            if not apks:
                return self.reply(404, {"error": "no apk"})
            return self.reply(200, raw=open(max(apks, key=os.path.getmtime), "rb").read(), ctype="application/vnd.android.package-archive")
        self.reply(404, {"error": "not found"})

    def do_POST(self):
        from urllib.parse import urlparse, parse_qs
        u = urlparse(self.path); q = parse_qs(u.query)
        if u.path != "/build":
            return self.reply(404, {"error": "not found"})
        lane = safe_lane(q.get("lane", [""])[0]); task = q.get("task", ["compile"])[0]
        props = [x for x in q.get("props", [""])[0].split(",") if x]
        if any(not PROP_RE.match(x) for x in props):
            return self.reply(400, {"error": "props must be superlineXxx=value (letters, digits, _.:/-), comma separated"})
        if task not in TASKS:
            return self.reply(400, {"error": "task must be one of " + ",".join(TASKS)})
        n = int(self.headers.get("Content-Length", "0"))
        if n <= 0 or n > 400 * 1024 * 1024:
            return self.reply(400, {"error": "body must be a tar.gz under 400 MB"})
        data = self.rfile.read(n)
        t0 = time.time()
        with LOCK:
            waited = time.time() - t0
            ws = os.path.join(ROOT, lane); os.makedirs(ws, exist_ok=True)
            tmp = tempfile.mkdtemp(prefix="in-", dir=ROOT)
            try:
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
                    tf.extractall(tmp, filter="data")
                full_source = os.path.isfile(os.path.join(tmp, KEEP[0]))
                if not full_source and not os.path.exists(os.path.join(ws, KEEP[0])):
                    subprocess.run(["rsync", "-a", "--exclude", "build/", "--exclude", ".gradle/", "--exclude", ".git/", SEED + "/", ws + "/"], check=True)
                rs = ["rsync", "-a", "--delete", "--exclude", "build/", "--exclude", ".gradle/", "--exclude", "local.properties"]
                for k in KEEP:
                    if not full_source and not os.path.exists(os.path.join(tmp, k)):
                        rs += ["--exclude", "/" + k]
                subprocess.run(rs + [tmp + "/", ws + "/"], check=True)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
            with open(os.path.join(ws, "local.properties"), "w") as f:
                f.write("sdk.dir=/opt/android-sdk\n")
            os.chmod(os.path.join(ws, "gradlew"), 0o755)
            t1 = time.time()
            env = dict(ENV)
            if task == "release":
                env["SUPERLINE_RELEASE_SIGNING_FILE"] = "/root/superline/secrets/release-signing.properties"
            p = subprocess.run(["./gradlew", "--console=plain", "-q", "--warning-mode=none"] + TASKS[task] + ["-P" + x for x in props], cwd=ws, env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=5400)
            out = p.stdout.decode("utf-8", "replace")
        errors = [l for l in out.splitlines() if l.startswith("e: ") or "error:" in l.lower()][:80]
        failed_tests = junit_failures(ws) if (p.returncode != 0 and task in ("test", "apptest", "alltest")) else []
        self.reply(200, {"ok": p.returncode == 0, "rc": p.returncode, "task": task, "lane": lane, "queued_s": round(waited, 1),
                         "build_s": round(time.time() - t1, 1), "errors": errors, "failed_tests": failed_tests, "log_tail": out[-6000:]})


if __name__ == "__main__":
    os.makedirs(ROOT, exist_ok=True)
    ThreadingHTTPServer(("127.0.0.1", 18800), H).serve_forever()

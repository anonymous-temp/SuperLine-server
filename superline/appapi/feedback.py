"""Installation feedback and the operator inbox."""
import json
import time
from datetime import UTC, datetime
from html import escape

from .. import db, installations
from ..config import CONFIG
from ..hospital import page
from .audit import AuditRoute as Route
from .auth import device_required, operator_required, respond

MAX_BODY = 16 * 1024
WINDOW_SECONDS = 3600
FIELDS = {"text": 2000, "contact": 250, "app_version": 64, "android_version": 64}
CRASH_TEXT = 12000
CRASH_PREFIX = "【崩溃】"
CRASH_PER_ACCOUNT_HOUR = 5
# Notes the app sends by itself, by kind. A diagnostic note (from 1.0.14) says how the phone runs tasks: Android
# version, maker, whether its virtual display is trusted and keeps its own focus. Each kind has its own allowance.
AUTO_PREFIX = {"crash": CRASH_PREFIX, "diagnostic": "【诊断】"}


async def _fields(request):
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_BODY:
            return None, 413
        raw.extend(chunk)
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None, 400
    if not isinstance(data, dict):
        return None, 400
    kind = data.get("kind")
    if kind is not None and kind not in AUTO_PREFIX:
        return None, 400
    values = []
    for key, limit in FIELDS.items():
        if key == "text" and kind == "crash":
            limit = CRASH_TEXT  # A crash note from the app carries a stack trace.
        value = data.get(key)
        if value is not None and (not isinstance(value, str) or len(value) > limit):
            return None, 400
        value = value.strip() if value else None
        if key in {"text", "app_version"} and not value:
            return None, 400
        try:
            if value is not None:
                value.encode("utf-8")
        except UnicodeError:
            return None, 400
        values.append(value or None)
    if kind is not None:
        values[0] = AUTO_PREFIX[kind] + values[0]
    return values, 201


@device_required
async def submit(request):
    if not installations.bearer(request.headers.get("authorization")):
        return respond({"error": "请使用安装凭证。"}, 401, headers={"WWW-Authenticate": "Bearer"})
    values, status = await _fields(request)
    if values is None:
        return respond({"error": "请填写有效的反馈和 App 版本。"}, status)
    now = int(time.time())
    patient = request.state.patient
    source = installations.digest(request.client.host if request.client else "")
    window_start = now - now % WINDOW_SECONDS
    auto = next((prefix for prefix in AUTO_PREFIX.values() if values[0].startswith(prefix)), None)
    crash = auto is not None
    with db.tx() as conn:
        # Notes the app sends by itself have their own hourly allowance per kind, so they never use up the person's.
        if auto:
            count = conn.execute("SELECT count(*) FROM feedback WHERE patient=? AND created_at>=? AND substr(text,1,4)=?",
                                 (patient, window_start, auto)).fetchone()[0]
        else:
            marks = list(AUTO_PREFIX.values())
            count = conn.execute("SELECT count(*) FROM feedback WHERE patient=? AND created_at>=? AND substr(text,1,4) NOT IN "
                                 f"({','.join('?' * len(marks))})", (patient, window_start, *marks)).fetchone()[0]
        limit = CRASH_PER_ACCOUNT_HOUR if crash else CONFIG.feedback_per_account_hour
        ip_count = 0 if crash else installations.rate_count(conn, "feedback_ip", source, now, WINDOW_SECONDS)
        if count >= limit or ip_count >= CONFIG.feedback_per_ip_hour:
            return respond({"error": {"code": "feedback_rate_limited", "message": "反馈提交太频繁，请稍后再试。"}},
                           429, headers={"Retry-After": str(window_start + WINDOW_SECONDS - now)})
        conn.execute("INSERT INTO feedback(patient,created_at,text,contact,app_version,android_version) VALUES (?,?,?,?,?,?)",
                     (patient, now, *values))
        if not crash:
            installations.rate_count(conn, "feedback_ip", source, now, WINDOW_SECONDS, take=True)
    return respond({"status": "received"}, 201)


@operator_required
async def inbox(request):
    rows = db.connect().execute("SELECT * FROM feedback ORDER BY id DESC LIMIT 200")
    cards = []
    for row in rows:
        stamp = datetime.fromtimestamp(row["created_at"], UTC).isoformat(timespec="seconds")
        cards.append(f'<article class="panel"><h2>{escape(row["patient"])} · <time>{stamp}</time></h2>'
                     f'<p>{escape(row["text"]).replace(chr(10), "<br>")}</p>'
                     f'<p>联系方式 {escape(row["contact"] or "未提供")} · App {escape(row["app_version"])}'
                     f' · Android {escape(row["android_version"] or "未提供")}</p></article>')
    return page("意见反馈", "".join(cards) or "<p>暂无反馈。</p>", operator=True)


def routes():
    return [Route("/app/v1/feedback", submit, methods=["POST"]), Route("/admin/feedback", inbox)]

"""Cloud errands: one step of a person's errand run on a cloud phone (docs/design/cloud-local-phones.md, P0).

The person's app (build >= CLOUD_MIN_BUILD, bootstrap `cloud_errands`) starts a step with `POST /app/v1/errands`, follows
it with `GET /app/v1/errands/{id}`, stops it, and watches the cloud phone's screen (`POST …/watch`, `GET …/frame`).

An executor is a service account (`python -m superline executor create`) whose installation runs the app in executor
mode on a cloud phone (bootstrap `executor`). It is told of a step by an inbox row of kind `errand_step` (only executor
accounts ever get one), claims it (`POST /app/v1/executor/steps/{id}/start`), reports step titles, frames while someone
watches, and a final result with a handover `{summary, found:[{title, detail?, link?}], continue:{app?, link?, path?}}`.

What reaches the executor is exactly the step payload: the goal and title the person's chat model wrote, the server's
brief and the limits. Never the person's id, records, memory, chat or original words.
"""
from __future__ import annotations

import argparse
import asyncio
import functools
import json
import re
import secrets
import sys
import time

from starlette.responses import Response

from . import clock, db, ids
from .config import CONFIG

# How long an assigned step may wait for its executor to claim it, and how recently an executor must have been seen
# (its inbox long-poll returns every 25 s) to count as online.
CLAIM_S = 60
ONLINE_S = 90
# After a step's limit has passed without the executor reporting back, its executor is free again after this grace.
RELEASE_GRACE_S = 120
# A watch heartbeat keeps frames coming this long; the app repeats it every 10 s while the small window shows them.
WATCH_S = 20
QUEUE_MAX = 5
PERSON_ACTIVE_MAX = 3
GOAL_MAX = 2000
TITLE_MAX = 40
EVENT_TITLE_MAX = 80
EVENTS_MAX = 300
RESULT_MAX = 4000
FRAME_MAX_BYTES = 256 * 1024
FRAME = {"interval_ms": 1000, "max_edge": 480, "quality": 50}
ACTIVE = ("queued", "assigned", "running")
FINISHED = ("completed", "partial", "failed", "cancelled")
ERRAND_RE = re.compile(r"^err_[0-9a-f]{16}$")
LINK_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]{1,30})://\S+$")
REFUSED_SCHEMES = {"javascript", "file", "content", "data", "intent", "about", "blob", "chrome", "android-app"}

# The executor's notes for every cloud step. Server-owned so it can change without a new app; the executor reads it as
# its own notes, beside the goal (the person's request as the chat passed it on). Since 2026-12-03 the cloud phone has
# common apps signed in to a shared account (owner decision): a signed-in app may be used to search and read, never
# to touch what belongs to the account or to act on it.
BRIEF = (
    "这件事是用户在聊天里交给我的，我在云手机上办其中查、比、看的那部分。这台手机是公用的：上面有的 App 已经登录了一个公用账号，"
    "那不是这位用户的账号。已经登录的 App 可以直接用来搜、比、看价格和详情；账号里的东西我不看也不动（订单、地址、购物车、"
    "收藏、消息、个人资料、设置），不加购物车、不下单、不付款、不领券、不关注、不评论。没有登录的 App 和网站，我不登录、不注册、"
    "不收验证码、不填身份信息，改用网页（内置浏览器）或换一个不用登录的来源。"
    "只办用户要的这件事，页面上已经能回答就结束，不顺带收集没问的信息。办到要用用户自己账号的那一步（下单、付款、预约、提交、"
    "验证）就停下，后面由用户自己的手机接着办。要看的内容看不到（要登录、要验证、被拦住），换一两个来源试试，"
    "还是看不到就停下，交回已经找到的和卡在哪一步。\n"
    "我每一步前写的那句话和最后的回复，用户都会原样看到：用平常话对用户说（称「你」），不提这台手机、网页元素或字段；"
    "接下来怎么办不用写，用户的手机会接着办。\n"
    "最后一条回复先用几句话说清找到了什么，再在最后单独一行写一个 JSON 对象，交给用户的手机接着办，没有的字段省略：\n"
    '{"summary": "一句话结论", "found": [{"title": "名称", "detail": "价格、评分、时间等要点", "link": "这一项的网址或 App 链接"}], '
    '"continue": {"app": "接着办要用的 App", "link": "能直接打开那一页的 App 链接或网址", "path": "链接打不开时，在 App 里一步步找到那一页的路径"}}'
)

_frames: dict[str, tuple[int, bytes]] = {}


def _wall() -> float:
    return time.time()


def new_id() -> str:
    return "err_" + secrets.token_hex(8)


# ---------- executors ----------

def executors(conn=None):
    conn = conn or db.connect()
    return conn.execute("SELECT * FROM executors ORDER BY enrolled_at, patient").fetchall()


def executor_ids() -> set[str]:
    return {row["patient"] for row in executors()}


def is_executor(patient: str, conn=None) -> bool:
    conn = conn or db.connect()
    return conn.execute("SELECT 1 FROM executors WHERE patient=?", (patient,)).fetchone() is not None


def seen(patient: str) -> None:
    """An executor-side request or inbox poll: the executor is online. Persons are left untouched (no write)."""
    conn = db.connect()
    if conn.execute("SELECT 1 FROM executors WHERE patient=?", (patient,)).fetchone():
        conn.execute("UPDATE executors SET seen_wall=? WHERE patient=?", (_wall(), patient))


def _online(row, now) -> bool:
    return row["seen_wall"] is not None and now - row["seen_wall"] <= ONLINE_S


def advertised() -> bool:
    """Cloud errands are offered to people's apps: switched on and at least one executor enrolled."""
    return CONFIG.cloud_errands and bool(executors())


def executor_block(patient: str) -> dict:
    row = db.connect().execute("SELECT label FROM executors WHERE patient=?", (patient,)).fetchone()
    return {"label": row["label"] if row else "", "frame": dict(FRAME)}


# ---------- validation ----------

def _text(value, limit) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())
    return text[:limit]


def _link(value) -> str | None:
    if not isinstance(value, str) or len(value) > 1000:
        return None
    value = value.strip()
    match = LINK_RE.fullmatch(value)
    if not match or match.group(1).lower() in REFUSED_SCHEMES:
        return None
    return value


def clean_handover(raw) -> dict | None:
    """The handover's structure, types and lengths; its words are the executor model's and are kept as written."""
    if not isinstance(raw, dict):
        return None
    found = []
    for item in raw.get("found") if isinstance(raw.get("found"), list) else []:
        if isinstance(item, str):
            item = {"title": item}
        if not isinstance(item, dict) or not (title := _text(item.get("title"), 120)):
            continue
        entry = {"title": title}
        if detail := _text(item.get("detail"), 300):
            entry["detail"] = detail
        if link := _link(item.get("link")):
            entry["link"] = link
        found.append(entry)
        if len(found) == 10:
            break
    proceed = {}
    if isinstance(raw.get("continue"), dict):
        cont = raw["continue"]
        if app := _text(cont.get("app"), 60):
            proceed["app"] = app
        if link := _link(cont.get("link")):
            proceed["link"] = link
        if path := _text(cont.get("path"), 400):
            proceed["path"] = path
    summary = _text(raw.get("summary"), 600)
    if not (summary or found or proceed):
        return None
    return {"summary": summary, "found": found, "continue": proceed}


# ---------- queue ----------

def _assign(conn) -> None:
    """Give the oldest queued steps to free online executors, one step each, and tell each executor by its inbox."""
    from .appapi import store

    now = _wall()
    for executor in conn.execute("SELECT * FROM executors WHERE errand IS NULL ORDER BY enrolled_at, patient").fetchall():
        if not _online(executor, now):
            continue
        row = conn.execute("SELECT id FROM errands WHERE status='queued' ORDER BY rowid LIMIT 1").fetchone()
        if row is None:
            return
        conn.execute("UPDATE errands SET status='assigned',executor=?,assigned_wall=?,deadline_wall=? WHERE id=?",
                     (executor["patient"], now, now + CONFIG.errand_step_limit_s, row["id"]))
        conn.execute("UPDATE executors SET errand=? WHERE patient=?", (row["id"], executor["patient"]))
        store.enqueue(executor["patient"], "errand_step", "云手机上有一步要办", "", card=row["id"], conn=conn)


def _finish(conn, row, status, reason, *, result=None, handover=None) -> None:
    conn.execute("UPDATE errands SET status=?,reason=?,finished_at=?,watch_until=0,result=coalesce(?,result),"
                 "handover_json=coalesce(?,handover_json) WHERE id=?",
                 (status, reason, clock.real.iso(), result,
                  json.dumps(handover, ensure_ascii=False) if handover else None, row["id"]))
    _frames.pop(row["id"], None)


def sweep() -> None:
    """Called every second: step limits, unclaimed steps, lost executors, releases and assignment."""
    # Idle (nothing queued, assigned, running or held): no write transaction.
    if not db.connect().execute("SELECT 1 FROM errands WHERE status IN ('queued','assigned','running') "
                                "UNION ALL SELECT 1 FROM executors WHERE errand IS NOT NULL LIMIT 1").fetchone():
        return
    now = _wall()
    with db.tx() as conn:
        for row in conn.execute("SELECT * FROM errands WHERE status IN ('assigned','running')").fetchall():
            if row["status"] == "assigned" and now - row["assigned_wall"] > CLAIM_S:
                _finish(conn, row, "failed", "executor_lost")
                conn.execute("UPDATE executors SET errand=NULL WHERE patient=? AND errand=?", (row["executor"], row["id"]))
            elif row["deadline_wall"] is not None and now > row["deadline_wall"]:
                _finish(conn, row, "failed", "time_limit")
        for executor in conn.execute("SELECT * FROM executors WHERE errand IS NOT NULL").fetchall():
            held = conn.execute("SELECT status,deadline_wall FROM errands WHERE id=?", (executor["errand"],)).fetchone()
            if held is None or held["status"] in FINISHED and (held["deadline_wall"] or 0) + RELEASE_GRACE_S < now:
                conn.execute("UPDATE executors SET errand=NULL WHERE patient=?", (executor["patient"],))
        if not any(_online(executor, now) for executor in executors(conn)):
            for row in conn.execute("SELECT * FROM errands WHERE status='queued' AND created_wall<?",
                                    (now - 2 * ONLINE_S,)).fetchall():
                _finish(conn, row, "failed", "executor_offline")
        _assign(conn)


def unavailable(conn) -> str | None:
    """Why a new step cannot go to the cloud now, or None."""
    if not CONFIG.cloud_errands:
        return "disabled"
    rows = executors(conn)
    if not rows:
        return "no_executor"
    if not any(_online(row, _wall()) for row in rows):
        return "executor_offline"
    if conn.execute("SELECT count(*) FROM errands WHERE status='queued'").fetchone()[0] >= QUEUE_MAX:
        return "cloud_busy"
    return None


def create(patient: str, request_id: str, goal: str, title: str):
    """(view, status code) of a new step, or of the one this request already made; (None, reason) when refused."""
    with db.tx() as conn:
        row = conn.execute("SELECT * FROM errands WHERE patient=? AND request_id=?", (patient, request_id)).fetchone()
        if row is not None:
            return view(conn, row), 200
        if conn.execute(f"SELECT count(*) FROM errands WHERE patient=? AND status IN {ACTIVE}",
                        (patient,)).fetchone()[0] >= PERSON_ACTIVE_MAX:
            return None, "too_many"
        if reason := unavailable(conn):
            return None, reason
        errand = new_id()
        conn.execute("INSERT INTO errands(id,patient,request_id,title,goal,status,created_at,created_wall) "
                     "VALUES (?,?,?,?,?,'queued',?,?)",
                     (errand, patient, request_id, title, goal, clock.real.iso(), _wall()))
        _assign(conn)
        return view(conn, conn.execute("SELECT * FROM errands WHERE id=?", (errand,)).fetchone()), 201


def view(conn, row, after: int = 0) -> dict:
    """What the person's app is told about a step: never which executor ran it."""
    out = {"id": row["id"], "title": row["title"], "status": row["status"], "created_at": row["created_at"],
           "events": [{"seq": event["seq"], "at": event["at"], "title": event["title"]} for event in conn.execute(
               "SELECT seq,at,title FROM errand_events WHERE errand=? AND seq>? ORDER BY seq", (row["id"], after))],
           "frame_seq": _frames.get(row["id"], (0, b""))[0]}
    if row["status"] == "queued":
        out["queue_position"] = conn.execute(
            "SELECT count(*) FROM errands WHERE status='queued' AND rowid<=(SELECT rowid FROM errands WHERE id=?)",
            (row["id"],)).fetchone()[0]
    if row["reason"]:
        out["reason"] = row["reason"]
    if row["finished_at"]:
        out["finished_at"] = row["finished_at"]
    if row["status"] in FINISHED:
        if row["result"]:
            out["result"] = row["result"]
        if row["handover_json"]:
            out["handover"] = json.loads(row["handover_json"])
    return out


def step_payload(row) -> dict:
    """Everything the executor is given for a step. Tests hold these keys exactly: no person's data is added here."""
    return {"id": row["id"], "goal": row["goal"], "title": row["title"], "brief": BRIEF,
            "limit_s": CONFIG.errand_step_limit_s,
            "remaining_s": max(0, int((row["deadline_wall"] or _wall()) - _wall())), "frame": dict(FRAME)}


def _control(row, executor: str) -> dict:
    live = row is not None and row["executor"] == executor and row["status"] in ("assigned", "running")
    return {"cancel": not live, "watch": bool(live and row["watch_until"] > _wall())}


# ---------- routes ----------

def _routes():
    from .appapi import read_json
    from .appapi.audit import AuditRoute as Route
    from .appapi.auth import PRIVATE, device_required, respond
    from . import ledger

    def refuse(code, message, status, reason=None):
        error = {"code": code, "message": message}
        if reason:
            error["reason"] = reason
        return respond({"error": error}, status)

    def person_required(endpoint):
        @device_required
        @functools.wraps(endpoint)
        async def wrapped(request):
            if is_executor(request.state.patient):
                return refuse("person_only", "云手机不能用这个接口", 403)
            return await endpoint(request)
        return wrapped

    def executor_required(endpoint):
        @device_required
        @functools.wraps(endpoint)
        async def wrapped(request):
            if not is_executor(request.state.patient):
                return refuse("executor_only", "只有云手机能用这个接口", 403)
            seen(request.state.patient)
            return await endpoint(request)
        return wrapped

    def own(request):
        errand = request.path_params["errand_id"]
        if not ERRAND_RE.fullmatch(errand):
            return None
        return db.connect().execute("SELECT * FROM errands WHERE id=? AND patient=?",
                                    (errand, request.state.patient)).fetchone()

    def held(request):
        errand = request.path_params["errand_id"]
        if not ERRAND_RE.fullmatch(errand):
            return None
        return db.connect().execute("SELECT * FROM errands WHERE id=? AND executor=?",
                                    (errand, request.state.patient)).fetchone()

    def number(request, name, default, high):
        value = request.query_params.get(name, str(default))
        if not value.isdecimal() or len(value) > 12 or int(value) > high:
            raise ValueError(name)
        return int(value)

    not_found = functools.partial(refuse, "not_found", "找不到这一步", 404)

    @person_required
    async def start_errand(request):
        try:
            data = await read_json(request)
        except ledger.RuleError as exc:
            return respond({"error": exc.error}, 400)
        request_id, goal = data.get("request_id"), _text(data.get("goal"), GOAL_MAX + 1)
        if not isinstance(request_id, str) or not ids.REQUEST_RE.fullmatch(request_id):
            return refuse("invalid_argument", "请求编号格式有误", 400)
        if not goal or len(goal) > GOAL_MAX:
            return refuse("invalid_argument", "要办的事不能为空或过长", 400)
        title = _text(data.get("title"), TITLE_MAX) or goal[:16]
        result, outcome = create(request.state.patient, request_id, goal, title)
        if result is None:
            if outcome == "too_many":
                return refuse("too_many", "云手机同时在办的事太多了", 429)
            return refuse("cloud_unavailable", "云手机现在用不了", 503, outcome)
        return respond({"errand": result}, outcome)

    @person_required
    async def read_errand(request):
        try:
            after = number(request, "after", 0, 10 ** 9)
            wait = number(request, "wait", 0, 20)
        except ValueError:
            return refuse("invalid_argument", "参数有误", 400)
        known = request.query_params.get("status")
        deadline = time.monotonic() + wait
        while True:
            row = own(request)
            if row is None:
                return not_found()
            conn = db.connect()
            result = view(conn, row, after)
            if result["events"] or result["status"] != known or time.monotonic() >= deadline:
                return respond({"errand": result}, headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
            if await request.is_disconnected():
                return respond({"errand": result})
            await asyncio.sleep(min(.25, max(0.0, deadline - time.monotonic())))

    @person_required
    async def stop_errand(request):
        with db.tx() as conn:
            row = own(request)
            if row is None:
                return not_found()
            if row["status"] in ACTIVE:
                _finish(conn, row, "cancelled", "stopped")
            return respond({"errand": view(conn, conn.execute("SELECT * FROM errands WHERE id=?", (row["id"],)).fetchone())})

    @person_required
    async def watch_errand(request):
        try:
            data = await read_json(request)
        except ledger.RuleError as exc:
            return respond({"error": exc.error}, 400)
        watching = data.get("watching")
        if not isinstance(watching, bool):
            return refuse("invalid_argument", "请说明是否在看", 400)
        with db.tx() as conn:
            row = own(request)
            if row is None:
                return not_found()
            on = watching and row["status"] in ACTIVE
            conn.execute("UPDATE errands SET watch_until=? WHERE id=?", (_wall() + WATCH_S if on else 0, row["id"]))
        return respond({"watching": on, "status": row["status"]})

    @person_required
    async def read_frame(request):
        try:
            after = number(request, "after", 0, 10 ** 9)
            wait = number(request, "wait", 0, 10)
        except ValueError:
            return refuse("invalid_argument", "参数有误", 400)
        if own(request) is None:
            return not_found()
        errand = request.path_params["errand_id"]
        deadline = time.monotonic() + wait
        while True:
            seq, frame = _frames.get(errand, (0, b""))
            if seq > after and frame:
                return Response(frame, media_type="image/jpeg", headers={**PRIVATE, "X-Frame-Seq": str(seq)})
            if time.monotonic() >= deadline or await request.is_disconnected():
                return Response(status_code=204, headers=PRIVATE)
            await asyncio.sleep(min(.2, max(0.0, deadline - time.monotonic())))

    @executor_required
    async def claim_step(request):
        with db.tx() as conn:
            row = held(request)
            if row is None or row["status"] not in ("assigned", "running"):
                return refuse("not_assigned", "这一步不在这台手机上了", 409)
            if row["status"] == "assigned":
                conn.execute("UPDATE errands SET status='running',started_wall=? WHERE id=?", (_wall(), row["id"]))
            return respond({"step": step_payload(row)})

    @executor_required
    async def step_control(request):
        try:
            watching = number(request, "watching", 0, 1) == 1
            wait = number(request, "wait", 0, 20)
        except ValueError:
            return refuse("invalid_argument", "参数有误", 400)
        deadline = time.monotonic() + wait
        while True:
            row = held(request)
            if row is None:
                return not_found()
            control = _control(row, request.state.patient)
            if control["cancel"] or control["watch"] != watching or time.monotonic() >= deadline:
                return respond(control)
            if await request.is_disconnected():
                return respond(control)
            await asyncio.sleep(min(.25, max(0.0, deadline - time.monotonic())))

    @executor_required
    async def step_events(request):
        try:
            data = await read_json(request)
        except ledger.RuleError as exc:
            return respond({"error": exc.error}, 400)
        events = data.get("events")
        if not isinstance(events, list) or len(events) > 20:
            return refuse("invalid_argument", "步骤格式有误", 400)
        with db.tx() as conn:
            row = held(request)
            if row is None:
                return not_found()
            if row["status"] == "running":
                last = conn.execute("SELECT seq,title FROM errand_events WHERE errand=? ORDER BY seq DESC LIMIT 1",
                                    (row["id"],)).fetchone()
                seq, previous = (last["seq"], last["title"]) if last else (0, None)
                for event in events:
                    title = _text(event.get("title") if isinstance(event, dict) else None, EVENT_TITLE_MAX)
                    if not title or title == previous or seq >= EVENTS_MAX:
                        continue
                    seq += 1
                    previous = title
                    conn.execute("INSERT INTO errand_events(errand,seq,at,title) VALUES (?,?,?,?)",
                                 (row["id"], seq, clock.real.iso(), title))
            return respond(_control(row, request.state.patient))

    @executor_required
    async def step_frame(request):
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "image/jpeg":
            return refuse("invalid_argument", "画面要用 JPEG", 415)
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > FRAME_MAX_BYTES:
                return refuse("too_large", "画面太大", 413)
        row = held(request)
        if row is None:
            return not_found()
        control = _control(row, request.state.patient)
        accepted = control["watch"] and row["status"] == "running" and body[:3] == b"\xff\xd8\xff"
        if accepted:
            _frames[row["id"]] = (_frames.get(row["id"], (0, b""))[0] + 1, bytes(body))
        return respond({**control, "accepted": accepted})

    @executor_required
    async def finish_step(request):
        try:
            data = await read_json(request)
        except ledger.RuleError as exc:
            return respond({"error": exc.error}, 400)
        status = data.get("status")
        if status not in FINISHED:
            return refuse("invalid_argument", "结果状态有误", 400)
        result = data.get("result")
        if result is not None and not isinstance(result, str):
            return refuse("invalid_argument", "结果格式有误", 400)
        with db.tx() as conn:
            row = held(request)
            if row is None:
                return not_found()
            if row["status"] in ("assigned", "running"):
                handover = clean_handover(data.get("handover"))
                # A step that fell short but handed over what it found is partly done: the person sees what was found
                # and the chat carries on, not a failure (2026-12-07: 京东 product pages found, prices behind a login).
                if status == "failed" and handover and handover.get("found"):
                    status = "partial"
                _finish(conn, row, status, None if status in ("completed", "partial") else f"executor_{status}",
                        result=(result or "").strip()[:RESULT_MAX] or None, handover=handover)
            conn.execute("UPDATE executors SET errand=NULL WHERE patient=? AND errand=?", (request.state.patient, row["id"]))
            _frames.pop(row["id"], None)
            _assign(conn)
        return respond({"ok": True})

    return [
        Route("/app/v1/errands", start_errand, methods=["POST"]),
        Route("/app/v1/errands/{errand_id}", read_errand),
        Route("/app/v1/errands/{errand_id}/stop", stop_errand, methods=["POST"]),
        Route("/app/v1/errands/{errand_id}/watch", watch_errand, methods=["POST"]),
        Route("/app/v1/errands/{errand_id}/frame", read_frame),
        Route("/app/v1/executor/steps/{errand_id}/start", claim_step, methods=["POST"]),
        Route("/app/v1/executor/steps/{errand_id}/control", step_control),
        Route("/app/v1/executor/steps/{errand_id}/events", step_events, methods=["POST"]),
        Route("/app/v1/executor/steps/{errand_id}/frame", step_frame, methods=["POST"]),
        Route("/app/v1/executor/steps/{errand_id}/finish", finish_step, methods=["POST"]),
    ]


def routes():
    return _routes()


# ---------- operator command ----------

def create_executor(label: str) -> tuple[str, str]:
    """A new service account enrolled as an executor: (account id, recovery code to sign the cloud phone's app in)."""
    from . import auth, installations

    with db.tx() as conn:
        patient = installations._allocate(conn, auth.static_device_patients())
        if patient is None:
            raise RuntimeError("no account id is free")
        # No installation token hashes to this placeholder; the cloud phone's app takes the account over with the code.
        conn.execute("INSERT INTO installations(digest,owner) VALUES (?,?)",
                     (installations.digest("executor-unbound." + secrets.token_hex(32)), patient))
        code = installations._rotate(conn, patient)
        conn.execute("INSERT INTO executors(patient,label,enrolled_at) VALUES (?,?,?)", (patient, label, clock.real.iso()))
    return patient, code


def remove_executor(patient: str) -> bool:
    with db.tx() as conn:
        row = conn.execute("SELECT * FROM executors WHERE patient=?", (patient,)).fetchone()
        if row is None:
            return False
        for errand in conn.execute("SELECT * FROM errands WHERE executor=? AND status IN ('assigned','running')",
                                   (patient,)).fetchall():
            _finish(conn, errand, "failed", "executor_removed")
        conn.execute("DELETE FROM executors WHERE patient=?", (patient,))
    return True


def cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m superline executor", description="Cloud phone executors (P0).")
    sub = parser.add_subparsers(dest="command", required=True)
    make = sub.add_parser("create", help="create a service account enrolled as an executor; prints its recovery code")
    make.add_argument("--label", default="云手机")
    sub.add_parser("list", help="enrolled executors, when each was last seen and the step it holds")
    drop = sub.add_parser("remove", help="stop using an account as an executor (the account stays)")
    drop.add_argument("account")
    args = parser.parse_args(argv)
    # Never create a stray database: the command runs with the service's environment against its existing file.
    if not CONFIG.db_path.is_file():
        print(f"no service database at {CONFIG.db_path}; run with the service environment (SUPERLINE_HOME)",
              file=sys.stderr)
        return 2
    if args.command == "create":
        label = _text(args.label, 40) or "云手机"
        patient, code = create_executor(label)
        print(f"executor account {patient} ({label})")
        print(f"recovery code {code}  — enter it on the cloud phone's first-run page (用恢复码找回)")
        return 0
    if args.command == "list":
        now = _wall()
        for row in executors():
            last = "never" if row["seen_wall"] is None else f"{int(now - row['seen_wall'])} s ago"
            print(f"{row['patient']}\t{row['label']}\tenrolled {row['enrolled_at']}\tseen {last}\tstep {row['errand'] or '-'}")
        return 0
    if not ids.PATIENT_RE.fullmatch(args.account):
        parser.error("account id must be P followed by six digits")
    if not remove_executor(args.account):
        print(f"{args.account} is not an executor", file=sys.stderr)
        return 1
    print(f"{args.account} is no longer an executor")
    return 0

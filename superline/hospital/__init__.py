"""Hospital browsing, appointment, and patient record routes."""
import hashlib
import secrets
import time
from datetime import timedelta
from functools import wraps
from html import escape
from urllib.parse import urlencode

from starlette.responses import HTMLResponse, RedirectResponse

from .. import auth, clock, db, ledger, profile
from ..appapi.audit import AuditRoute as Route
from ..appapi.auth import PRIVATE
from . import bookings, capacity, care_team, reports

SESSION_TTL = 12 * 3600


def init():
    bookings.init()


def page(title, body, *, status=200, operator=False, login=False):
    brand = "superline" if operator or login else escape(capacity.HOSPITAL_NAME)
    root = "/" if login else "/admin/" if operator else "/hospital/"
    nav = "" if operator or login else '<a href="/hospital/mine">我的</a>'
    foot = "运维服务" if operator else "就诊服务"
    return HTMLResponse(f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} · {brand}</title>
<link rel="stylesheet" href="/static/hospital/hospital.css">
</head>
<body>
<header><div class="frame masthead"><a href="{root}">{brand}</a>{nav}</div></header>
<main class="frame"><h1>{escape(title)}</h1>{body}</main>
<footer class="frame">{brand} · {foot} · {clock.real.today().isoformat()}</footer>
</body></html>""", status, headers=PRIVATE)


def _patient(request):
    if header := request.headers.get("authorization"):
        patient = auth.device_patient(header)
        return patient if patient and profile.simulated_hospital(patient) else None
    token = request.cookies.get("sl_hospital")
    if token and len(token) < 100:
        row = db.connect().execute("SELECT patient FROM hospital_sessions WHERE token_hash=? AND expires_wall>?",
                                   (hashlib.sha256(token.encode()).hexdigest(), time.time())).fetchone()
        if row and profile.simulated_hospital(row[0]):
            return row[0]
    return None


def _login_form(message="", status=401):
    warning = f'<p role="alert">{escape(message)}</p>' if message else ""
    return page("进入我的就诊服务", f"""{warning}
<form class="panel" action="/hospital/login" method="post">
<label>就诊卡号<input name="card" inputmode="numeric" autocomplete="off" required maxlength="20"></label>
<label>姓名<input name="name" autocomplete="name" required maxlength="30"></label>
<button>进入我的页面</button>
</form>""", status=status, login=True)


def hospital_access(endpoint):
    @wraps(endpoint)
    async def authenticated(request):
        if _patient(request) or (not request.headers.get("authorization") and auth.operator_ok(request)):
            return await endpoint(request)
        # The login shell does not disclose the directory or give access to any appointment.
        return _login_form()
    return authenticated


@hospital_access
async def home(request):
    tiles = "".join(f'<a class="tile" href="/hospital/book/{key}">{escape(spec.get("booking_label", spec["label"]))}预约</a>'
                    for key, spec in capacity.SERVICES.items())
    return page("线上就诊服务", f"""
<div class="tile-grid">{tiles}
<a class="tile" href="/hospital/mine">我的预约</a>
<a class="tile" href="/hospital/reports">检验报告</a>
<a class="tile" href="/hospital/visits">就诊记录</a>
</div>
<nav class="links" aria-label="医院信息"><a href="/hospital/departments">科室和医生</a><a href="/hospital/notices">停诊通知</a></nav>""")


@hospital_access
async def departments(request):
    panels = []
    for key, spec in capacity.DEPARTMENTS.items():
        doctors = (capacity.DOCTORS[doctor] for doctor in capacity.clinic_doctors(key))
        rows = "".join(f"<li><strong>{escape(doc['name'])} {escape(doc['title'])}</strong><br>{escape(doc['focus'])}</li>"
                       for doc in doctors)
        roster = f"<ul>{rows}</ul>" if rows else ""
        panels.append(f"<section class='panel'><h2>{escape(spec['name'])}</h2><p>{escape(spec['place'])}</p>{roster}</section>")
    return page("科室和医生", "".join(panels))


@hospital_access
async def notices(request):
    active = [notice for (day, _), notice in capacity.CLOSURES.items() if day >= clock.real.today().isoformat()]
    body = "".join(f"<li>{escape(notice)}</li>" for notice in active)
    return page("停诊通知", f'<section class="panel">{f"<ul>{body}</ul>" if body else "<p>暂无停诊通知。</p>"}</section>')


async def login(request):
    if request.headers.get("authorization") and not _patient(request):
        return _login_form()
    async with request.form(max_fields=4, max_files=0) as form:
        card, name = form.get("card", ""), form.get("name", "")
    # Each patient's card number and name are a profile record (seed data); no patient is built in.
    patient = profile.hospital_patient(card, name)
    if patient is None or (request.headers.get("authorization") and patient != _patient(request)):
        return _login_form("就诊卡号或姓名不符，请核对后重试。")
    token = secrets.token_urlsafe(32)
    expires = time.time() + SESSION_TTL
    with db.tx() as conn:
        conn.execute("DELETE FROM hospital_sessions WHERE expires_wall<=?", (time.time(),))
        conn.execute("INSERT INTO hospital_sessions VALUES (?,?,?)",
                     (hashlib.sha256(token.encode()).hexdigest(), patient, expires))
    response = RedirectResponse("/hospital/mine", status_code=303, headers=PRIVATE)
    response.set_cookie("sl_hospital", token, max_age=SESSION_TTL, path="/hospital", httponly=True,
                        samesite="strict", secure=request.url.scheme == "https")
    return response


@hospital_access
async def book(request):
    service = request.path_params["service"]
    if service not in capacity.SERVICES:
        return page("找不到预约项目", "", status=404)
    today = clock.real.today()
    days = [(today + timedelta(days=i)).isoformat() for i in range(8)]
    day = request.query_params.get("d", days[1])
    if day not in days:
        return page("请选择预约日期", '<a href="/hospital/">返回首页</a>', status=400)
    patient = _patient(request)
    department, doctor = None, None
    if capacity.is_clinic(service):
        try:
            department, doctor, choices = care_team.select(
                patient, dept=request.query_params.get("dept"), doctor=request.query_params.get("doctor"))
        except ledger.RuleError as exc:
            return page(str(exc), '<a href="/hospital/book/clinic">查看门诊</a>', status=400)
        if choices:
            links = []
            for choice in choices:
                query = urlencode({"d": day, "dept": choice["department_id"], "doctor": choice.get("doctor", "")})
                label = " · ".join(filter(None, (choice["department"], choice.get("doctor_name"))))
                links.append(f'<li><a href="?{escape(query)}">{escape(label)}</a></li>')
            return page(care_team.CHOICE_MESSAGE, f"<ul>{''.join(links)}</ul>")
    selection = {key: value for key, value in (("dept", department), ("doctor", doctor)) if value}
    links = "".join(f'<a href="?{escape(urlencode({"d": d, **selection}))}" '
                    f'{"aria-current=date" if day == d else ""}>{d[5:]}</a>' for d in days)
    spec = capacity.service_spec(service, department)
    rows = []
    for item in bookings.slots(service, today + timedelta(days=days.index(day)), department=department, doctor=doctor):
        desc = f"{item['time']}　{escape(item.get('doctor_name', ''))}　余 {item['remaining']}"
        if patient:
            rows.append(f"""<form class="slot" action="/hospital/hold" method="post">
<span>{desc}</span><input type="hidden" name="service" value="{service}">
<input type="hidden" name="date" value="{day}"><input type="hidden" name="time" value="{item['time']}">
<input type="hidden" name="dept" value="{item.get('doctor', '')}"><button>约这个时间</button>
</form>""")
        else:
            rows.append(f'<p class="slot">{desc}</p>')
    if not rows:
        rows.append("<p>当日没有可预约时段。</p>")
    login_link = "" if patient else '<p><a href="/hospital/mine">填写就诊卡号和姓名后预约</a></p>'
    return page(spec["label"] + "预约", f"""<p>{escape(spec['prep'])}</p>
<nav class="dates" aria-label="预约日期">{links}</nav>{login_link}
<section class="panel"><h2>{day} 的时段</h2>{''.join(rows)}</section>""")


async def hold(request):
    patient = _patient(request)
    if not patient:
        return _login_form()
    async with request.form(max_fields=6, max_files=0) as form:
        item = {key: form.get(key, "") for key in ("service", "date", "time", "dept")}
    try:
        bookings.propose(patient, {"items": [item], "request_id": "web-hold-" + secrets.token_hex(12)})
    except (ledger.RuleError, ValueError):
        return page("这个时间约不了", '<a href="/hospital/">请返回重新选择时段</a>', status=400)
    return RedirectResponse("/hospital/mine", status_code=303, headers=PRIVATE)


def _booking_rows(rows):
    status = {"attended": "办好了", "booked": "要办", "pending_confirmation": "打了没？跟 SuperLine 说一声"}
    return "".join(
        f"<li><strong>{escape(bookings.booking_label(row))}</strong>　{status.get(row['status'], '已结束')}"
        f"<br>{row['date']} {row['time']}<br>预约号 {escape(row['id'])}</li>" for row in rows
    )


async def mine(request):
    patient = _patient(request)
    if not patient:
        return _login_form()
    drafts = []
    for draft in bookings.list_proposals(patient):
        items = "".join(f"<li>{escape(item['label'])}　{item['date']} {item['time']}</li>" for item in draft["items"])
        drafts.append(f"""<section class="panel"><h2>等你点同意</h2><ul>{items}</ul>
<p>回 SuperLine 点同意就约上。</p></section>""")
    rows = _booking_rows(bookings.list_bookings(patient))
    entries = f"<ul>{rows}</ul>" if rows else "<p>暂无预约。</p>"
    return page("我的预约", f"""<p>{escape(profile.value(patient, "address_as", "我的就诊卡"))}</p>{''.join(drafts)}
<section class="panel"><h2>预约记录</h2>{entries}</section>
<nav class="links"><a href="/hospital/reports">检验报告</a><a href="/hospital/visits">就诊记录</a></nav>""")


async def confirm(request):
    patient = _patient(request)
    if not patient:
        return _login_form()
    async with request.form(max_fields=4, max_files=0) as form:
        ref, token = form.get("proposal_id", ""), form.get("confirm_token")
    try:
        bookings.submit(patient, {"request_id": "web-book-" + secrets.token_hex(12), "proposal_id": ref, "confirm_token": token})
    except ledger.RuleError as exc:
        if exc.error["code"].startswith("confirm"):
            return page("回 SuperLine 点同意就约上。", '<a href="/hospital/mine">返回我的预约</a>', status=403)
        return page(str(exc), '<a href="/hospital/mine">返回我的预约</a>', status=400)
    return RedirectResponse("/hospital/mine", status_code=303, headers=PRIVATE)


async def report_list(request):
    patient = _patient(request)
    if not patient:
        return _login_form()
    rows = "".join(f'<li><a href="/hospital/report/{report["id"]}">{report["date"]}　{report["panel"]}</a></li>'
                   for report in reports.list_reports(db.connect(), patient))
    return page("检验报告", f'<section class="panel">{f"<ul>{rows}</ul>" if rows else "<p>暂无检验报告。</p>"}</section>')


async def report_detail(request):
    patient = _patient(request)
    if not patient:
        return _login_form()
    report = reports.get_report(db.connect(), patient, request.path_params["id"])
    if report is None:
        return page("找不到这份报告", '<a href="/hospital/reports">返回检验报告</a>', status=404)
    rows = "".join(
        f"<dt>{item['name']}</dt><dd><strong>{item['value']} {item['unit']} {item['flag']}</strong>"
        f"<br>参考范围　{item['reference']}</dd>" for item in report["items"]
    )
    return page(report["panel"], f"""<section class="panel">
<p>来源　{report['source_label']}<br>采样日期　{report['date']}<br>报告日期　{report['ready_at'][:10]}</p>
<dl>{rows}</dl></section><a href="/hospital/reports">返回检验报告</a>""")


async def visits(request):
    patient = _patient(request)
    if not patient:
        return _login_form()
    rows = _booking_rows(bookings.list_bookings(patient, status="attended"))
    body = f"<ul>{rows}</ul>" if rows else "<p>暂无就诊记录。</p>"
    return page("就诊记录", f'<section class="panel">{body}</section>')


def routes():
    return [
        Route("/hospital/", home), Route("/hospital/departments", departments), Route("/hospital/notices", notices),
        Route("/hospital/login", login, methods=["POST"]), Route("/hospital/book/{service}", book),
        Route("/hospital/hold", hold, methods=["POST"]), Route("/hospital/mine", mine),
        Route("/hospital/confirm", confirm, methods=["POST"]), Route("/hospital/reports", report_list),
        Route("/hospital/report/{id}", report_detail), Route("/hospital/visits", visits),
    ]

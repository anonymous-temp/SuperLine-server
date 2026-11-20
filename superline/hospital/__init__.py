"""临江医院 browsing, appointment, and patient record routes."""
import hashlib
import hmac
import secrets
import time
from datetime import timedelta
from html import escape

from starlette.responses import HTMLResponse, RedirectResponse

from .. import clock, db, ids, ledger
from ..appapi.audit import AuditRoute as Route
from ..appapi.auth import PRIVATE
from . import bookings, capacity, reports

NAME, CARD = "周建国", "88430217"
SESSION_TTL = 12 * 3600


def init():
    bookings.init()


def page(title, body, *, status=200, operator=False):
    brand = "Super-Line" if operator else "临江医院"
    root = "/admin/" if operator else "/hospital/"
    nav = "" if operator else '<a href="/hospital/mine">我的</a>'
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
    token = request.cookies.get("sl_hospital")
    if token and len(token) < 100:
        row = db.connect().execute("SELECT patient FROM hospital_sessions WHERE token_hash=? AND expires_wall>?",
                                   (hashlib.sha256(token.encode()).hexdigest(), time.time())).fetchone()
        if row:
            return row[0]
    return None


def _login_form(message="", status=401):
    warning = f'<p role="alert">{escape(message)}</p>' if message else ""
    return page("进入我的就诊服务", f"""{warning}
<form class="panel" action="/hospital/login" method="post">
<label>就诊卡号<input name="card" inputmode="numeric" autocomplete="off" required maxlength="20"></label>
<label>姓名<input name="name" autocomplete="name" required maxlength="30"></label>
<button>进入我的页面</button>
</form>""", status=status)


async def home(request):
    return page("线上就诊服务", """
<div class="tile-grid">
<a class="tile" href="/hospital/book/lab">检验抽血预约</a>
<a class="tile" href="/hospital/book/inject">注射室预约</a>
<a class="tile" href="/hospital/book/clinic">门诊预约</a>
<a class="tile" href="/hospital/mine">我的预约</a>
<a class="tile" href="/hospital/reports">检验报告</a>
<a class="tile" href="/hospital/visits">就诊记录</a>
</div>
<nav class="links" aria-label="医院信息"><a href="/hospital/departments">科室和医生</a><a href="/hospital/notices">停诊通知</a></nav>""")


async def departments(request):
    doctors = "".join(
        f"<li><strong>{doc['name']} {doc['title']}</strong><br>{doc['focus']}</li>" for doc in capacity.DOCTORS.values()
    )
    return page("科室和医生", f"""
<section class="panel"><h2>泌尿外科</h2><p>门诊楼二层，提供前列腺疾病随访与尿控康复。</p><ul>{doctors}</ul></section>
<section class="panel"><h2>检验科与注射室</h2><p>位于门诊楼一层。请选择对应项目查看可预约时段。</p></section>""")


async def notices(request):
    active = [notice for (day, _), notice in capacity.CLOSURES.items() if day >= clock.real.today().isoformat()]
    body = "".join(f"<li>{escape(notice)}</li>" for notice in active)
    return page("停诊通知", f'<section class="panel">{f"<ul>{body}</ul>" if body else "<p>暂无停诊通知。</p>"}</section>')


async def login(request):
    async with request.form(max_fields=4, max_files=0) as form:
        card, name = form.get("card", ""), form.get("name", "")
    matches_card = hmac.compare_digest("".join(card.split()).encode(), CARD.encode())
    matches_name = hmac.compare_digest(name.strip().encode(), NAME.encode())
    if not (matches_card and matches_name):
        return _login_form("就诊卡号或姓名不符，请核对后重试。")
    token = secrets.token_urlsafe(32)
    expires = time.time() + SESSION_TTL
    with db.tx() as conn:
        conn.execute("DELETE FROM hospital_sessions WHERE expires_wall<=?", (time.time(),))
        conn.execute("INSERT INTO hospital_sessions VALUES (?,?,?)",
                     (hashlib.sha256(token.encode()).hexdigest(), ids.ZHOU, expires))
    response = RedirectResponse("/hospital/mine", status_code=303, headers=PRIVATE)
    response.set_cookie("sl_hospital", token, max_age=SESSION_TTL, path="/hospital", httponly=True,
                        samesite="strict", secure=request.url.scheme == "https")
    return response


async def book(request):
    service = request.path_params["service"]
    if service not in capacity.SERVICES:
        return page("找不到预约项目", "", status=404)
    today = clock.real.today()
    days = [(today + timedelta(days=i)).isoformat() for i in range(8)]
    day = request.query_params.get("d", days[1])
    if day not in days:
        return page("请选择预约日期", '<a href="/hospital/">返回首页</a>', status=400)
    links = "".join(f'<a href="?d={d}" {"aria-current=date" if day == d else ""}>{d[5:]}</a>' for d in days)
    spec = capacity.SERVICES[service]
    rows = []
    patient = _patient(request)
    for item in bookings.slots(service, today + timedelta(days=days.index(day))):
        desc = f"{item['time']}　{item.get('doctor_name', '')}　余 {item['remaining']}"
        if patient:
            rows.append(f"""<form class="slot" action="/hospital/hold" method="post">
<span>{desc}</span><input type="hidden" name="service" value="{service}">
<input type="hidden" name="date" value="{day}"><input type="hidden" name="time" value="{item['time']}">
<input type="hidden" name="dept" value="{item.get('doctor', '')}"><button>保留时段</button>
</form>""")
        else:
            rows.append(f'<p class="slot">{desc}</p>')
    if not rows:
        rows.append("<p>当日没有可预约时段。</p>")
    login_link = "" if patient else '<p><a href="/hospital/mine">填写就诊卡号和姓名后预约</a></p>'
    return page(spec["label"] + "预约", f"""<p>{spec['prep']}</p>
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
        return page("时段无法保留", '<a href="/hospital/">请返回重新选择时段</a>', status=400)
    return RedirectResponse("/hospital/mine", status_code=303, headers=PRIVATE)


def _booking_rows(rows):
    status = {"attended": "已完成", "booked": "已预约", "pending_confirmation": "待确认"}
    return "".join(
        f"<li><strong>{capacity.SERVICES[row['service']]['label']}</strong>　{status.get(row['status'], '已结束')}"
        f"<br>{row['date']} {row['time']}<br>预约号 {escape(row['id'])}</li>" for row in rows
    )


async def mine(request):
    patient = _patient(request)
    if not patient:
        return _login_form()
    drafts = []
    for draft in bookings.list_proposals(patient):
        ref = draft["proposal_id"]
        items = "".join(f"<li>{item['label']}　{item['date']} {item['time']}</li>" for item in draft["items"])
        drafts.append(f"""<section class="panel"><h2>待确认预约</h2><ul>{items}</ul>
<p>请在 Super-Line 里确认后提交。</p>
<form action="/hospital/confirm" method="post">
<input type="hidden" name="proposal_id" value="{ref}">
<label>确认凭证<input type="password" name="confirm_token" autocomplete="off"></label>
<button>确认提交</button></form></section>""")
    rows = _booking_rows(bookings.list_bookings(patient))
    entries = f"<ul>{rows}</ul>" if rows else "<p>暂无预约。</p>"
    return page("我的预约", f"""<p>{NAME} · 就诊卡尾号 0217</p>{''.join(drafts)}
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
            return page("请在 Super-Line 里确认后提交", '<a href="/hospital/mine">返回我的预约</a>', status=403)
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

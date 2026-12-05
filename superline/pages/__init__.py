"""Authenticated patient pages and their small in-process data API."""
from __future__ import annotations

import json
import logging
from collections import defaultdict

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .. import auth, clock, ledger, points, wm
from ..appapi.auth import PRIVATE
from ..config import ROOT
from ..integrations import frontier
from ..medical.patient_copy import display_value
from ..integrations import trials_catalogue
from ..tools import memory, memory_groups, memory_items, trials
from ..integrations.trials_v2.view import recruiting_now

log = logging.getLogger("superline.pages")
ASSETS = ROOT / "web" / "m"
# Keep the version in the page links and ES module imports in sync.
ASSET_VERSION = "7"
ASSET_VERSIONS = {"trajectory.js": "9", "foryou.js": "10", "course.js": "2", "course.css": "1"}
CATEGORIES = {"about", "habit", "doing"}
SERVICE_LABELS = {"inject": "打针", "clinic": "复诊", "lab": "抽血"}


def times(now=None):
    now = now or clock.real.now()
    return {"server_time": clock.real.iso(now), "today": now.date().isoformat()}


def patient_or_error(request, *, page=False):
    patient = auth.page_patient(request)
    if patient:
        return patient, None
    error = {"code": "unauthorized", "message": "页面过期了，回 SuperLine 再点开。", "retry": False}
    if page:
        return None, HTMLResponse(
            "<!doctype html><html lang='zh-CN'><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>页面过期了</title><body style='font:20px/1.7 sans-serif;padding:32px'>页面过期了，回 SuperLine 再点开。</body></html>",
            status_code=401, headers=PRIVATE,
        )
    return None, JSONResponse({"ok": False, "error": error, **times()}, status_code=401, headers=PRIVATE)


def finish(request, response):
    if request.query_params.get("t") is not None and auth.page_patient(request):
        response.set_cookie(
            "sl_page", request.query_params["t"], max_age=auth.PAGE_TTL_S, path="/m",
            httponly=True, secure=request.url.scheme == "https", samesite="lax",
        )
    return response


def data_response(request, data, status_code=200):
    return finish(request, JSONResponse(display_value({**data, **times()}), status_code=status_code, headers=PRIVATE))


def error_response(request, code, message, status_code=400, retry=False):
    return data_response(request, {"ok": False, "error": {"code": code, "message": message, "retry": retry}}, status_code)


def page(name):
    async def serve(request):
        patient, error = patient_or_error(request, page=True)
        if error:
            return error
        return finish(request, FileResponse(ASSETS / f"{name}.html", media_type="text/html", headers=PRIVATE))

    return serve


class PatientAssets(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if path.endswith((".css", ".js")) and response.status_code in (200, 304):
            versioned = Request(scope).query_params.get("v") == ASSET_VERSIONS.get(path, ASSET_VERSION)
            response.headers["Cache-Control"] = ("public, max-age=31536000, immutable" if versioned
                                                 else "public, max-age=0, must-revalidate")
        return response


def unavailable(message="没打开，等会儿再试。"):
    return {"code": "unavailable", "message": message, "retry": True}


def lab_trends(patient, now):
    by_point = defaultdict(dict)
    measurements = ledger.LAB_POINTS | ledger.VITAL_POINTS
    for row in ledger.patient_facts(patient, now=now):
        key = row["point"]
        if key in measurements and row["source_kind"] != "sim" and type(row["value"]) in (int, float):
            by_point[key].setdefault(ledger.display_observed(row)[:10], ledger.display_fact(row))
    return [{"point": key, "label": points.ALL[key].name, "unit": points.ALL[key].unit,
             "history": list(reversed(rows.values()))}
            for key, rows in by_point.items() if len(rows) >= 2]


async def trajectory_data(request):
    patient, error = patient_or_error(request)
    if error:
        return error
    problems = {}
    now = clock.real.now()
    spec = None
    try:
        spec = wm.disease_of(patient, now)
        history = ledger.patient_facts(patient, point=spec.outcome["points"][0], now=now) if spec else []
        history.sort(key=lambda row: (row["observed_at"], row["id"]))
        trends = lab_trends(patient, now)
    except Exception:
        log.exception("patient trajectory facts unavailable")
        history, trends = [], []
        problems["history"] = unavailable("以前的指标记录暂时打不开。")
    try:
        timeline = ledger.timeline(patient, as_of=now.isoformat())
        tasks = task_list(timeline) + appointment_tasks(patient, now)
        tasks.sort(key=lambda item: (item["done"], item["date"] or "", item["time"] or ""))
    except Exception:
        log.exception("patient trajectory tasks unavailable")
        tasks, problems["tasks"] = [], unavailable("要办的事暂时打不开。")
    labs = [task for task in tasks if task["id"].startswith("lab:")]
    labs.sort(key=lambda row: row["date"] or "", reverse=True)
    data = {"patient": patient, "history": [ledger.display_fact(row) for row in history],
            "disease": spec.public if spec else None, "tasks": tasks,
            "labs": labs[:12], "lab_trends": trends, "errors": problems}
    if request.query_params.get("include_peers") != "0":
        data["peers"] = await peer_comparison(patient, problems)
    return data_response(request, {**data, "ok": not problems})


async def peer_comparison(patient, problems):
    try:
        peers = await run_in_threadpool(wm.peers, {"patient": patient}, now=clock.real.now())
        position = peers.get("position") or {}
        percentile = position.get("percentile")
        text = peers.get("message") or "暂时比不了。"
        if isinstance(percentile, (int, float)):
            text = f"在模型参考组中，{percentile:g}% 的指标值高于你的这项记录（相同值按一半计）。"
        return {"position": position, "estimate": True, "text": text}
    except Exception:
        log.exception("patient peers unavailable")
        problems["peers"] = unavailable("暂时比不了。")
        return None


async def course_map_data(request):
    patient, error = patient_or_error(request)
    if error:
        return error
    from .. import course_map

    try:
        doc = await course_map.build(patient)
    except Exception:
        log.exception("patient course map unavailable")
        return error_response(request, "unavailable", "路线图暂时打不开。", 503, True)
    return data_response(request, {"ok": True, "patient": patient, **course_map.public(doc)})


async def course_map_act(request):
    """One action shown on the map: a reminder, or a message into the conversation (docs/design/course-map.md)."""
    patient, error = patient_or_error(request)
    if error:
        return error
    from .. import course_map

    try:
        action = (await body_json(request)).get("action")
        if not isinstance(action, str) or not 1 <= len(action) <= 120:
            raise ValueError("再点一次试试。")
        result = await course_map.act(patient, action)
    except ValueError as exc:
        return error_response(request, "invalid_argument", str(exc))
    except ledger.RuleError as exc:
        return memory_error(request, exc)
    return data_response(request, {"ok": True, "action": action, "result": result, "message": result["message"]})


async def trajectory_peers(request):
    patient, error = patient_or_error(request)
    if error:
        return error
    problems = {}
    peers = await peer_comparison(patient, problems)
    return data_response(request, {"ok": not problems, "patient": patient, "peers": peers, "errors": problems})


def appointment_tasks(patient, now):
    """Visits the person booked with their own hospital (appointment_record) are upcoming tasks too."""
    from ..tools import appointments

    out = []
    for row in appointments.upcoming(patient, now.date()):
        purpose = row["purpose"]
        label = purpose if len(purpose) <= 30 else purpose[:29] + "…"
        detail = " · ".join(filter(None, (row["department"], row["doctor"], row["place"])))
        out.append({"id": f"appointment:{row['id']}", "kind": "clinic", "label": label, "date": row["date"],
                    "time": row["time"], "detail": detail, "done": False, "status": "booked"})
    return out


def task_list(timeline):
    tasks = []
    seen_scales = set()
    for item in timeline:
        data = item.get("data") or {}
        if item.get("kind") == "booking":
            service = data.get("service")
            if service not in SERVICE_LABELS:
                continue
            status = data.get("status")
            tasks.append({
                "id": f"booking:{data.get('id')}", "kind": service, "label": SERVICE_LABELS[service],
                "date": data.get("date"), "time": data.get("time"), "detail": data.get("dept") or "",
                "done": status in {"attended", "completed", "done", "finished"}, "status": status,
            })
        elif item.get("kind") == "fact":
            when = (ledger.display_observed(data) if data.get("observed_at") else item.get("at") or "")[:10]
            if data.get("source_kind") == "scale" and when not in seen_scales:
                seen_scales.add(when)
                tasks.append({"id": f"scale:{when}", "kind": "scale", "label": "问卷", "date": when,
                              "time": None, "detail": "已完成", "done": True, "status": "done"})
            elif data.get("point") == "x_injection":
                tasks.append({"id": f"injection:{data.get('id')}", "kind": "inject", "label": "打针", "date": when,
                              "time": None, "detail": "已完成", "done": True, "status": "done"})
            elif data.get("source_kind") in ledger.SOURCE_LABELS:
                point = points.ALL.get(data["point"])
                # Recent labs are measured values; registry fields of the lab group (which panels, yes/no) are not.
                if data["point"] not in ledger.LAB_POINTS or type(data.get("value")) not in (int, float):
                    continue
                unit = data.get("unit") or (point.unit if point else "")
                name = data["name"]
                value = data["value"]
                value = f"{value:g}" if isinstance(value, (float, int)) else str(value)
                shown = data.get("qualifier", "") + value
                flag = data.get("flag", "")
                detail = f"{name} {shown}"
                if flag and data.get("flag_source") == "reference_range":
                    detail += f" {flag}"
                reference = data.get("reference_range")
                sub = " · ".join(filter(None, (unit, f"参考 {reference}" if reference else "",
                                                 data.get("source_label"), data.get("flag_label"))))
                flags = {key: data[key] for key in ("flag_source", "flag_label") if key in data}
                tasks.append({"id": f"lab:{data.get('id')}", "kind": "lab", "label": "化验", "date": when,
                              "time": None, "detail": detail, "reference": sub, "done": True, "status": "done",
                              "flag": flag, **flags})
    tasks.sort(key=lambda item: (item["done"], item["date"] or ("9999-12-31" if not item["done"] else ""), item["time"] or ""),
               reverse=False)
    return tasks


async def ledger_data(request):
    patient, error = patient_or_error(request)
    if error:
        return error
    query = request.query_params
    try:
        rows = ledger.patient_facts(patient, point=query.get("point"), since=query.get("since"), until=query.get("until"))
    except Exception:
        log.exception("patient ledger unavailable")
        return data_response(request, {"ok": False, "patient": patient, "facts": [], "error": unavailable("暂时打不开你的记录。")})
    return data_response(request, {"ok": True, "patient": patient, "facts": rows})


def forecast_arguments(request, patient):
    try:
        weeks = int(request.query_params.get("weeks", 16))
        n = int(request.query_params.get("n", 1000))
    except ValueError:
        raise ValueError("周数和计算次数要填整数。") from None
    if not 4 <= weeks <= 52 or not 1 <= n <= 2000:
        raise ValueError("周数或计算次数超出范围。")
    scenario_name = request.query_params.get("scenario", "current")
    spec = wm.disease_of(patient, clock.real.now())
    choices = {f"fork-{index}": fork["scenario"] for index, fork in enumerate(spec.forks())} if spec else {}
    if spec and "pfmt_sets_per_day" in spec.actions:
        choices["training"] = {"pfmt_sets_per_day": 3}
    if scenario_name != "current" and scenario_name not in choices:
        raise ValueError("这种情况暂时算不了。")
    scenario = choices.get(scenario_name)
    return {"patient": patient, "weeks": weeks, "n": n, "scenario": scenario, "stream": True}


async def forecast_data(request):
    patient, error = patient_or_error(request)
    if error:
        return error
    try:
        req = forecast_arguments(request, patient)
    except ValueError as exc:
        return error_response(request, "invalid_argument", str(exc))

    async def lines():
        now = clock.real.now()
        stamp = times(now)
        try:
            async for line in wm.predict_stream(req, now=now):
                payload = display_value({**line, **stamp})
                yield json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"
        except Exception:
            log.exception("patient forecast unavailable")
            yield json.dumps({"type": "end", "error": unavailable("往后会怎样，暂时算不出来。"), **times()},
                             ensure_ascii=False, separators=(",", ":")) + "\n"

    return finish(request, StreamingResponse(lines(), media_type="application/x-ndjson", headers=PRIVATE))


async def memory_data(request):
    patient, error = patient_or_error(request)
    if error:
        return error
    data = await memory.patient_snapshot(patient, poll=request.query_params.get("poll"))
    projected = memory_items.project(patient, data, hidden=True)
    visible = [line for line in projected if not line.get("forgotten")]
    archived = [line for line in projected if line.get("forgotten")]
    data["forgotten"] += [{**line, "restorable": True} for line in archived]
    data["groups"] = {category: [line for line in visible if line["category"] == category]
                      for category in data["groups"]}
    return data_response(request, {"ok": True, "patient": patient, **data,
                                   "items": await memory_groups.assign(patient, memory_items.public(visible)),
                                   "memory_enabled": memory_items.enabled(patient)})


async def body_json(request):
    try:
        body = await request.json()
    except (UnicodeError, ValueError):
        raise ValueError("请求内容必须是有效的对象。") from None
    if not isinstance(body, dict):
        raise ValueError("请求内容必须是一个对象。")
    return body


def memory_error(request, exc):
    status = {"not_found": 404, "unavailable": 503}.get(exc.code, 400)
    message = "暂时打不开，等会儿再试。" if status == 503 else exc.message
    return error_response(request, exc.code, message, status, exc.retry)


async def memory_forget(request):
    patient, error = patient_or_error(request)
    if error:
        return error
    try:
        body = await body_json(request)
        line_id = body.get("line_id")
        if not isinstance(line_id, str) or not line_id.startswith("mem:"):
            raise ValueError("请选择要忘掉的那条记忆。")
        result = await memory.forget_line(patient, line_id)
    except ValueError as exc:
        return error_response(request, "invalid_argument", str(exc))
    except ledger.RuleError as exc:
        return memory_error(request, exc)
    return data_response(request, {"ok": True, "action": "forget", "result": result})


async def memory_restore(request):
    patient, error = patient_or_error(request)
    if error:
        return error
    try:
        body = await body_json(request)
        line_id = body.get("line_id")
        if not isinstance(line_id, str) or not line_id.startswith("mem:"):
            raise ValueError("请选择要恢复的那条记忆。")
        result = await memory.restore_line(patient, line_id)
    except ValueError as exc:
        return error_response(request, "invalid_argument", str(exc))
    except ledger.RuleError as exc:
        return memory_error(request, exc)
    return data_response(request, {"ok": True, "action": "restore", "result": result})


def memory_fields(body):
    text = body.get("text")
    if not isinstance(text, str) or not text.strip() or len(text.strip()) > 200:
        raise ValueError("记忆内容要填写 1 到 200 个字。")
    category = body.get("category")
    if category is not None and (not isinstance(category, str) or category not in CATEGORIES):
        raise ValueError("这条放不了，重新打开看看。")
    source_text = body.get("source_text")
    if source_text is not None and (not isinstance(source_text, str) or len(source_text) > 200):
        raise ValueError("原话最多 200 个字。")
    line_id = body.get("line_id")
    if not isinstance(line_id, str) or not line_id.startswith("mem:"):
        raise ValueError("请选择要改的那条。")
    return line_id, text.strip(), category, source_text


async def memory_use(request):
    patient, error = patient_or_error(request)
    if error:
        return error
    try:
        value = (await body_json(request)).get("enabled")
        if not isinstance(value, bool):
            raise ValueError("再点一次试试。")
    except ValueError as exc:
        return error_response(request, "invalid_argument", str(exc))
    memory_items.set_enabled(patient, value)
    return data_response(request, {"ok": True, "enabled": value})


async def memory_edit(request):
    patient, error = patient_or_error(request)
    if error:
        return error
    try:
        line_id, text, category, source_text = memory_fields(await body_json(request))
        result = await memory.edit_line(patient, line_id, text, category, source_text)
    except ValueError as exc:
        return error_response(request, "invalid_argument", str(exc))
    except ledger.RuleError as exc:
        return memory_error(request, exc)
    return data_response(request, {"ok": True, "action": "edit", "result": result})


async def foryou_data(request):
    patient, error = patient_or_error(request)
    if error:
        return error
    if trial_id := request.query_params.get("trial_id"):
        result = trials.trials_view(patient)
        trial = next((item for item in result["trials"] if item["trial_id"].casefold() == trial_id.casefold()), None)
        if trial is None:
            return error_response(request, "not_found", "这项试验找不到了。", 404)
        return data_response(request, {"ok": True, "patient": patient, "trial": trial, "notice": result["notice"]})
    problems = {}
    news_empty, news_timed_out = None, False
    try:
        news, news_empty, news_timed_out = await frontier.personal_news(patient)
    except Exception:
        log.exception("patient frontier news unavailable")
        news, problems["news"] = [], unavailable("新进展暂时打不开。")
    try:
        # The same condition filter as the chat's trial_prescreen: no recorded condition, no trial list.
        conditions = trials_catalogue.patient_conditions(patient)
        trial_result = {"trials": []} if news_empty or not conditions else trials.trials_view(patient, conditions=conditions)
        # Fit to the patient is the per-patient screening's verdict (fit_status), not a keyword match on the title.
        trial_items = [item for item in trial_result["trials"] if recruiting_now(item.get("recruiting"))
                       and item["fit_status"] in {"possible", "unknown"}]
        seen_titles = set()
        trial_items = [item for item in trial_items if not (
            (key := frontier.title_key(item["title"])) in seen_titles or seen_titles.add(key))]
        notice = trial_result.get("notice") or "能不能参加，最后由研究医生定"
    except Exception:
        log.exception("patient trials unavailable")
        trial_items, notice = [], "能不能参加，最后由研究医生定"
        problems["trials"] = unavailable("试验暂时打不开。")
    show_all = request.query_params.get("all")
    return data_response(request, {"ok": not problems, "patient": patient,
                                   "news": news if show_all == "news" else news[:3],
                                   "trials": trial_items if show_all == "trials" else trial_items[:3],
                                   "news_more": max(0, len(news) - 3), "trials_more": max(0, len(trial_items) - 3),
                                   "notice": notice, "news_empty": news_empty, "news_timed_out": news_timed_out,
                                   "errors": problems})


async def foryou_feedback(request):
    patient, error = patient_or_error(request)
    if error:
        return error
    try:
        body = await body_json(request)
        item_id = body.get("item_id")
        if not isinstance(item_id, str) or not item_id.startswith("fr:"):
            raise ValueError("请选择一条新进展。")
        result = frontier.record_feedback(patient, "not_this_kind", item_id)
        if result["topic"] is None:
            return error_response(request, "not_found", "这条找不到了。", 404)
    except ValueError as exc:
        return error_response(request, "invalid_argument", str(exc))
    except KeyError:
        return error_response(request, "not_found", "这条找不到了。", 404)
    except Exception:
        log.exception("patient frontier feedback unavailable")
        return error_response(request, "unavailable", "没设上，等会儿再点一次。", 503, True)
    return data_response(request, {"ok": True, "action": "not_this_kind", "result": result,
                                   "message": "好，这类以后少给你看。"})


def routes():
    from . import memory_map

    return [
        *memory_map.routes(),
        Mount("/static/m", app=PatientAssets(directory=ASSETS)),
        Route("/m/trajectory", page("trajectory"), name="patient_trajectory"),
        Route("/m/memory", page("memory"), name="patient_memory"),
        Route("/m/foryou", page("foryou"), name="patient_foryou"),
        Route("/m/api/trajectory", trajectory_data, name="patient_trajectory_data"),
        Route("/m/api/trajectory/peers", trajectory_peers, name="patient_trajectory_peers"),
        Route("/m/api/course-map", course_map_data, name="patient_course_map"),
        Route("/m/api/course-map/act", course_map_act, methods=["POST"], name="patient_course_map_act"),
        Route("/m/api/forecast", forecast_data, name="patient_forecast_data"),
        Route("/m/api/ledger", ledger_data, name="patient_ledger_data"),
        Route("/m/api/memory", memory_data, name="patient_memory_data"),
        Route("/m/api/memory/use", memory_use, methods=["POST"], name="patient_memory_use"),
        Route("/m/api/memory/edit", memory_edit, methods=["POST"], name="patient_memory_edit"),
        Route("/m/api/memory/forget", memory_forget, methods=["POST"], name="patient_memory_forget"),
        Route("/m/api/memory/restore", memory_restore, methods=["POST"], name="patient_memory_restore"),
        Route("/m/api/foryou", foryou_data, name="patient_foryou_data"),
        Route("/m/api/foryou/feedback", foryou_feedback, methods=["POST"], name="patient_foryou_feedback"),
    ]

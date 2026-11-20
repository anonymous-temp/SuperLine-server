"""Authenticated patient pages and their small in-process data API."""
from __future__ import annotations

import json
import logging

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .. import auth, clock, ledger, points, wm
from ..appapi.auth import PRIVATE
from ..config import ROOT
from ..integrations import frontier
from ..tools import memory, trials

log = logging.getLogger("superline.pages")
ASSETS = ROOT / "web" / "m"
# Keep the version in the page links and ES module imports in sync.
ASSET_VERSION = "4"
CATEGORIES = {"about", "habit", "doing"}
SERVICE_LABELS = {"inject": "打针", "clinic": "复诊", "lab": "抽血"}


def times(now=None):
    now = now or clock.real.now()
    return {"server_time": clock.real.iso(now), "today": now.date().isoformat()}


def patient_or_error(request, *, page=False):
    patient = auth.page_patient(request)
    if patient:
        return patient, None
    error = {"code": "unauthorized", "message": "链接已失效，请从 Super-Line 重新打开。", "retry": False}
    if page:
        return None, HTMLResponse(
            "<!doctype html><html lang='zh-CN'><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>链接已失效</title><body style='font:20px/1.7 sans-serif;padding:32px'>链接已失效，请从 Super-Line 重新打开。</body></html>",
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
    return finish(request, JSONResponse({**data, **times()}, status_code=status_code, headers=PRIVATE))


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
            versioned = Request(scope).query_params.get("v") == ASSET_VERSION
            response.headers["Cache-Control"] = ("public, max-age=31536000, immutable" if versioned
                                                 else "public, max-age=0, must-revalidate")
        return response


def unavailable(message="现在取不到，请稍后再试。"):
    return {"code": "unavailable", "message": message, "retry": True}


async def trajectory_data(request):
    patient, error = patient_or_error(request)
    if error:
        return error
    problems = {}
    now = clock.real.now()
    try:
        history = ledger.patient_facts(patient, point="x_pads", now=now)
        history.sort(key=lambda row: (row["observed_at"], row["id"]))
    except Exception:
        log.exception("patient trajectory facts unavailable")
        history, problems["history"] = [], unavailable("现在取不到历史垫片记录。")
    try:
        timeline = ledger.timeline(patient, as_of=now.isoformat())
        tasks = task_list(timeline)
    except Exception:
        log.exception("patient trajectory tasks unavailable")
        tasks, problems["tasks"] = [], unavailable("现在取不到要办的事项。")
    data = {"patient": patient, "history": history, "tasks": tasks, "errors": problems}
    if request.query_params.get("include_peers") != "0":
        data["peers"] = await peer_comparison(patient, problems)
    return data_response(request, {**data, "ok": not problems})


async def peer_comparison(patient, problems):
    try:
        peers = await run_in_threadpool(wm.peers, {"patient": patient}, now=clock.real.now())
        position = peers.get("position") or {}
        percentile = position.get("percentile")
        text = ("估计：和情况相近的人比，您每天的垫片数低于约 "
                f"{percentile:g}% 的同伴。") if isinstance(percentile, (int, float)) else "现在取不到您在同伴里的位置。"
        return {**peers, "estimate": True, "text": text}
    except Exception:
        log.exception("patient peers unavailable")
        problems["peers"] = unavailable("现在取不到同伴比较。")
        return None


async def trajectory_peers(request):
    patient, error = patient_or_error(request)
    if error:
        return error
    problems = {}
    peers = await peer_comparison(patient, problems)
    return data_response(request, {"ok": not problems, "patient": patient, "peers": peers, "errors": problems})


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
                "date": data.get("date"), "time": data.get("time"), "detail": data.get("dept") or "临江医院",
                "done": status in {"completed", "done", "finished"}, "status": status,
            })
        elif item.get("kind") == "fact":
            when = (data.get("observed_at") or item.get("at") or "")[:10]
            if data.get("source_kind") == "scale" and when not in seen_scales:
                seen_scales.add(when)
                tasks.append({"id": f"scale:{when}", "kind": "scale", "label": "问卷", "date": when,
                              "time": None, "detail": "已完成", "done": True, "status": "done"})
            elif data.get("point") == "x_injection":
                tasks.append({"id": f"injection:{data.get('id')}", "kind": "inject", "label": "打针", "date": when,
                              "time": None, "detail": "已完成", "done": True, "status": "done"})
            elif data.get("source_kind") in ledger.SOURCE_LABELS:
                unit = points.ALL[data["point"]].unit if data["point"] in points.ALL else ""
                detail = f"{data['name']} {data['value']} {unit} · {data['source_label']}"
                tasks.append({"id": f"lab:{data.get('id')}", "kind": "lab", "label": "化验记录", "date": when,
                              "time": None, "detail": detail, "done": True, "status": "done"})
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
        return data_response(request, {"ok": False, "patient": patient, "facts": [], "error": unavailable("现在取不到账本记录。")})
    return data_response(request, {"ok": True, "patient": patient, "facts": rows})


def forecast_arguments(request, patient):
    try:
        weeks = int(request.query_params.get("weeks", 16))
        n = int(request.query_params.get("n", 1000))
    except ValueError:
        raise ValueError("推演参数必须是整数。") from None
    if not 4 <= weeks <= 52 or not 1 <= n <= 2000:
        raise ValueError("推演周数或路径数量超出范围。")
    scenario_name = request.query_params.get("scenario", "current")
    if scenario_name not in {"current", "training"}:
        raise ValueError("找不到这种推演方式。")
    scenario = {"pfmt_sets_per_day": 3} if scenario_name == "training" else None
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
                payload = {**line, **stamp}
                yield json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"
        except Exception:
            log.exception("patient forecast unavailable")
            yield json.dumps({"type": "end", "error": unavailable("现在取不到恢复推演。"), **times()},
                             ensure_ascii=False, separators=(",", ":")) + "\n"

    return finish(request, StreamingResponse(lines(), media_type="application/x-ndjson", headers=PRIVATE))


async def memory_data(request):
    patient, error = patient_or_error(request)
    if error:
        return error
    data = await memory.patient_snapshot(patient, poll=request.query_params.get("poll"))
    return data_response(request, {"ok": True, "patient": patient, **data})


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
    message = "现在取不到记忆服务，请稍后再试。" if status == 503 else exc.message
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


def memory_fields(body, *, editing=False):
    text = body.get("text")
    if not isinstance(text, str) or not text.strip() or len(text.strip()) > 200:
        raise ValueError("记忆内容要填写 1 到 200 个字。")
    category = body.get("category") or "about"
    if not isinstance(category, str) or category not in CATEGORIES:
        raise ValueError("请选择记忆分组。")
    source_text = body.get("source_text") or text.strip()
    if not isinstance(source_text, str) or len(source_text) > 200:
        raise ValueError("来源原话最多 200 个字。")
    line_id = body.get("line_id")
    if editing and (not isinstance(line_id, str) or not line_id.startswith("mem:")):
        raise ValueError("请选择要修改的那条记忆。")
    return line_id, text.strip(), category, source_text


async def memory_remember(request):
    patient, error = patient_or_error(request)
    if error:
        return error
    try:
        _, text, category, source_text = memory_fields(await body_json(request))
        result = await memory.remember_line(patient, text, category, source_text)
    except ValueError as exc:
        return error_response(request, "invalid_argument", str(exc))
    except ledger.RuleError as exc:
        return memory_error(request, exc)
    return data_response(request, {"ok": True, "action": "remember", "result": result})


async def memory_edit(request):
    patient, error = patient_or_error(request)
    if error:
        return error
    try:
        line_id, text, category, source_text = memory_fields(await body_json(request), editing=True)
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
    problems = {}
    try:
        news = frontier.foryou_view(patient)
    except Exception:
        log.exception("patient frontier news unavailable")
        news, problems["news"] = [], unavailable("现在取不到前沿进展。")
    try:
        trial_result = trials.trials_view(patient)
        trial_items = trial_result["trials"]
        notice = trial_result.get("notice") or "最终能否参加由研究医生判断"
    except Exception:
        log.exception("patient trials unavailable")
        trial_items, notice = [], "最终能否参加由研究医生判断"
        problems["trials"] = unavailable("现在取不到可能适合的试验。")
    return data_response(request, {"ok": not problems, "patient": patient, "news": news, "trials": trial_items,
                                   "disclaimer": frontier.DISCLAIMER, "notice": notice, "errors": problems})


async def foryou_feedback(request):
    patient, error = patient_or_error(request)
    if error:
        return error
    try:
        body = await body_json(request)
        item_id = body.get("item_id")
        if not isinstance(item_id, str) or not item_id.startswith("fr:"):
            raise ValueError("请选择一条前沿进展。")
        result = frontier.record_feedback(patient, "not_this_kind", item_id)
        if result["topic"] is None:
            return error_response(request, "not_found", "没有找到这条推送的主题。", 404)
    except ValueError as exc:
        return error_response(request, "invalid_argument", str(exc))
    except KeyError:
        return error_response(request, "not_found", "没有找到这条推送。", 404)
    except Exception:
        log.exception("patient frontier feedback unavailable")
        return error_response(request, "unavailable", "现在取不到推送设置，请稍后再试。", 503, True)
    return data_response(request, {"ok": True, "action": "not_this_kind", "result": result,
                                   "message": "记下了，以后少推这类。"})


def routes():
    return [
        Mount("/static/m", app=PatientAssets(directory=ASSETS)),
        Route("/m/trajectory", page("trajectory"), name="patient_trajectory"),
        Route("/m/memory", page("memory"), name="patient_memory"),
        Route("/m/foryou", page("foryou"), name="patient_foryou"),
        Route("/m/api/trajectory", trajectory_data, name="patient_trajectory_data"),
        Route("/m/api/trajectory/peers", trajectory_peers, name="patient_trajectory_peers"),
        Route("/m/api/forecast", forecast_data, name="patient_forecast_data"),
        Route("/m/api/ledger", ledger_data, name="patient_ledger_data"),
        Route("/m/api/memory", memory_data, name="patient_memory_data"),
        Route("/m/api/memory/remember", memory_remember, methods=["POST"], name="patient_memory_remember"),
        Route("/m/api/memory/edit", memory_edit, methods=["POST"], name="patient_memory_edit"),
        Route("/m/api/memory/forget", memory_forget, methods=["POST"], name="patient_memory_forget"),
        Route("/m/api/memory/restore", memory_restore, methods=["POST"], name="patient_memory_restore"),
        Route("/m/api/foryou", foryou_data, name="patient_foryou_data"),
        Route("/m/api/foryou/feedback", foryou_feedback, methods=["POST"], name="patient_foryou_feedback"),
    ]

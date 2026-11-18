"""Loopback-only development app. Run with python -m web.line.dev.mock_server."""
import asyncio
import json
import math
import struct
from collections import Counter, deque
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median, stdev

from starlette.applications import Starlette
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

WEB = Path(__file__).resolve().parents[1]
ROOT = WEB.parents[1]
FIXTURES = ROOT / "contracts" / "fixtures"
EVENTS = json.loads((FIXTURES / "event.json").read_text())
MODEL = json.loads((FIXTURES / "predict.json").read_text())[0]
POINTS = ("point_629", "point_630", "point_638", "point_643", "point_646", "point_716")
MODES = {
    "level": ("干爽", "基本干爽", "轻度漏尿", "中度漏尿", "重度漏尿", "未评估"),
    "stage": ("I 期", "II 期", "III 期", "IV 期", "未分期"),
    "since_surgery": ("0–3 个月", "3–6 个月", "6–12 个月", "12 个月以上", "无手术日期"),
    "regimen": ("无用药", "雄激素剥夺治疗", "二代雄激素受体抑制剂", "其他", "用药情况未知"),
}
DEPARTMENTS = ("泌尿外科", "肿瘤内科", "放疗科", "内分泌科", "全科", "康复科", "检验科", "影像科")
TRIAL = {"trial_id": "SLT-0007", "title": "术后康复随访研究", "pos": [36, 41, 0]}


def patient_id(number):
    return f"P{number:06d}"


def packet(stars):
    return struct.pack("<4I", 0x534C5354, 1, len(stars), 20) + b"".join(
        struct.pack("<3fIBBH", *star) for star in stars
    )


def deltas(before, after):
    return {key: value - before.get(key, 0) for key, value in after.items() if value != before.get(key, 0)}


def sse(kind, data):
    cursor = f"id: {data['seq']}\n" if kind == "batch" else ""
    return f"event: {kind}\n{cursor}data: {json.dumps(data, ensure_ascii=False)}\n\n"


class MockState:
    def __init__(self, page_size):
        self.page_size = page_size
        self.now = datetime.fromisoformat("2026-11-20T09:14:04+08:00")
        self.rate = 1
        self.seq = 4410
        self.batches = deque(maxlen=6)
        self.events = []
        self.beacons = {
            (43, "missed_checkins"): self.today,
            (12, "glucose_high"): self.today,
            (33, "overdue_visit"): self.today,
        }
        fields = json.loads((ROOT / "data/seed/portrait.sample.json").read_text())["distributions"]
        self.fields = {field["field"]: field for field in fields if field["field"] in POINTS}
        self.options = {key: [item["value"] for item in field["items"]] for key, field in self.fields.items()}
        self.people = {}
        for number in range(1, 97):
            values = {point: options[number % len(options)] for point, options in self.options.items() if number % 7}
            self.people[number] = {
                "level": number % 6, "stage": number % 5, "regimen": number % 5, "since_surgery": number % 5,
                "points": values, "ever": {key: {value} for key, value in values.items()},
                "pads": number % 4 + 1 if number % 7 else None,
            }
        self.people[43]["level"] = 3
        self.people[43]["pads"] = 4
        self.people[44]["points"].pop("point_629", None)
        self.people[44]["ever"].pop("point_629", None)
        self.doctors = 40

    @property
    def today(self):
        return self.now.date().isoformat()

    def metadata(self):
        return {"server_time": self.now.isoformat(), "today": self.today}

    def attention(self):
        return [{"patient": patient_id(n), "kind": kind, "since": since}
                for (n, kind), since in sorted(self.beacons.items(), key=lambda item: (item[1], item[0]), reverse=True)]

    def portrait(self):
        counts = {p: dict.fromkeys(options, 0) for p, options in self.options.items()}
        current = deepcopy(counts)
        coverage = Counter(dict.fromkeys(self.fields, 0))
        pads = []
        for person in self.people.values():
            for point, value in person["points"].items():
                current[point][value] += 1
            for point, seen in person["ever"].items():
                coverage[point] += 1
                for value in seen:
                    counts[point][value] += 1
            if person["pads"] is not None:
                pads.append(person["pads"])
        counts["point_639"] = {"sum": sum(pads), "sumsq": sum(value ** 2 for value in pads), "n": len(pads)}
        distributions = [
            {**self.fields[point], "fieldCount": coverage[point],
             "items": [{"value": value, "count": count} for value, count in counts[point].items()]}
            for point in self.fields
        ]
        return {
            "updatedAt": self.now.strftime("%Y-%m-%d %H:%M:%S"), "totalPatients": len(self.people),
            "distributions": distributions,
            "numericStats": [{"field": "point_639", "name": "每天尿垫", "fieldCount": len(pads), "unit": "片",
                              "mean": sum(pads) / len(pads), "sd": stdev(pads), "median": median(pads)}],
            "counts": counts, "current": current, "field_counts": dict(coverage), **self.metadata(),
        }

    def snapshot(self):
        portrait = self.portrait()
        today = [event for event in self.events if event["sim_time"][:10] == self.today]
        kinds = Counter(event["kind"] for event in today)
        levels = Counter(person["level"] for person in self.people.values())
        return {
            "seq": self.seq, "sim_time": self.now.isoformat(), "rate": self.rate, **self.metadata(),
            "portrait": {key: portrait[key] for key in ("updatedAt", "totalPatients", "distributions", "numericStats")},
            **{key: portrait[key] for key in ("counts", "field_counts", "current")},
            "levels": [levels[i] for i in range(6)],
            "totals": {"patients": len(self.people), "doctors": self.doctors, "events_today": len(today),
                       "memory_added_today": kinds["xiaoyin.memory_add"],
                       "memory_forgotten_today": kinds["xiaoyin.memory_forget"]},
            "beacons": self.attention(), "recent_events": self.events[-100:][::-1],
        }

    def advance(self, days=0, rate=None, *, adjust=False):
        before = self.snapshot()
        self.now += timedelta(days=days, seconds=2 if not adjust else 0)
        if rate is not None:
            self.rate = rate
        selected = []
        flows = []
        if adjust:
            selected.append({"kind": "system.clock", "source": "system", "actor": {"type": "system", "id": "clock"},
                             "text": "服务端时钟已调整", "data": {"from": before["sim_time"], "to": self.now.isoformat(), "rate": self.rate}})
        elif not any(event["kind"] == "frontier.publish" for event in self.events):
            person = self.people[43]
            old = person["level"]
            person.update(level=2, pads=2)
            self.beacons.pop((43, "missed_checkins"))
            checkin, scale, memory = deepcopy(EVENTS)
            checkin["level"] = {"from": old, "to": 2}
            checkin["beacon"] = {"kind": "missed_checkins", "on": False}
            flows.append([old, 2, 1])
            value = scale["data"]["points"]["point_629"]
            self.people[44]["points"]["point_629"] = value
            self.people[44]["ever"]["point_629"] = {value}
            scale.update(actor={"type": "patient", "id": patient_id(44)}, text="P000044 完成尿失禁问卷")
            selected.extend((checkin, scale, memory))
            selected.extend((
                {"kind": "frontier.publish", "actor": {"type": "frontier", "id": "fr:local"},
                 "text": "术后盆底肌训练随访新进展",
                 "data": {"item_id": "fr:local", "title": "术后盆底肌训练随访新进展", "relevant": 52, "pushed": 1}},
                {"kind": "trial.prescreen", "actor": {"type": "trial", "id": TRIAL["trial_id"]},
                 "text": "术后康复随访研究已完成初筛",
                 "data": {"trial_id": TRIAL["trial_id"], "title": TRIAL["title"], "eligible": 18}},
            ))
        else:
            old = self.people[43]["level"]
            new = 1 if old == 2 else 2
            self.people[43].update(level=new, pads=new)
            checkin = deepcopy(EVENTS[0])
            checkin.update(level={"from": old, "to": new}, data={"point": "x_pads", "value": new},
                           text=f"P000043 打卡：今天用了 {new} 片垫")
            flows.append([old, new, 1])
            selected.append(checkin)
            if not any(event["kind"] == "xiaoyin.memory_forget" for event in self.events):
                selected.append({**deepcopy(EVENTS[-1]), "kind": "xiaoyin.memory_forget",
                                 "text": "小茵撤回了一条记忆", "data": {"line_id": "mem:7f3a"}})
        for event in selected:
            event.update(id=918273 + len(self.events), sim_time=self.now.isoformat(),
                         wall_ms=int(self.now.timestamp() * 1000))
            event.setdefault("source", "system")
            self.events.append(event)
        self.seq += 1
        after = self.snapshot()
        changed = {}
        for name in ("counts", "current"):
            changed[name] = {point: delta for point, values in after[name].items()
                             if (delta := deltas(before[name][point], values))}
        batch = {
            **{key: after[key] for key in ("seq", "sim_time", "server_time", "today", "rate", "levels", "totals")},
            **changed, "field_counts": deltas(before["field_counts"], after["field_counts"]),
            "events": selected, "dropped": 0, "flows": flows,
        }
        self.batches.append(batch)
        return batch

    def layout(self, mode):
        def cluster(index, label, count, doctor=False):
            return {"key": index, "label": label, "count": count, "colour_index": index, "radius": 9,
                    "centre": [-78 + index * (22 if doctor else 33), (66 if doctor else -8) + (index % 2) * 19, 0]}

        counts = Counter(person[mode] for person in self.people.values())
        return {
            "mode": mode, "clusters": [cluster(i, label, counts[i]) for i, label in enumerate(MODES[mode])],
            "doctor_clusters": [cluster(i, label, self.doctors // len(DEPARTMENTS), True) for i, label in enumerate(DEPARTMENTS)],
            "trial_stars": [TRIAL], "frontier_band": {"centre": [0, -52, 0], "radius": 86, "width": 10}, "beams": [],
            **self.metadata(),
        }

    def stars(self, mode, group=None):
        doctor = mode == "doctors"
        layout = self.layout("level" if doctor else mode)
        clusters = layout["doctor_clusters" if doctor else "clusters"]
        members = ((n, (n - 1) % len(DEPARTMENTS)) for n in range(1, self.doctors + 1)) if doctor else (
            (n, person[mode]) for n, person in self.people.items()
        )
        active = {n for n, _ in self.beacons}
        stars = []
        for number, key in members:
            if group is not None and group != key:
                continue
            x, y, z = clusters[key]["centre"]
            radius, angle = 1 + number % 7, number * 2.399963
            stars.append((x + math.cos(angle) * radius, y + math.sin(angle) * radius, z, number, key, 1,
                          int(not doctor and number in active)))
        return stars

    def person(self, number):
        person = self.people[number]
        patient = patient_id(number)
        pads = person["pads"]
        return {
            "patient": patient, **({"alias": "周叔"} if number == 43 else {}),
            "state": {"level": person["level"] if person["level"] < 5 else None, "surgery_at": "2026-08-28",
                      "points": {**person["points"], "x_pads": pads}},
            "latest_facts": [{"point": "x_pads", "name": "每天尿垫", "value": pads, "unit": "片",
                              "observed_at": self.today}] if pads is not None else [],
            "doctor": {"id": "D000003", "dept": DEPARTMENTS[0], "title": "主治医师"},
            "regimen": {"group": MODES["regimen"][person["regimen"]], "drugs": []},
            "beacons": [item for item in self.attention() if item["patient"] == patient],
            "memory": {"groups": {"habit": [{"text": EVENTS[-1]["data"]["text_preview"], "created_at": self.today}]}}
            if number == 43 and any(e["kind"] == "xiaoyin.memory_add" for e in self.events)
            and not any(e["kind"] == "xiaoyin.memory_forget" for e in self.events) else [],
            "pushes": [{"title": "术后盆底肌训练随访新进展"}] if number == 43 and any(e["kind"] == "frontier.publish" for e in self.events) else [],
            "trials": {"counts": {"eligible": 0, "uncertain": 1, "ineligible": 0},
                       "matches": [{**TRIAL, "verdict": "uncertain"}]} if number == 43 else [],
            **self.metadata(),
        }


def new_forecast(payload, state):
    patient = payload["patient"]
    number = int(patient[1:])
    weeks, n = payload.get("weeks", 16), payload.get("n", 1000)
    pads = state.people[number]["pads"]
    card = state.person(number)
    surgery = datetime.fromisoformat(card["state"]["surgery_at"]).date()
    start = {"week": (state.now.date() - surgery).days // 7, "level": card["state"]["level"], "pads": pads}
    paths = [[None if pads is None else round(pads * math.exp(-week * (.08 + (path % 29) / 250)), 1)
              for week in range(weeks + 1)] for path in range(n)]
    quantiles = {f"p{q}": [sorted(column)[min(n - 1, n * q // 100)] if pads is not None else None for column in zip(*paths)]
                 for q in (10, 25, 50, 75, 90)}
    quantiles["weeks"] = list(range(start["week"], start["week"] + weeks + 1))
    reached = [next((week for week, value in enumerate(path[1:], 1) if value is not None and value <= 1), weeks + 1)
               for path in paths]
    probabilities = [sum(value <= week for value in reached) / n if pads is not None else None
                     for week in range(weeks + 1)]

    def goal_week(fraction):
        return next((week for week, chance in enumerate(probabilities) if chance is not None and chance >= fraction), None)

    return paths, {
        "meta": {"patient": patient, "weeks": weeks, "n": n, "scenario": payload.get("scenario"), "start": start},
        "summary": {"quantiles": quantiles, "goal": {"definition": MODEL["goal"]["definition"], "p_by_week": probabilities,
                    "weeks_to_goal": {"median": goal_week(.5), "p25": goal_week(.25), "p75": goal_week(.75),
                                      "never_within_horizon": 1 - probabilities[-1] if pads is not None else None}}},
    }


def create_app(*, live=False, operator_token=None, page_size=150_000):
    state = MockState(page_size)

    def web_page(request):
        token = request.query_params.get("k")
        if operator_token and token == operator_token:
            query = dict(request.query_params)
            query.pop("k", None)
            response = RedirectResponse(str(request.url.replace_query_params(**query)), status_code=303)
            response.set_cookie("sl_op", token, httponly=True, samesite="strict")
            return response
        if operator_token and request.cookies.get("sl_op") != operator_token:
            return Response("需要运维访问权限", status_code=401)
        return FileResponse(WEB / "index.html")

    def operator(handler):
        async def route(request):
            offered = request.query_params.get("k")
            if operator_token and offered != operator_token and request.cookies.get("sl_op") != operator_token:
                return JSONResponse({"error": "需要运维访问权限"}, status_code=401)
            response = await handler(request)
            if operator_token and offered == operator_token:
                response.set_cookie("sl_op", offered, httponly=True, samesite="strict")
            return response
        return route

    @operator
    async def data(request):
        key = request.url.path.rsplit("/", 1)[-1]
        if key == "snapshot":
            return JSONResponse(state.snapshot())
        if key == "portrait":
            return JSONResponse(state.portrait())
        return JSONResponse({"beacons": state.attention()[:200], **state.metadata()})

    @operator
    async def stream(request):
        raw = request.headers.get("last-event-id", request.query_params.get("after", str(state.seq)))
        try:
            cursor = int(raw)
        except ValueError:
            cursor = -1

        async def frames():
            nonlocal cursor
            while True:
                oldest = state.batches[0]["seq"] if state.batches else state.seq + 1
                if not oldest - 1 <= cursor <= state.seq:
                    yield sse("reset", {"seq": state.seq, **state.metadata()})
                    return
                for batch in list(state.batches):
                    if batch["seq"] > cursor:
                        yield sse("batch", batch)
                        cursor = batch["seq"]
                if not live:
                    return
                await asyncio.sleep(1.2)
                if cursor == state.seq:
                    state.advance()
        return StreamingResponse(frames(), media_type="text/event-stream")

    @operator
    async def layout(request):
        mode = request.query_params.get("mode", "level")
        return JSONResponse(state.layout(mode)) if mode in MODES else Response(status_code=400)

    @operator
    async def binary(request):
        mode = "doctors" if "/doctors/" in request.url.path else request.query_params.get("mode", "level")
        if mode not in MODES and mode != "doctors":
            return Response(status_code=400)
        try:
            group = int(request.query_params["group"]) if request.url.path.endswith("cluster.bin") else None
            offset = int(request.query_params.get("offset", 0))
            if offset < 0 or (group is not None and not 0 <= group < len(MODES[mode])):
                raise ValueError
        except (KeyError, ValueError):
            return Response(status_code=400)
        stars = state.stars(mode, group)
        headers = {"X-Server-Time": state.now.isoformat(), "X-Today": state.today}
        if group is not None:
            end = offset + state.page_size
            headers["X-Total-Count"] = str(len(stars))
            if end < len(stars):
                headers["X-Next-Offset"] = str(end)
            stars = stars[offset:end]
        return Response(packet(stars), media_type="application/octet-stream", headers=headers)

    @operator
    async def person(request):
        identifier = request.path_params["id"]
        if not identifier.startswith("P") or not identifier[1:].isdigit() or int(identifier[1:]) not in state.people:
            return Response(status_code=404)
        card = state.person(int(identifier[1:]))
        if request.url.path.endswith("/orbit"):
            card = {key: card[key] for key in ("patient", "memory", "trials", "server_time", "today")}
            card.update(doctors=[], drugs=[], bookings=[], peers=[])
        return JSONResponse(card)

    @operator
    async def clock(request):
        body = await request.json()
        if body.get("rate", 1) not in (1, 30, 300) or body.get("advance_days", 0) not in (0, 1, 2, 7):
            return Response(status_code=400)
        state.advance(body.get("advance_days", 0), body.get("rate"), adjust=True)
        return JSONResponse({"sim_time": state.now.isoformat(), "rate": state.rate, **state.metadata()})

    @operator
    async def predict(request):
        body = await request.json()
        try:
            if type(body.get("weeks", 16)) is not int or not 4 <= body.get("weeks", 16) <= 52:
                raise ValueError
            if type(body.get("n", 1000)) is not int or not 1 <= body.get("n", 1000) <= 2000:
                raise ValueError
            paths, result = new_forecast(body, state)
        except (TypeError, ValueError, KeyError):
            return JSONResponse({"error": "推演请求无效"}, status_code=400)
        if not body.get("stream"):
            return JSONResponse({**result["meta"], **result["summary"], "model": MODEL["model"], **state.metadata()})

        async def records():
            def line(kind, **data):
                return json.dumps({"type": kind, "model": MODEL["model"], **state.metadata(), **data}, ensure_ascii=False) + "\n"

            yield line("meta", **result["meta"])
            start = 0
            while start < len(paths):
                if live:
                    await asyncio.sleep(.25)
                batch = paths[start:start + (40 if start == 0 else 200)]
                yield line("paths", **{"from": start, "paths": batch})
                start += len(batch)
            yield line("summary", **result["summary"])
            yield line("end")
        return StreamingResponse(records(), media_type="application/x-ndjson")

    app = Starlette(routes=[
        Route("/line/", web_page), Route("/api/v1/snapshot", data), Route("/api/v1/portrait", data),
        Route("/api/v1/attention", data), Route("/api/v1/stream", stream), Route("/api/v1/layout", layout),
        Route("/api/v1/stars/overview.bin", binary), Route("/api/v1/stars/cluster.bin", binary),
        Route("/api/v1/doctors/overview.bin", binary), Route("/api/v1/patients/{id}", person),
        Route("/api/v1/patients/{id}/orbit", person), Route("/api/v1/clock", clock, methods=["POST"]),
        Route("/wm/v1/predict", predict, methods=["POST"]), Mount("/static/line", StaticFiles(directory=WEB)),
    ])
    app.state.mock_state = state
    return app


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(create_app(live=True), host="127.0.0.1", port=8761)

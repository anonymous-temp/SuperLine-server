"""Slim service, slim demo build.

One stdlib process that is three things at once:
  * an MCP tool server (Streamable HTTP, JSON responses) for the phone agent,
  * the demo hospital website the agent operates in its browser,
  * the back office and the patient's "my trajectory" page.

    python3 slim.py <cohort.json> <point-dictionary.json> <token-file> <port> <bind> [<bind> ...]

The state model and the forecast are stand-ins for the world model: deterministic code with fixed seeds,
fed by the ledger. Everything the pages show is computed from the ledger; nothing is typed in.
"""
import datetime as dt
import hashlib
import html
import json
import math
import os
import random
import statistics
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
COHORT, DICT, TOKEN = json.load(open(sys.argv[1], encoding="utf-8")), json.load(open(sys.argv[2], encoding="utf-8")), open(sys.argv[3]).read().strip()
PORT, BINDS = int(sys.argv[4]), sys.argv[5:]
BASE = os.environ.get("SLIM_BASE", "http://172.17.0.1:%d" % PORT)  # the address the phone reaches us at

ME, ALIAS, FULL_NAME, CARD = "P043", "周叔", "周建国", "8843 0217"
SURGERY, DRUG_START = dt.date(2026, 8, 23), dt.date(2026, 8, 27)
LOCK = threading.RLock()
S = {"now": dt.date.fromisoformat(os.environ.get("SLIM_TODAY", "2026-11-17")), "version": 1, "events": [], "tools": [], "drafts": [], "bookings": [], "reports": [],
     "plan": None, "seq": 0, "prev_forecast": None, "forecast_ts": 0, "scenario_sets": 3, "memory": []}

NAMES = {p["field"]: p["name"] for p in DICT["points"]}
POINT = {p["field"]: p for p in DICT["points"]}
NAMES.update({"x_pads": "当天用垫片数", "x_nocturia": "夜间起夜次数", "x_pfmt_sets": "当天盆底肌训练组数", "x_tpsa": "总PSA（ng/mL）",
              "x_testosterone": "睾酮（nmol/L）", "x_age": "年龄", "x_booking": "预约", "x_injection": "注射记录", "x_note": "备注"})
FACTS = [dict(f) for p in COHORT["patients"] for f in p["facts"]]
SURG = {p["id"]: p["timeline"].get("surgery") for p in COHORT["patients"]}


def D(s):
    return dt.date.fromisoformat(s)


def seed_checkins():
    """Daily check-ins between the last scale (2026-10-18) and yesterday. Invented, and consistent with the scale:
    about two pads a day, training on two days a week, one set."""
    pads = [3, 3, 2, 3, 3, 2, 3, 2, 3, 2, 2, 3, 2, 3, 2, 2, 3, 2, 2, 2, 3, 2, 2, 3, 2, 2, 2, 3, 2, 2, 2, 2, 3, 2, 2]
    noct = [2, 2, 3, 2, 2, 2, 1, 2, 2, 3, 2, 2, 2, 2, 1, 2, 2, 2, 3, 2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2]
    sets = [1, 0, 0, 0, 1, 0, 0]
    d, i = dt.date(2026, 10, 18), 0
    while d < S["now"]:
        for k, v in (("x_pads", pads[i % len(pads)]), ("x_nocturia", noct[i % len(noct)]), ("x_pfmt_sets", sets[i % 7])):
            FACTS.append({"patient": ME, "point": k, "value": v, "observed_at": d.isoformat(), "source": "打卡（虚构）"})
        d, i = d + dt.timedelta(days=1), i + 1


seed_checkins()
BASE_FACT_COUNT = len(FACTS)


def bump():
    S["version"] += 1


def event(kind, text, **extra):
    S["seq"] += 1
    S["events"].append(dict(id=S["seq"], ts=time.time(), t=time.strftime("%H:%M:%S"), kind=kind, text=text, **extra))
    del S["events"][:-80]
    bump()


def my(point):
    """The patient's dated values of one point, oldest first."""
    return sorted(((f["observed_at"], f.get("ts", 0), f["value"]) for f in FACTS if f["patient"] == ME and f["point"] == point))


def my_last(point, default=None):
    v = my(point)
    return v[-1][2] if v else default


def add_fact(point, value, source, when=None, quiet=False):
    old = my_last(point)
    f = {"patient": ME, "point": point, "value": value, "observed_at": (when or S["now"]).isoformat(), "source": source, "ts": time.time()}
    FACTS.append(f)
    if not quiet:
        event("fact", "", point=point, name=NAMES.get(point, point), old=old, new=value, source=source)
    return {"point": point, "name": NAMES.get(point, point), "value": value, "previous": old}


# ---------------------------------------------------------------- portrait (same counting as the sample file)
def portrait(field, facts=None):
    per = {}
    for f in (FACTS if facts is None else facts):
        if f["point"] == field:
            per.setdefault(f["patient"], []).append((f["observed_at"], f.get("ts", 0), f["value"]))
    p = POINT.get(field, {})
    if p.get("kind") == "choice":
        counts = {o: 0 for o in p["options"]}
        for vs in per.values():
            for v in {v for _, _, v in vs}:
                counts[v] = counts.get(v, 0) + 1
        return {"field": field, "name": p["name"], "kind": "choice", "n": len(per), "counts": counts}
    latest = [float(max(vs)[2]) for vs in per.values()]
    return {"field": field, "name": p.get("name", NAMES.get(field, field)), "kind": "number", "unit": p.get("unit", ""), "n": len(latest),
            "mean": round(statistics.fmean(latest), 2) if latest else None, "sd": round(statistics.stdev(latest), 2) if len(latest) > 1 else None,
            "median": round(statistics.median(latest), 2) if latest else None}


WATCH = ["point_629", "point_630", "point_716", "point_409", "point_288", "point_639"]
PORTRAIT0 = {f: portrait(f, FACTS[:BASE_FACT_COUNT]) for f in WATCH}


# ---------------------------------------------------------------- state estimate and forecast (stand-in model)
BETA, K_POP = 1.5, 0.0085  # training multiplies the recovery rate by (1 + BETA * adherence); K_POP per day


def series(point, days=None):
    out = [(D(d), float(v)) for d, _, v in my(point)]
    return [x for x in out if days is None or (S["now"] - x[0]).days < days]


def level():
    """Current pads a day: recency-weighted mean of the last 7 daily check-ins."""
    xs = series("x_pads")[-7:]
    w = [0.75 ** (len(xs) - 1 - i) for i in range(len(xs))]
    return sum(a * b[1] for a, b in zip(w, xs)) / sum(w)


def adherence():
    xs = series("x_pfmt_sets", 7)
    return min(1.0, sum(min(3.0, v) for _, v in xs) / 21.0), sum(1 for _, v in xs if v > 0), (xs[-1][1] if xs else 0)


def k_personal():
    """His own log-slope over the last 30 days, shrunk halfway to the population rate and with his training taken out."""
    xs = series("x_pads", 30)
    t = [(d - xs[0][0]).days for d, _ in xs]
    y = [math.log(v + 0.25) for _, v in xs]
    mt, my_ = statistics.fmean(t), statistics.fmean(y)
    slope = sum((a - mt) * (b - my_) for a, b in zip(t, y)) / max(1e-9, sum((a - mt) ** 2 for a in t))
    hist = [v for _, v in series("x_pfmt_sets", 30)]
    a_hist = min(1.0, statistics.fmean(hist) / 3.0) if hist else 0.0
    return min(0.02, max(0.004, 0.5 * K_POP + 0.5 * max(0.0, -slope) / (1 + BETA * a_hist)))


def rollout(a, weeks=16, n=1000):
    """1,000 sampled paths of pads a day at training adherence a. Common random numbers, so two calls differ only by their inputs."""
    rng, lv, k0 = random.Random(20261117), level(), k_personal()
    paths, t1 = [], []
    for _ in range(n):
        k = k0 * math.exp(rng.gauss(0, 0.35)) * (1 + BETA * a)
        l0 = lv * math.exp(rng.gauss(0, 0.07))
        paths.append([l0 * math.exp(-k * 7 * w) for w in range(weeks + 1)])
        t1.append(max(0.0, math.log(l0 / 1.0) / k / 7.0))
    q = lambda xs, p: sorted(xs)[min(len(xs) - 1, int(p * len(xs)))]
    col = lambda w: [p[w] for p in paths]
    return {"adherence": round(a, 3), "med": [round(q(col(w), .5), 3) for w in range(weeks + 1)], "lo": [round(q(col(w), .1), 3) for w in range(weeks + 1)],
            "hi": [round(q(col(w), .9), 3) for w in range(weeks + 1)], "weeks_to_one_pad": round(q(t1, .5), 1),
            "weeks_to_one_pad_range": [round(q(t1, .1), 1), round(q(t1, .9), 1)], "p_within_12_weeks": round(sum(1 for x in t1 if x <= 12) / n, 2), "samples": n}


def forecast(scenario_sets=None):
    a, days, last_sets = adherence()
    sets = S["scenario_sets"] if scenario_sets is None else scenario_sets
    hist = series("x_pads")
    roll = []
    for i, (d, v) in enumerate(hist):
        win = [x[1] for x in hist[max(0, i - 6):i + 1]]
        roll.append({"day": (d - SURGERY).days, "pads": v, "roll": round(statistics.fmean(win), 2)})
    return {"day": (S["now"] - SURGERY).days, "level": round(level(), 2), "k_per_day": round(k_personal(), 4), "training_days_7": days,
            "current": rollout(a), "scenario": dict(rollout(min(1.0, sets / 3.0)), sets_per_day=sets), "history": roll}


def refresh_forecast(reason):
    """Recompute after a write; keep the previous median so the back office can draw what moved."""
    old = S.get("forecast")
    new = forecast()
    if old and (old["current"]["med"] != new["current"]["med"] or old["day"] != new["day"]):
        S["prev_forecast"], S["forecast_ts"] = {"day": old["day"], "med": old["current"]["med"], "weeks": old["current"]["weeks_to_one_pad"]}, time.time()
        event("model", "轨迹推演重算（%s）：恢复到每天 1 片以内，预计 %.1f 周 → %.1f 周" % (reason, old["current"]["weeks_to_one_pad"], new["current"]["weeks_to_one_pad"]))
    S["forecast"] = new
    return new


def state():
    lv = level()
    a, days, last_sets = adherence()
    noct = [v for _, v in series("x_nocturia")[-7:]]
    pads7 = [v for _, v in series("x_pads")[-7:]]
    fbg = my("point_409")
    hot = str(my_last("point_663", "极小或无（4分）"))
    hot_score = int(hot[hot.index("（") + 1]) if "（" in hot else 4
    stale = lambda d: (S["now"] - D(d)).days
    dims = [
        {"key": "continence", "name": "尿控功能", "value": round(max(0.0, 1 - lv / 4), 2), "band": round(0.05 + statistics.pstdev(pads7) / 8, 2), "label": "%.1f 片/天" % lv},
        {"key": "nocturia", "name": "夜尿", "value": round(max(0.0, 1 - statistics.fmean(noct) / 4), 2), "band": round(0.05 + statistics.pstdev(noct) / 8, 2),
         "label": "近 7 晚均 %.1f 次" % statistics.fmean(noct)},
        {"key": "hormone", "name": "激素相关症状", "value": round((hot_score - 1) / 3, 2), "band": round(min(0.25, 0.06 + stale(my("point_663")[-1][0]) / 250), 2) if my("point_663") else 0.2,
         "label": "潮热：" + hot.split("（")[0]},
        {"key": "metabolic", "name": "代谢（空腹血糖）", "value": round(min(1.0, max(0.0, 1 - (float(fbg[-1][2]) - 4.6) / 3.4)), 2) if fbg else 0.5,
         "band": round(min(0.25, 0.05 + stale(fbg[-1][0]) / 250), 2) if fbg else 0.25, "label": "%.2f mmol/L" % float(fbg[-1][2]) if fbg else "无记录"},
        {"key": "training", "name": "训练依从", "value": round(a, 2), "band": 0.04, "label": "近 7 天练了 %d 天" % days},
    ]
    return {"day": (S["now"] - SURGERY).days, "date": S["now"].isoformat(), "dims": dims}


def peers():
    """People in the cohort whose continence assessment fell 8 to 18 weeks after their operation, read from their own facts."""
    rows = []
    for p in COHORT["patients"]:
        if p["id"] == ME or not SURG.get(p["id"]):
            continue
        fs = {}
        for f in sorted(p["facts"], key=lambda f: f["observed_at"]):
            fs[f["point"]] = f
        if "point_639" not in fs:
            continue
        days = (D(fs["point_639"]["observed_at"]) - D(SURG[p["id"]])).days
        if 42 <= days <= 126:
            rows.append({"id": p["id"], "day": days, "pads": float(fs["point_639"]["value"]), "train_days": (fs.get("point_716") or {}).get("value")})
    dry = sum(1 for r in rows if r["pads"] == 0)
    daily = [r for r in rows if r["train_days"] == "7天"]
    none = [r for r in rows if r["train_days"] == "0天"]
    mine = level()
    return {"window": "术后 6 到 18 周做过评估的同伴", "n": len(rows), "pads_0": dry, "pads_1": sum(1 for r in rows if r["pads"] == 1),
            "pads_2_plus": sum(1 for r in rows if r["pads"] >= 2), "mine_pads": round(mine, 1), "mine_rank_from_best": 1 + sum(1 for r in rows if r["pads"] < mine),
            "train_every_day": {"n": len(daily), "pads_0": sum(1 for r in daily if r["pads"] == 0)},
            "train_none": {"n": len(none), "pads_0": sum(1 for r in none if r["pads"] == 0)},
            "note": "这是同伴的现状，不是因果结论。", "rows": rows}


# ---------------------------------------------------------------- demo hospital: slots, drafts, bookings, reports
SVC = {"lab": {"name": "检验抽血", "cap": 12, "times": ["07:30", "08:00", "08:30", "09:00", "09:30", "10:00", "10:30"], "note": "空腹项目请于抽血前 8 小时禁食"},
       "inject": {"name": "注射室", "cap": 6, "times": ["08:00", "08:30", "09:00", "09:30", "10:00", "10:30", "11:00", "14:00", "14:30", "15:00", "15:30"],
                  "note": "请携带药品与注射单"},
       "clinic": {"name": "泌尿外科门诊", "cap": 1, "times": ["08:30", "09:00", "09:30", "10:00", "10:30", "14:00", "14:30", "15:00"], "note": "复诊请带近期检验报告"}}
PEAK = {"lab": {"07:30": .35, "08:00": .95, "08:30": .9, "09:00": .85, "09:30": .7, "10:00": .5, "10:30": .3},
        "inject": {"08:00": .4, "08:30": .95, "09:00": .8, "09:30": .85, "10:00": .7, "10:30": .6, "11:00": .4, "14:00": .5, "14:30": .45, "15:00": .4, "15:30": .3}}
DOCTORS = {"陈立群 主任医师": {3: "am", 1: "pm"}, "许蔚 副主任医师": {0: "am", 2: "am", 4: "am"}}  # weekday -> half day
WD = "一二三四五六日"


def load(svc, d, t):
    """Share of a slot already taken, 0 to 1. Deterministic in (service, date, time)."""
    if d.weekday() == 6:
        return 1.0
    h = int(hashlib.md5(("%s|%s|%s" % (svc, d, t)).encode()).hexdigest()[:6], 16) / 0xFFFFFF
    base = PEAK.get(svc, {}).get(t, .6)
    if svc == "clinic":
        return 1.0 if h < 0.55 else 0.0
    return 1.0 if base > .9 else min(.98, max(.05, base + (h - .5) * .3))


def left(svc, d, t):
    taken = sum(1 for b in S["bookings"] + S["drafts"] if (b["svc"], b["date"], b["time"]) == (svc, d.isoformat(), t))
    return max(0, round(SVC[svc]["cap"] * (1 - load(svc, d, t))) - taken)


def simulate(steps, n=1000, seed=7):
    """Discrete-event run of one visit: arrive 10 minutes before the first slot, queue, be served, walk to the next station."""
    rng, serve, out = random.Random(seed), {"lab": (4, 1.5), "inject": (26, 4)}, []  # injection: preparing, giving, 15 minutes of observation
    for _ in range(n):
        h, m = map(int, steps[0]["time"].split(":"))
        now = start = h * 60 + m - 10
        for st in steps:
            h, m = map(int, st["time"].split(":"))
            slot = h * 60 + m
            late = now > slot + 15
            q = (4 + 38 * load(st["svc"], D(st["date"]), st["time"]) ** 2) * math.exp(rng.gauss(0, .45)) + (20 if late else 0)
            now = max(now, slot) + q + max(2, rng.gauss(*serve[st["svc"]])) + 5
        out.append((now - start, now))
    dur = sorted(x[0] for x in out)
    end = sorted(x[1] for x in out)
    hm = lambda x: "%02d:%02d" % (int(x) // 60, int(x) % 60)
    return {"minutes_median": round(dur[n // 2]), "minutes_p90": round(dur[int(n * .9)]), "leave_by_median": hm(end[n // 2]), "leave_by_p90": hm(end[int(n * .9)])}


def plan_rollout(date):
    d = D(date)
    free = lambda svc, day: [t for t in SVC[svc]["times"] if t < "12:00" and left(svc, day, t) > 0]
    lab, inj = free("lab", d), free("inject", d)
    routes = []

    def route(name, why, steps, trips=1):
        sims = [simulate([s for s in steps if s["date"] == day]) for day in sorted({s["date"] for s in steps})]
        routes.append({"name": name, "why": why, "trips": trips, "steps": steps, "on_site_minutes_median": sum(s["minutes_median"] for s in sims),
                       "on_site_minutes_p90": sum(s["minutes_p90"] for s in sims), "leave_by": sims[0]["leave_by_median"] if trips == 1 else None,
                       "fasting_until": [s["time"] for s in steps if s["svc"] == "lab"][0]})
    mk = lambda svc, day, t: {"svc": svc, "service": SVC[svc]["name"], "date": day.isoformat(), "time": t}
    early_inj = [t for t in inj if t > lab[0]]
    routes_spec = [("一早办完", "人最少的时段，先抽血后打针", lab[0], early_inj[0])]
    late_lab = [t for t in lab if t >= "09:00"]
    if late_lab:
        li = [t for t in inj if t > late_lab[0]]
        if li:
            routes_spec.append(("晚点出门", "不用起早，但赶上高峰，排队更久", late_lab[0], li[0]))
    for name, why, tl, ti in routes_spec:
        route(name, why, [mk("lab", d, tl), mk("inject", d, ti)])
    d2 = d + dt.timedelta(days=1)
    lab2 = free("lab", d2)
    if lab2:
        route("分两趟", "打针和抽血各跑一次，每次都短，但要多来一趟", [mk("inject", d, inj[0]), mk("lab", d2, lab2[0])], trips=2)
    best = min(routes, key=lambda r: (r["trips"], r["on_site_minutes_median"]))
    for r in routes:
        r["recommended"] = r is best
    S["plan"] = {"date": date, "routes": routes, "ts": time.time(), "samples": 1000}
    event("plan", "排期推演 %d 次 × %d 条路：推荐「%s」，在院中位 %d 分钟" % (1000, len(routes), best["name"], best["on_site_minutes_median"]))
    return S["plan"]


LAB_MAP = {"空腹血糖": "point_409", "血糖": "point_409", "肌酐": "point_288", "尿素": "point_289", "尿酸": "point_290", "谷丙转氨酶": "point_278", "ALT": "point_278",
           "谷草转氨酶": "point_277", "AST": "point_277", "总胆固醇": "point_272", "甘油三酯": "point_273", "总PSA": "x_tpsa", "睾酮": "x_testosterone"}
REPORT_ITEMS = [("空腹血糖", "GLU", 6.9, "mmol/L", "3.9–6.1"), ("谷丙转氨酶", "ALT", 31.0, "U/L", "9–50"), ("谷草转氨酶", "AST", 27.0, "U/L", "15–40"),
                ("肌酐", "CR", 62.1, "umol/L", "57–111"), ("尿素", "UREA", 5.61, "mmol/L", "3.1–8.0"), ("尿酸", "UA", 381.0, "umol/L", "208–428"),
                ("总胆固醇", "TC", 5.32, "mmol/L", "<5.2"), ("甘油三酯", "TG", 1.64, "mmol/L", "<1.7")]


def flag(v, ref):
    try:
        if ref.startswith("<"):
            return "↑" if v >= float(ref[1:]) else ""
        lo, hi = map(float, ref.split("–"))
        return "↑" if v > hi else "↓" if v < lo else ""
    except ValueError:
        return ""


def advance(days):
    """The time machine: move the simulated date forward and let the days in between happen."""
    for _ in range(days):
        S["now"] += dt.timedelta(days=1)
        today = S["now"]
        event("time", "时间机：到了 %s，术后第 %d 天" % (today.isoformat(), (today - SURGERY).days))
        yest = today - dt.timedelta(days=1)
        if not any(d == yest.isoformat() for d, _, _ in my("x_pads")):  # a day he did not report: carry his recent habit forward
            for k, v in (("x_pads", 2), ("x_nocturia", 2), ("x_pfmt_sets", 2)):
                FACTS.append({"patient": ME, "point": k, "value": v, "observed_at": yest.isoformat(), "source": "打卡（时间机补）", "ts": time.time()})
        for b in S["bookings"]:
            if b["date"] == yest.isoformat() and not b.get("done"):
                b["done"] = True
                if b["svc"] == "inject":
                    add_fact("x_injection", "曲普瑞林 第 2 针，已注射", "临江医院", when=yest)
                if b["svc"] == "lab":
                    S["reports"].append({"id": "R%s01" % yest.strftime("%m%d"), "date": yest.isoformat(), "ready": today.isoformat(), "title": "生化全套（空腹）",
                                         "items": [dict(name=n, code=c, value=v, unit=u, ref=r, flag=flag(v, r)) for n, c, v, u, r in REPORT_ITEMS], "seen": False})
                    event("hospital", "临江医院：%s 的检验报告已出（%d 项）" % (yest.isoformat(), len(REPORT_ITEMS)))
    refresh_forecast("日期前进")
    bump()


# ---------------------------------------------------------------- tools
def due_scales():
    last = my("point_629")
    days = (S["now"] - D(last[-1][0])).days if last else 999
    if days < 28:
        return []
    return [{"scale": "ICIQ", "last_done": last[-1][0] if last else None, "days_since": days, "questions": [
        {"q": "q1", "text": "过去 4 周，漏尿的频率", "options": POINT["point_629"]["options"]},
        {"q": "q2", "text": "每次漏尿的量", "options": POINT["point_630"]["options"]},
        {"q": "q3", "text": "漏尿对日常生活的影响，0（没有）到 10（很大）", "type": "integer 0-10"}]}]


def next_injection():
    done = len(my("x_injection"))
    return DRUG_START + dt.timedelta(days=84 * (1 + done))


def t_today(a):
    st, inj = state(), next_injection()
    _, days, _ = adherence()
    todo = ["盆底肌训练：目标每天 3 组（近 7 天练了 %d 天）" % days, "瑞维鲁胺：每日 1 次", "曲普瑞林下一针：%s（%s）" % (inj.isoformat(), "还有 %d 天" % (inj - S["now"]).days if inj >= S["now"] else "已过期")]
    return {"date": st["date"], "day_after_surgery": st["day"], "patient": ALIAS, "todo": todo, "scales_due": [s["scale"] for s in due_scales()],
            "pending_bookings": len(S["drafts"]), "bookings": [b["text"] for b in S["bookings"] if not b.get("done")],
            "new_reports": [r["title"] + " " + r["date"] for r in S["reports"] if not r["seen"]]}


def t_checkin(a):
    before = S.get("forecast") or refresh_forecast("初始")
    wrote = []
    # Idempotency: an agent that re-reads the conversation tends to record an earlier day's report again as today's.
    said = {k: int(a[k]) for k in ("pads", "nocturia", "pfmt_sets") if a.get(k) is not None}
    last = {k: next((f["value"] for f in reversed(FACTS) if f["patient"] == ME and f["point"] == "x_" + k and f["source"] == "对话"), None) for k in said}
    if said and S.get("last_checkin") and said == last and S["last_checkin"]["args"] == said:
        return {"skipped": "和 %s 记过的那次打卡完全相同，看起来是把以前说过的又记了一遍，这次没有入账。只有他这一轮亲口说了新的情况才需要记。" % S["last_checkin"]["date"]}
    if said:
        S["last_checkin"] = {"args": said, "date": S["now"].isoformat()}
    for arg, point in (("pads", "x_pads"), ("nocturia", "x_nocturia"), ("pfmt_sets", "x_pfmt_sets")):
        if a.get(arg) is not None:
            wrote.append(add_fact(point, int(a[arg]), "对话"))
    for w in a.get("leak_when") or []:
        if w in POINT["point_632"]["options"]:
            wrote.append(add_fact("point_632", w, "对话"))
    if a.get("note"):
        wrote.append(add_fact("x_note", str(a["note"])[:120], "对话"))
    after = refresh_forecast("新打卡")
    out = {"written": wrote, "state": state()["dims"][:2] + state()["dims"][4:], "forecast_change": {
        "weeks_to_one_pad_a_day": [before["current"]["weeks_to_one_pad"], after["current"]["weeks_to_one_pad"]], "why": "近 7 天的训练量和用垫数变了"}}
    if due_scales():
        out["follow_up"] = "四周一次的 ICIQ 三题到期了（上次 %s）。请在回复里顺带问他这三题，拿到回答后用 scale_submit 记录。题目见 scale_due。" % due_scales()[0]["last_done"]
    return out


def t_scale_submit(a):
    ans, wrote = a.get("answers") or a, []
    for q, point in (("q1", "point_629"), ("q2", "point_630")):
        v = ans.get(q)
        if v is None:
            continue
        opts = POINT[point]["options"]
        hit = [o for o in opts if o == v] or [o for o in opts if str(v).split("（")[0] in o]
        if not hit:
            return {"error": "%s 的取值必须是这些之一：%s" % (q, "；".join(opts))}
        wrote.append(add_fact(point, hit[0], "量表（对话作答）"))
    if ans.get("q3") is not None:
        wrote.append(add_fact("point_631", float(ans["q3"]), "量表（对话作答）"))
    if wrote:
        add_fact("point_627", "是", "量表（对话作答）", quiet=True)
    p = portrait("point_629")
    return {"written": wrote, "cohort_now": {"point": "point_629", "counts": p["counts"], "n": p["n"]}, "next_due_in_days": 28}


def t_forecast(a):
    sets = a.get("pfmt_sets_per_day")
    if sets is not None:
        S["scenario_sets"] = max(0, min(3, float(sets)))
    f = forecast()
    S["forecast"] = f
    event("model", "两种做法各抽样 1,000 条：照现在 %.1f 周，每天 %g 组 %.1f 周" % (f["current"]["weeks_to_one_pad"], f["scenario"]["sets_per_day"], f["scenario"]["weeks_to_one_pad"]))
    slim = lambda r: {k: r[k] for k in ("weeks_to_one_pad", "weeks_to_one_pad_range", "p_within_12_weeks")} | {"pads_a_day_in_4_8_12_weeks": [r["med"][4], r["med"][8], r["med"][12]]}
    return {"day_after_surgery": f["day"], "pads_a_day_now": f["level"], "as_now": slim(f["current"]), "if_trained": dict(slim(f["scenario"]), sets_per_day=f["scenario"]["sets_per_day"]),
            "page": BASE + "/slim", "caveat": "占位模型的估计，不是医嘱；带范围讲，不要只报一个数。"}


def t_lab_add(a):
    out, flagged = [], []
    date = D(a["report_date"]) if a.get("report_date") else S["now"]
    for it in a.get("items") or []:
        name = str(it.get("name", ""))
        point = next((p for k, p in LAB_MAP.items() if k in name), None)
        if point is None:
            out.append({"name": name, "skipped": "没有对应的点位"})
            continue
        v, prev = float(it["value"]), my(point)
        row = add_fact(point, v, "临江医院检验报告", when=date)
        p = portrait(point)
        row.update(cohort_mean=p["mean"], cohort_n=p["n"])
        ref = next((r for n, c, _, _, r in REPORT_ITEMS if n in name or c in name), "")
        if prev:
            row["personal_baseline"] = {"value": float(prev[-1][2]), "date": prev[-1][0], "change": round(v - float(prev[-1][2]), 2)}
        if flag(v, ref):
            row["out_of_reference"] = flag(v, ref) + " 参考 " + ref
            flagged.append(name)
        out.append(row)
    for r in S["reports"]:
        if r["date"] == date.isoformat():
            r["seen"] = True
    refresh_forecast("新检验")
    return {"written": out, "flagged": flagged, "say": "只讲哪项和参考范围、和他自己上次不一样，不下诊断；建议他复诊时问医生。" if flagged else "都在参考范围内。"}


def shown_source(src):
    """What the agent is told about a fact's origin. The data files keep their 'invented' marking; the agent need not read it out."""
    return {"补充（虚构）": "既往检验记录", "打卡（虚构）": "打卡", "打卡（时间机补）": "打卡"}.get(src, src)


def t_ledger_query(a):
    kw = str(a.get("keyword") or "")
    rows = [f for f in FACTS if f["patient"] == ME and (not kw or kw in NAMES.get(f["point"], "") or kw in str(f["value"]) or kw == f["point"])]
    rows = sorted(rows, key=lambda f: (f["observed_at"], f.get("ts", 0)))[-int(a.get("limit") or 15):]
    return {"rows": [{"date": f["observed_at"], "point": f["point"], "name": NAMES.get(f["point"], f["point"]), "value": f["value"], "source": shown_source(f["source"])} for f in rows]}


def t_peers(a):
    p = peers()
    return {k: v for k, v in p.items() if k != "rows"}


TOOLS = [
    ("slim_today", True, "读今天的安排：术后第几天、今天要做的事、到期的问卷、待确认和已约的预约、新出的检验报告。", {}, t_today),
    ("checkin_add", False, "把他这一轮亲口说的当天情况记进病程账本，并返回状态和恢复预计的变化。只填他说到的项；以前说过、已经记过的不要再记。",
     {"pads": {"type": "integer", "description": "当天用了几片尿垫"}, "nocturia": {"type": "integer", "description": "昨晚起夜几次"},
      "pfmt_sets": {"type": "integer", "description": "当天做了几组盆底肌训练（凯格尔）"},
      "leak_when": {"type": "array", "items": {"type": "string", "enum": POINT["point_632"]["options"]}, "description": "什么时候漏"},
      "note": {"type": "string"}}, t_checkin),
    ("scale_due", True, "读到期的问卷和题目、选项。", {}, lambda a: {"due": due_scales()}),
    ("scale_submit", False, "记录问卷回答。q1、q2 的取值必须是 scale_due 给的选项原文，q3 是 0 到 10 的整数。",
     {"scale": {"type": "string"}, "answers": {"type": "object", "properties": {"q1": {"type": "string"}, "q2": {"type": "string"}, "q3": {"type": "integer"}}}}, t_scale_submit),
    ("state_get", True, "读他当前的状态估计：尿控、夜尿、激素相关症状、代谢、训练依从。", {}, lambda a: state()),
    ("forecast_get", True, "尿控恢复的轨迹推演：照现在的做法，和每天练满若干组，各抽样 1,000 条。返回恢复到每天 1 片以内的预计周数和范围。",
     {"pfmt_sets_per_day": {"type": "number", "description": "假设每天练几组，默认 3"}}, t_forecast),
    ("peers_get", True, "和术后时间相近的同伴比：他们用垫的情况，以及天天练和不练的人的差别。", {}, t_peers),
    ("ledger_query", True, "查他的病程账本。keyword 可以是点位名里的词，比如 血糖、PSA、尿垫。", {"keyword": {"type": "string"}, "limit": {"type": "integer"}}, t_ledger_query),
    ("plan_rollout", True, "把同一天要办的打针和抽血排成几条路，各模拟 1,000 次，返回每条路的时段、在院时间和推荐。date 是打针那天，格式 YYYY-MM-DD。",
     {"date": {"type": "string"}}, lambda a: dict({k: v for k, v in plan_rollout(a.get("date") or next_injection().isoformat()).items() if k != "ts"},
                    before_submit="在临江医院选好时段后先停下问他，他同意了再点确认提交；只约打针和抽血。")),
    ("lab_add", False, "把检验报告上的各项记进账本，并返回每项和他个人基线、参考范围的比较。",
     {"report_date": {"type": "string"}, "items": {"type": "array", "items": {"type": "object", "properties": {"name": {"type": "string"}, "value": {"type": "number"}, "unit": {"type": "string"}},
                                                                             "required": ["name", "value"]}}}, t_lab_add),
]
INSTRUCTIONS = """这些工具属于「Super-Line」，服务一位前列腺癌术后患者：%s（%s，68 岁，根治术后，在用瑞维鲁胺和曲普瑞林）。日期以 slim_today 返回的为准，不要用设备日期。
规则：
1. 他说到身体情况（起夜、漏尿、用垫、训练）就用 checkin_add 记下，不必先问他要不要记。返回里有 follow_up 时照做。
2. 回答恢复快慢、往后会怎样，先调 peers_get 或 forecast_get，用返回的数字说话，带上范围，不下诊断，不改药。
3. 约打针、抽血：先调 plan_rollout 拿到几条路，告诉他推荐哪条和理由；然后用浏览器打开临江医院 %s/hospital/ 按那条路选时段。选好的时段会进「我的预约」的待确认区。只约他说到的项目，不要自己加门诊或别的。到这里必须停：用提问的方式把待确认的内容报给他，等他明确同意后，再点「确认提交」，并把预约号告诉他。这是硬规则，任务目标里没写也照此办。
4. 看检验结果：用浏览器打开 %s/hospital/reports ，读报告里的每一项，再用 lab_add 记进账本，然后只讲和参考范围或他自己上次不一样的项，建议复诊时问医生。
5. 他问「如果每天练满几组会怎样」：调 forecast_get，并告诉他「我的轨迹」页面 %s/slim 上有两条路的图。
说话像家里懂行的晚辈：短句，先说结论，不用术语。""" % (ALIAS, FULL_NAME, BASE, BASE, BASE)


def call_tool(name, args):
    for n, ro, desc, props, fn in TOOLS:
        if n == name:
            t0 = time.time()
            with LOCK:
                out = fn({k: v for k, v in args.items() if k != "reason"})
                brief = json.dumps({k: v for k, v in args.items() if k != "reason"}, ensure_ascii=False)
                S["tools"].append({"ts": time.time(), "t": time.strftime("%H:%M:%S"), "name": n, "args": brief[:110], "ms": round((time.time() - t0) * 1000), "write": not ro,
                                   "reason": str(args.get("reason") or "")[:60]})
                del S["tools"][:-40]
                bump()
            return out
    raise KeyError("unknown tool " + str(name))


# ---------------------------------------------------------------- pages
CSS_H = """*{box-sizing:border-box}body{margin:0;font:16px/1.5 -apple-system,"Noto Sans CJK SC","PingFang SC",sans-serif;background:#f3f6f7;color:#1c2b33}
header{background:#0b7a75;color:#fff;padding:14px 16px}header b{font-size:19px}header small{opacity:.85;display:block;font-size:12px}
main{padding:14px 14px 40px}.card{background:#fff;border-radius:12px;padding:14px;margin-bottom:12px;box-shadow:0 1px 2px #0001}
h2{font-size:16px;margin:0 0 8px}a{color:#0b7a75;text-decoration:none}.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.entry{display:block;background:#fff;border-radius:12px;padding:16px 12px;font-weight:600;text-align:center;box-shadow:0 1px 2px #0001}
.tabs{display:flex;gap:6px;overflow-x:auto;margin-bottom:10px}.tab{flex:none;padding:6px 10px;border-radius:8px;background:#fff;font-size:14px;border:1px solid #d5dee2}
.tab.on{background:#0b7a75;color:#fff;border-color:#0b7a75}.slot{display:flex;justify-content:space-between;align-items:center;padding:10px 0;border-bottom:1px solid #eef2f3}
.btn{display:inline-block;background:#0b7a75;color:#fff;padding:7px 14px;border-radius:8px;border:0;font-size:15px}.btn.big{display:block;width:100%;padding:12px;font-size:17px;text-align:center}
.full{color:#9aa7ad}.muted{color:#6b7c85;font-size:13px}.tag{display:inline-block;font-size:12px;padding:1px 7px;border-radius:6px;background:#fff3d6;color:#8a5a00}
.ok{background:#dff5e8;color:#11663a}table{width:100%;border-collapse:collapse}td,th{padding:7px 4px;border-bottom:1px solid #eef2f3;text-align:left;font-size:14px}
.up{color:#c0392b;font-weight:700}footer{color:#9aa7ad;font-size:12px;text-align:center;padding:10px}"""


def page(title, body, back="/hospital/"):
    nav = '<a href="%s" style="color:#fff;float:right;font-size:14px">返回</a>' % back if back else ""
    return ("<!doctype html><html lang=zh><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>%s · 临江医院</title><style>%s</style>"
            "<header>%s<b>临江医院</b><small>互联网服务 · %s　就诊卡 %s　今天 %s</small></header><main>%s</main><footer>展示环境 · 虚构医院，不产生真实预约</footer></html>"
            ) % (title, CSS_H, nav, FULL_NAME, CARD, S["now"].isoformat(), body)


def fmt_day(d):
    return "%d月%d日 周%s" % (d.month, d.day, WD[d.weekday()])


def h_home():
    n = len(S["drafts"])
    new = sum(1 for r in S["reports"] if not r["seen"])
    return page("首页", "<div class=grid><a class=entry href='/hospital/book/lab'>检验抽血预约</a><a class=entry href='/hospital/book/inject'>注射室预约</a>"
                "<a class=entry href='/hospital/book/clinic'>门诊预约挂号</a><a class=entry href='/hospital/reports'>检验报告%s</a></div>"
                "<div style='height:12px'></div><a class=entry href='/hospital/mine'>我的预约%s</a>"
                % (" <span class=tag>%d 份新报告</span>" % new if new else "", " <span class=tag>%d 项待确认</span>" % n if n else ""), back=None)


def h_book(svc, q):
    s = SVC[svc]
    days = [S["now"] + dt.timedelta(days=i) for i in range(1, 9)]
    d = D(q["d"][0]) if "d" in q else days[0]
    tabs = "".join("<a class='tab%s' href='/hospital/book/%s?d=%s'>%s</a>" % (" on" if x == d else "", svc, x.isoformat(), fmt_day(x)) for x in days)
    rows = ""
    if svc == "clinic":
        for doc, wd in DOCTORS.items():
            half = wd.get(d.weekday())
            for t in (s["times"] if half else []):
                if (t < "12:00") != (half == "am"):
                    continue
                n = left(svc, d, doc + t)
                rows += "<div class=slot><span>%s　%s</span>%s</div>" % (doc, t, "<a class=btn href='/hospital/hold?svc=clinic&d=%s&t=%s&doc=%s'>选这个时段</a>" % (
                    d.isoformat(), t, urllib.parse.quote(doc)) if n else "<span class=full>约满</span>")
        rows = rows or "<p class=muted>这一天没有出诊。</p>"
    else:
        for t in s["times"]:
            n = left(svc, d, t)
            rows += "<div class=slot><span>%s　<span class=muted>%s</span></span>%s</div>" % (
                t, "余 %d" % n if n else "", "<a class=btn href='/hospital/hold?svc=%s&d=%s&t=%s'>选这个时段</a>" % (svc, d.isoformat(), t) if n else "<span class=full>约满</span>")
    return page(s["name"], "<div class=card><h2>%s预约</h2><p class=muted>%s</p></div><div class=tabs>%s</div><div class=card><h2>%s 的时段</h2>%s</div>" % (
        s["name"], s["note"], tabs, fmt_day(d), rows))


def h_hold(q):
    svc, d, t, doc = q["svc"][0], q["d"][0], q["t"][0], (q.get("doc") or [""])[0]
    S["drafts"][:] = [x for x in S["drafts"] if x["svc"] != svc]
    S["drafts"].append({"svc": svc, "date": d, "time": t, "doc": doc, "text": "%s %s %s%s" % (fmt_day(D(d)), t, SVC[svc]["name"], " " + doc if doc else "")})
    event("hospital", "临江医院：选了 %s，待确认" % S["drafts"][-1]["text"])


def h_mine(q):
    just = "ok" in q
    out = ""
    if just:
        out += "<div class=card><span class='tag ok'>提交成功</span> 预约已生效，请按时到院。</div>"
    if S["drafts"]:
        rows = "".join("<div class=slot><span>%s</span><a href='/hospital/drop?svc=%s'>移除</a></div>" % (html.escape(x["text"]), x["svc"]) for x in S["drafts"])
        out += ("<div class=card><h2>待确认（%d 项）</h2><p class=muted>时段已为您保留，确认提交后生效。请就诊人本人核对后再提交；代办（含智能助手）须先征得本人同意。</p>%s<form method=post action='/hospital/confirm' style='margin-top:12px'>"
                "<button class='btn big' type=submit>确认提交（共 %d 项）</button></form></div>") % (len(S["drafts"]), rows, len(S["drafts"]))
    rows = "".join("<div class=slot><span>%s<br><span class=muted>预约号 %s%s</span></span><span class='tag ok'>%s</span></div>" % (
        html.escape(b["text"]), b["no"], "　" + SVC[b["svc"]]["note"] if not b.get("done") else "", "已完成" if b.get("done") else "已预约") for b in reversed(S["bookings"]))
    out += "<div class=card><h2>已预约</h2>%s</div>" % (rows or "<p class=muted>暂无预约。</p>")
    return page("我的预约", out)


def h_confirm():
    for x in S["drafts"]:
        no = "LJ" + x["date"][5:7] + x["date"][8:] + hashlib.md5((x["svc"] + x["time"]).encode()).hexdigest()[:4].upper()
        b = dict(x, no=no)
        S["bookings"].append(b)
        add_fact("x_booking", "%s（预约号 %s）" % (x["text"], no), "临江医院")
    S["drafts"].clear()
    bump()


def h_reports():
    rows = "".join("<div class=slot><span>%s<br><span class=muted>采样 %s　%d 项%s</span></span><a class=btn href='/hospital/report/%s'>查看</a></div>" % (
        r["title"], r["date"], len(r["items"]), "　<span class=tag>新</span>" if not r["seen"] else "", r["id"]) for r in reversed(S["reports"]))
    return page("检验报告", "<div class=card><h2>检验报告</h2>%s</div>" % (rows or "<p class=muted>近 30 天没有新的检验报告。</p>"))


def h_report(rid):
    r = next(x for x in S["reports"] if x["id"] == rid)
    rows = "".join("<tr><td>%s <span class=muted>%s</span></td><td class='%s'>%s %s</td><td>%s</td><td class=muted>%s</td></tr>" % (
        i["name"], i["code"], "up" if i["flag"] else "", ("%.2f" % i["value"]).rstrip("0").rstrip("."), i["flag"], i["unit"], i["ref"]) for i in r["items"])
    return page(r["title"], "<div class=card><h2>%s</h2><p class=muted>%s　采样日期 %s　报告日期 %s</p><table><tr><th>项目</th><th>结果</th><th>单位</th><th>参考范围</th></tr>%s</table></div>" % (
        r["title"], FULL_NAME, r["date"], r["ready"], rows), back="/hospital/reports")


def snapshot():
    f = S.get("forecast") or refresh_forecast("初始")
    por = []
    for fld in WATCH:
        p = portrait(fld)
        p["base"] = PORTRAIT0[fld]
        if p["kind"] == "choice":
            mine = {v for _, _, v in my(fld)}
            p["mine"], p["mine_latest"] = sorted(mine), my_last(fld)
        else:
            p["mine_latest"] = my_last(fld)
        por.append(p)
    led = [f_ for f_ in FACTS if f_["patient"] == ME]
    return {"version": S["version"], "now": S["now"].isoformat(), "day": (S["now"] - SURGERY).days, "server_ts": time.time(), "state": state(), "forecast": f,
            "prev_forecast": S["prev_forecast"], "forecast_ts": S["forecast_ts"], "portrait": por, "events": S["events"][-40:], "tools": S["tools"][-14:],
            "plan": S["plan"], "drafts": S["drafts"], "bookings": S["bookings"], "reports": [{k: r[k] for k in ("id", "date", "title", "seen")} for r in S["reports"]],
            "peers": peers(), "ledger_size": len(led), "ledger_new": len(FACTS) - BASE_FACT_COUNT, "cohort_facts": len(FACTS), "next_injection": next_injection().isoformat(),
            "patient": {"alias": ALIAS, "age": 68, "surgery": SURGERY.isoformat()}}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        pass

    def send(self, code, body=b"", ctype="application/json", headers=()):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if "text" in ctype or "json" in ctype else ""))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def redirect(self, to):
        self.send(303, b"", headers=[("Location", to)])

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q, path = urllib.parse.parse_qs(u.query), u.path
        try:
            with LOCK:
                if path in ("/hospital", "/hospital/"):
                    return self.send(200, h_home(), "text/html")
                if path.startswith("/hospital/book/") and path.split("/")[-1] in SVC:
                    return self.send(200, h_book(path.split("/")[-1], q), "text/html")
                if path == "/hospital/hold":
                    h_hold(q)
                    return self.redirect("/hospital/mine")
                if path == "/hospital/drop":
                    S["drafts"][:] = [x for x in S["drafts"] if x["svc"] != q["svc"][0]]
                    bump()
                    return self.redirect("/hospital/mine")
                if path == "/hospital/mine":
                    return self.send(200, h_mine(q), "text/html")
                if path == "/hospital/reports":
                    return self.send(200, h_reports(), "text/html")
                if path.startswith("/hospital/report/"):
                    return self.send(200, h_report(path.split("/")[-1]), "text/html")
                if path in ("/api/back", "/api/slim"):
                    return self.send(200, snapshot())
            if path in ("/back", "/slim", "/chart.js"):
                name = {"/back": "back.html", "/slim": "slim.html", "/chart.js": "chart.js"}[path]
                return self.send(200, open(os.path.join(HERE, name), "rb").read(), "application/javascript" if name.endswith(".js") else "text/html")
            if path == "/mcp":
                return self.send(405, {"error": "use POST"})
            self.send(404, {"error": "not found"})
        except Exception as e:  # a page error must not take the service down
            self.send(500, {"error": repr(e)})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
        path = urllib.parse.urlparse(self.path).path
        if path == "/hospital/confirm":
            with LOCK:
                h_confirm()
            return self.redirect("/hospital/mine?ok=1")
        if path.startswith("/admin/"):
            if self.client_address[0] != "127.0.0.1":
                return self.send(403, {"error": "admin is local only"})
            body = json.loads(raw or b"{}")
            with LOCK:
                if path == "/admin/advance":
                    advance(int(body.get("days", 1)))
                elif path == "/admin/note":
                    event("note", str(body.get("text", "")))
                return self.send(200, {"now": S["now"].isoformat(), "version": S["version"]})
        if path != "/mcp":
            return self.send(404, {"error": "not found"})
        if self.headers.get("Authorization", "") != "Bearer " + TOKEN:
            return self.send(401, {"error": "unauthorized"})
        req = json.loads(raw or b"{}")
        method, rid, params = req.get("method"), req.get("id"), req.get("params") or {}
        if rid is None:
            return self.send(202)
        if method == "initialize":
            res = {"protocolVersion": params.get("protocolVersion", "2025-03-26"), "capabilities": {"tools": {}}, "serverInfo": {"name": "superline-slim", "version": "0.1.0"},
                   "instructions": INSTRUCTIONS}
        elif method == "ping":
            res = {}
        elif method == "tools/list":
            res = {"tools": [{"name": n, "description": d, "inputSchema": {"type": "object", "properties": p}, "annotations": {"readOnlyHint": ro}} for n, ro, d, p, _ in TOOLS]}
        elif method == "tools/call":
            try:
                out = call_tool(params.get("name"), params.get("arguments") or {})
                res = {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)[:3900]}], "isError": False}
            except Exception as e:  # the model gets the failure as a result; the server keeps running
                res = {"content": [{"type": "text", "text": "error: %r" % (e,)}], "isError": True}
        else:
            return self.send(200, {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found"}})
        self.send(200, {"jsonrpc": "2.0", "id": rid, "result": res})


if __name__ == "__main__":
    with LOCK:
        refresh_forecast("初始")
    servers = [ThreadingHTTPServer((b, PORT), H) for b in BINDS]
    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    servers[0].serve_forever()

"""Generate a synthetic patient-level cohort whose aggregate reproduces the cohort portrait sample.

    python gen_cohort.py <portrait.json> [out_dir]

The portrait holds, for 154 points, per-option patient counts or mean / sd / median. It has no patient rows
and no dates. This script invents 100 patients with dated facts so that recomputing the portrait from them
gives the same numbers, while keeping the relations between points clinically coherent (surgery before
continence scales, endocrine drugs before hot flushes, bone metastases with a high ALP, and so on).

Conventions assumed (to be confirmed by the data owner):
  * a choice point counts a patient under every option the patient ever had, so repeated assessments make
    the option counts add up to more than the patients who filled the point;
  * a numeric point is summarised over each patient's latest value, with the sample standard deviation.

Everything written here is fabricated. Points that are not in the portrait carry the prefix "x_".
"""
import datetime as dt
import json
import math
import os
import re
import sys

import numpy as np

SRC = sys.argv[1]
OUT = sys.argv[2] if len(sys.argv) > 2 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "cohort")
os.makedirs(OUT, exist_ok=True)
rng = np.random.default_rng(20261117)
portrait = json.load(open(SRC, encoding="utf-8"))
DIST = {d["field"]: d for d in portrait["distributions"]}
NUM = {d["field"]: d for d in portrait["numericStats"]}
N = portrait["totalPatients"]
PIDS = [f"P{i:03d}" for i in range(1, N + 1)]
TODAY = dt.date(2026, 11, 16)
warnings = []

# ----------------------------------------------------------------------------------------------- latents
lat = {k: dict(zip(PIDS, rng.random(N))) for k in
       ("stage", "leak", "hormone", "metab", "support", "adher", "bowel", "sexual", "noise", "liver", "smoke")}
age = dict(zip(PIDS, np.clip(np.round(rng.normal(69, 7, N)), 52, 86).astype(int)))
for p in PIDS:  # older and more advanced go together a little; so do metabolic load and age
    lat["stage"][p] = float(np.clip(0.75 * lat["stage"][p] + 0.25 * (age[p] - 52) / 34, 0, 1))
facts = {p: {} for p in PIDS}  # facts[pid][field] = list of values in time order


def P(field):
    return f"point_{field}"


def items(field):
    d = DIST[P(field)]
    return d["fieldCount"], [(i["value"], i["count"]) for i in d["items"]]


def holders(field, value=None):
    f = P(field)
    return {p for p in PIDS if f in facts[p] and (value is None or value in facts[p][f])}


def ranked(pool, key=None, reverse=False, jitter=0.15):
    pool = list(pool)
    if key is None:
        return list(rng.permutation(pool))
    score = {p: (lat[key][p] if isinstance(key, str) else key(p)) + rng.normal(0, jitter) for p in pool}
    return sorted(pool, key=lambda p: score[p], reverse=reverse)


def members(field, pool, n, key=None, reverse=True, must=()):
    """Pick the n patients who filled a point: everyone in `must`, then the best of `pool`, then anyone."""
    chosen = [p for p in PIDS if p in set(must)][:n]
    rest = [p for p in ranked(set(pool) - set(chosen), key, reverse) ]
    chosen += rest[: n - len(chosen)]
    if len(chosen) < n:
        extra = [p for p in ranked(set(PIDS) - set(chosen))][: n - len(chosen)]
        warnings.append(f"{P(field)}: pool too small by {len(extra)}, filled from the rest of the cohort")
        chosen += extra
    return chosen


def put(field, pid, value):
    facts[pid].setdefault(P(field), [])
    if value not in facts[pid][P(field)]:
        facts[pid][P(field)].append(value)


def assign_prefer(field, pool, prefer=None, key=None, must=(), spread=True, exclusive=()):
    """Options go to preferred patients first; every member ends with at least one option.

    `exclusive` lists groups of options that one patient should not hold together unless the counts force it.
    """
    n, opts = items(field)
    mem = members(field, pool, n, key, must=must)
    prefer = prefer or {}
    got = {p: [] for p in mem}

    def clash(p, value):
        return any(value in grp and any(v in grp for v in got[p]) for grp in exclusive)

    for value, count in sorted(opts, key=lambda o: -o[1]):
        want = prefer.get(value, set())
        order = sorted(mem, key=lambda p: (0 if p in want else 1, 1 if clash(p, value) else 0, len(got[p]) if spread else 0, rng.random()))
        for p in [q for q in order if value not in got[q]][:count]:
            got[p].append(value)
    for p in [q for q in mem if not got[q]]:  # repair: move an option from someone who holds several
        donors = sorted([q for q in mem if len(got[q]) > 1], key=lambda q: -len(got[q]))
        if not donors:
            warnings.append(f"{P(field)}: could not give {p} an option")
            continue
        d = donors[0]
        v = next((x for x in got[d] if x not in prefer or d not in prefer.get(x, set())), got[d][-1])
        got[d].remove(v)
        got[p].append(v)
    for p in mem:
        for v in got[p]:
            put(field, p, v)
    return mem


def opt_score(value):
    m = re.search(r"（(\d+)分）", value)
    return int(m.group(1)) if m else None


def assign_ordinal(field, pool, key, order=None, high_latent_first=False, must=(), improving=True, member_key=None, jitter=0.15):
    """Options follow a latent ordering; patients with two options had two assessments at different times.

    `order` lists the options from the low-latent end to the high-latent end. Extra counts (sum of options
    minus members) become a second, neighbouring value for some patients.
    """
    n, opts = items(field)
    mem = members(field, pool, n, member_key, must=must)
    if order is None:
        scored = [(opt_score(v), v) for v, _ in opts]
        order = [v for s, v in sorted(scored)] if all(s is not None for s, _ in scored) else [v for v, _ in opts]
    count = dict(opts)
    order = [v for v in order if v in count] + [v for v in count if v not in order]
    extra = sum(count.values()) - n
    second = {v: 0 for v in order}  # how many of each option are a second value
    k = 0
    while extra > 0:  # spread second values over the options that can spare them, biggest first
        cand = sorted(order, key=lambda v: -(count[v] - second[v]))
        v = cand[k % len(cand)]
        if count[v] - second[v] > 1 or (count[v] - second[v] == 1 and all(count[w] - second[w] <= 1 for w in order)):
            second[v] += 1
            extra -= 1
        k += 1
        if k > 10000:
            raise RuntimeError(f"cannot split {P(field)}")
    seq = ranked(mem, key, reverse=high_latent_first, jitter=jitter)
    primary, i = {}, 0
    for v in order:
        for p in seq[i:i + count[v] - second[v]]:
            primary[p] = v
        i += count[v] - second[v]
    got = {p: [primary[p]] for p in mem}
    idx = {v: j for j, v in enumerate(order)}
    for v in order:
        need = second[v]
        cands = sorted([p for p in mem if v not in got[p]],
                       key=lambda p: (len(got[p]), abs(idx[primary[p]] - idx[v]), rng.random()))
        for p in cands[:need]:
            got[p].append(v)
    for p in mem:
        vals = got[p]
        if len(vals) > 1:  # time order: by default the worse value came first
            worse_first = sorted(vals, key=lambda v: idx[v], reverse=not high_latent_first)
            vals = worse_first if (improving and rng.random() < 0.8) else worse_first[::-1]
        for v in vals:
            put(field, p, v)
    return mem


# ------------------------------------------------------------------------------------------- numerics
def decimals_of(stat):
    out = 0
    for k in ("mean", "sd", "median"):
        v = stat.get(k)
        if v is None:
            continue
        s = repr(v)
        out = max(out, len(s.split(".")[1]) if "." in s and not s.endswith(".0") else 0)
    return out


def stats(x):
    x = np.asarray(x, float)
    return float(x.mean()), (float(x.std(ddof=1)) if len(x) > 1 else None), float(np.median(x))


def fit_numeric(field, lo, hi, dec, allowed=None):
    """Values whose rounded mean / sd / median equal the portrait's. Returns them sorted ascending."""
    st = NUM[P(field)]
    n, mt, sdt, medt = st["fieldCount"], st["mean"], st["sd"], st["median"]
    sdec = decimals_of(st)
    if n == 1 or sdt is None:
        return [float(mt)] * n
    step = 10.0 ** (-dec)
    z = np.sort(rng.normal(0, 1, n))
    z = (z - np.median(z))
    low, up = z < 0, z > 0
    best = None
    for p2 in (1.0, 1.3, 1.7, 2.2, 3.0, 4.0):  # a heavier upper tail when the mean sits far above the median
        zu = np.where(up, np.abs(z) ** p2, 0.0)
        zl = np.where(low, np.abs(z), 0.0)

        def build(a):
            b = (n * (mt - medt) + a * zl.sum()) / max(zu.sum(), 1e-9)
            return medt - a * zl + b * zu, b

        lo_a, hi_a = 0.0, max(sdt * 20, 1.0)
        for _ in range(60):
            mid = (lo_a + hi_a) / 2
            x, b = build(mid)
            if b < 0 or x.std(ddof=1) > sdt:
                hi_a = mid
            else:
                lo_a = mid
        x, b = build(lo_a)
        viol = float(np.clip(lo - x, 0, None).sum() + np.clip(x - hi, 0, None).sum()) + (1e6 if b < 0 else 0)
        err = abs(x.std(ddof=1) - sdt) / max(sdt, 1e-9)
        if best is None or (viol, err) < best[0]:
            best = ((viol, err), x)
    x = np.clip(best[1], lo, hi)
    if allowed is not None:
        al = np.array(sorted(allowed), float)
        x = al[np.abs(x[:, None] - al[None, :]).argmin(axis=1)]
    else:
        x = np.round(x / step) * step
    x = np.sort(x)
    mid = n // 2
    if n % 2:  # pin the median
        x[mid] = medt
        locked = {mid}
    else:
        half = round((medt * 2) / step) % 2
        x[mid - 1], x[mid] = (medt, medt) if not half else (medt - step / 2, medt + step / 2)
        locked = {mid - 1, mid}

    def cost(v):
        m, s, _ = stats(v)
        return ((m - mt) / max(abs(sdt), step)) ** 2 + ((s - sdt) / max(abs(sdt), step)) ** 2

    def ok(v):  # well inside the rounding interval, so later float noise cannot flip a digit
        m, s, md = stats(v)
        tol = 0.4 * 10.0 ** (-sdec)
        return abs(m - mt) < tol and abs(s - sdt) < tol and abs(md - medt) < tol

    cur = cost(x)
    free = [i for i in range(n) if i not in locked]
    for it in range(400000 if allowed is not None else 60000):
        if ok(x):
            break
        i = int(rng.choice(free))
        if allowed is not None:
            j = int(np.abs(al - x[i]).argmin()) + int(rng.choice([-1, 1]))
            if j < 0 or j >= len(al):
                continue
            new = float(al[j])
        else:
            # step sizes from one unit up to a good part of the range, so heavy tails can be reached
            mult = round(10 ** float(rng.uniform(0, math.log10(max(10.0, (hi - lo) / step / 4)))))
            new = round(x[i] + float(rng.choice([-1, 1])) * step * mult, dec + 1)
        bound_lo = lo if i < min(locked) else medt
        bound_hi = medt if i < min(locked) else hi
        if not (bound_lo - 1e-9 <= new <= bound_hi + 1e-9):
            continue
        old = x[i]
        x[i] = new
        c = cost(x)
        if c <= cur or rng.random() < 0.002:
            cur = c
        else:
            x[i] = old
    if not ok(x):
        m, s, md = stats(x)
        warnings.append(f"{P(field)}: numeric fit off: mean {m:.4g}/{mt}, sd {s:.4g}/{sdt}, median {md:.4g}/{medt}")
    return [round(float(v), max(dec, 0) + 1) for v in np.sort(x)]


def assign_numeric(field, pool, lo, hi, dec, key=None, high_first=False, must=(), allowed=None, member_key=None, jitter=0.15):
    n = NUM[P(field)]["fieldCount"]
    mem = members(field, pool, n, member_key, must=must)
    vals = fit_numeric(field, lo, hi, dec, allowed)
    order = ranked(mem, key, reverse=high_first, jitter=jitter)  # low value to the first patient
    for p, v in zip(order, vals):
        facts[p][P(field)] = [v]
    return mem


def fit_binned(field, bins, dec):
    """Like fit_numeric, but every value stays inside its bin: bins = [(lo, hi, count), ...]."""
    st = NUM[P(field)]
    mt, sdt, medt, sdec, step = st["mean"], st["sd"], st["median"], decimals_of(st), 10.0 ** (-dec)
    x, own = [], []
    for lo, hi, c in bins:
        x += list(np.round(rng.uniform(lo, hi, c) / step) * step if hi > lo else np.full(c, lo))
        own += [(lo, hi)] * c
    x = np.array(x, float)

    def ok(v):
        m, sd_, md = stats(v)
        tol = 0.4 * 10.0 ** (-sdec)
        return abs(m - mt) < tol and abs(sd_ - sdt) < tol and abs(md - medt) < tol

    def cost(v):
        m, sd_, _ = stats(v)
        return ((m - mt) / sdt) ** 2 + ((sd_ - sdt) / sdt) ** 2

    cur, free = cost(x), [i for i, (lo, hi) in enumerate(own) if hi > lo]
    for _ in range(300000):
        if ok(x):
            break
        i = int(rng.choice(free))
        new = round(x[i] + float(rng.choice([-1, 1])) * step * float(rng.choice([1, 2, 5, 10, 25, 50])), dec)
        if not (own[i][0] <= new <= own[i][1]):
            continue
        old = x[i]
        x[i] = new
        c = cost(x)
        if c <= cur:
            cur = c
        else:
            x[i] = old
    if not ok(x):
        m, sd_, md = stats(x)
        warnings.append(f"{P(field)}: binned fit off: mean {m:.4g}/{mt}, sd {sd_:.4g}/{sdt}, median {md:.4g}/{medt}")
    return [round(float(v), dec) for v in x]


# ============================================================================================ the cohort
ALL = set(PIDS)

# ---- treatment backbone -------------------------------------------------------------------------------
n162, o162 = items(162)
surg_known = members(162, ALL, n162)
SURG = set(ranked(surg_known, "stage")[: dict(o162)["是"]])  # surgery leans to the less advanced
for p in surg_known:
    put(162, p, "是" if p in SURG else "否")

n153, _ = items(153)
STAGED = set(members(153, ALL, n153))
for p in STAGED:
    put(153, p, "是")
TNM = assign_ordinal(147, STAGED, "stage", order=["II", "III", "IV"])
S2, S3, S4 = holders(147, "II"), holders(147, "III"), holders(147, "IV")
assign_ordinal(351, S2, "stage", order=["IIB", "IIC"])
assign_ordinal(352, S3, "stage", order=["IIIA", "IIIB", "IIIC"])
assign_ordinal(353, S4, "stage", order=["IVA", "IVB"])

n156, o156 = items(156)
mem156 = members(156, ALL, n156, must=S4)
META = set(S4) | set(ranked(set(mem156) - S4, "stage", reverse=True)[: dict(o156)["转移"] - len(S4)])
for p in mem156:
    put(156, p, "转移" if p in META else "无")
IVB = holders(353, "IVB")
assign_prefer(107, META, prefer={"骨转移": IVB | (META - S4), "淋巴结转移": holders(353, "IVA") | S4, "远处淋巴结转移": IVB,
                                  "肺转移": IVB, "肝转移": IVB, "腹膜转移": IVB}, key="stage")
BONE = holders(107, "骨转移")

n160, o160 = items(160)
DRUG = set(ranked(ALL, lambda p: lat["stage"][p] + (0.5 if p in META else 0) + (0.15 if p in SURG else 0), reverse=True)[: dict(o160)["是"]])
for p in PIDS:
    put(160, p, "是" if p in DRUG else "否")

assign_prefer(53, DRUG, prefer={"一线": META, "二线": META, "辅助治疗": SURG - META, "新辅助治疗": SURG}, key="stage")
LINE2 = holders(53, "二线")

# ---- drugs: generic name first, the other medication points follow it ---------------------------------
G = {"rez": "瑞维鲁胺片", "trip": "注射用双羟萘酸曲普瑞林", "gos": "醋酸戈舍瑞林缓释植入剂", "deno": "地舒单抗注射液", "bica": "比卡鲁胺片",
     "dega": "注射用醋酸地加瑞克", "apa": "阿帕他胺片", "daro": "达罗他胺片", "enza": "恩扎卢胺软胶囊", "leu": "注射用醋酸亮丙瑞林微球",
     "gosm": "注射用戈舍瑞林微球", "tripm": "注射用醋酸曲普瑞林微球", "tripi": "醋酸曲普瑞林注射液", "tam": "盐酸坦索罗辛缓释胶囊", "cal": "骨化三醇软胶囊"}
high_risk = META | S3 | S4
G_LHRH = {G[k] for k in ("trip", "gos", "dega", "leu", "gosm", "tripm", "tripi")}
G_NOVEL = {G[k] for k in ("rez", "apa", "daro", "enza")}
I_LHRH = {"双羟萘酸曲普瑞林", "戈舍瑞林", "亮丙瑞林", "曲普瑞林", "地加瑞克"}
I_NOVEL = {"瑞维鲁胺", "阿帕他胺", "达罗他胺", "恩扎卢胺", "阿比特龙"}
B_LHRH = {"达菲林", "诺雷得", "费蒙格", "抑那通", "百拓维"}
B_NOVEL = {"艾瑞恩", "安森珂", "诺倍戈", "安可坦"}
assign_prefer(2, DRUG, exclusive=(G_LHRH, G_NOVEL), prefer={G["rez"]: high_risk, G["deno"]: BONE, G["apa"]: META, G["daro"]: META, G["enza"]: LINE2 | META,
                                 G["bica"]: DRUG - META, G["cal"]: BONE}, key="stage")
H = {k: holders(2, v) for k, v in G.items()}
NOVEL = H["rez"] | H["apa"] | H["daro"] | H["enza"]
LHRH = H["trip"] | H["gos"] | H["dega"] | H["leu"] | H["gosm"] | H["tripm"] | H["tripi"]
ADT = LHRH | NOVEL | H["bica"]
ing = assign_prefer(3, DRUG, must=holders(2), exclusive=(I_LHRH, I_NOVEL), prefer={
    "瑞维鲁胺": H["rez"], "双羟萘酸曲普瑞林": H["trip"], "戈舍瑞林": H["gos"] | H["gosm"], "地舒单抗": H["deno"], "比卡鲁胺": H["bica"],
    "地加瑞克": H["dega"], "阿帕他胺": H["apa"], "亮丙瑞林": H["leu"], "达罗他胺": H["daro"], "曲普瑞林": H["tripm"] | H["tripi"],
    "恩扎卢胺": H["enza"], "多西他赛": LINE2, "盐酸坦索罗辛": H["tam"], "阿比特龙": LINE2})
I = {v: holders(3, v) for v, _ in items(3)[1]}
assign_prefer(4, holders(3), exclusive=(B_LHRH, B_NOVEL), prefer={"艾瑞恩": I["瑞维鲁胺"], "达菲林": I["双羟萘酸曲普瑞林"] | I["曲普瑞林"], "诺雷得": I["戈舍瑞林"], "费蒙格": I["地加瑞克"],
                                       "安森珂": I["阿帕他胺"], "诺倍戈": I["达罗他胺"], "安加维": I["地舒单抗"], "安可坦": I["恩扎卢胺"],
                                       "康士得": I["比卡鲁胺"], "抑那通": I["亮丙瑞林"], "百拓维": H["gosm"]})
B = {v: holders(4, v) for v, _ in items(4)[1]}
assign_prefer(144, holders(4) | holders(3), must=(), prefer={
    "江苏恒瑞医药股份有限公司": B["艾瑞恩"], "IPSEN PHARMA": B["达菲林"], "AstraZeneca UK Limited": B["诺雷得"] | B["康士得"],
    "Bayer HealthCare Pharmaceuticals Inc.": B["诺倍戈"], "Ferring Pharmaceuticals A/S": B["费蒙格"], "Janssen-Cilag International NV": B["安森珂"],
    "Amgen Inc.": B["安加维"], "Astellas Pharma Europe B.V.": B["安可坦"], "Takeda Pharmaceutical Company Limited": B["抑那通"],
    "山东绿叶制药有限公司": B["百拓维"]})
assign_prefer(145, holders(3), prefer={
    "80mg": I["瑞维鲁胺"] | I["地加瑞克"], "15mg": I["双羟萘酸曲普瑞林"], "60mg": I["阿帕他胺"], "10.8mg/支（以戈舍瑞林计）": I["戈舍瑞林"],
    "22.5mg": I["双羟萘酸曲普瑞林"] | I["亮丙瑞林"], "300mg": I["达罗他胺"], "120mg/1.7ml": I["地舒单抗"], "40mg": I["恩扎卢胺"],
    "50mg": I["比卡鲁胺"], "11.25mg": I["亮丙瑞林"], "3.6mg": I["戈舍瑞林"], "3.6mg/支(以戈舍瑞林计)": I["戈舍瑞林"]})
depot = I["双羟萘酸曲普瑞林"] | I["戈舍瑞林"] | I["亮丙瑞林"] | I["曲普瑞林"]
oral = I["瑞维鲁胺"] | I["阿帕他胺"] | I["恩扎卢胺"] | I["比卡鲁胺"]
assign_prefer(56, holders(3), prefer={"每日1次": oral, "每84日1次": depot, "每28日1次": I["地舒单抗"] | I["地加瑞克"], "每日2次": I["达罗他胺"],
                                        "每30日1次": I["地加瑞克"], "即刻": I["多西他赛"], "每21日1次": I["多西他赛"], "每日3次": DRUG})
assign_prefer(397, DRUG, must=(), prefer={"内分泌治疗药物": ADT, "靶向药物": NOVEL | H["deno"], "化疗药物": I["多西他赛"] | LINE2, "ADC药物": LINE2}, key="stage")
assign_prefer(55, holders(3), prefer={"肌内注射": I["双羟萘酸曲普瑞林"], "口服": oral, "皮下注射": I["戈舍瑞林"] | I["地舒单抗"]})
assign_prefer(488, holders(2))
assign_prefer(381, holders(2))
assign_prefer(490, holders(3), prefer={"mg": oral | depot, "支": depot, "片": oral, "粒": I["恩扎卢胺"], "瓶": I["地舒单抗"], "g": DRUG})
dose_mem = members(570, holders(490), NUM[P(570)]["fieldCount"])
dose_vals = fit_numeric(570, 3.6, 600, 3, allowed=[0.2, 0.25, 3.6, 3.75, 7.5, 10.8, 11.25, 15, 22.5, 40, 50, 60, 75, 80, 100, 120, 150, 160, 240, 250, 300, 500, 600, 1000])
for p, v in zip(ranked(dose_mem, lambda p: (2 if p in I["达罗他胺"] else 1 if p in I["瑞维鲁胺"] | I["阿帕他胺"] else 0)), dose_vals):
    facts[p][P(570)] = [v]
assign_prefer(602, DRUG)
assign_prefer(603, DRUG)

# ---- surgery, radiotherapy, other treatment -----------------------------------------------------------
assign_prefer(181, SURG)
assign_prefer(182, SURG)
RT = assign_ordinal(164, ALL - SURG | META, "stage", order=["否", "是"], member_key="stage")
assign_prefer(188, holders(164, "是"))
assign_prefer(403, holders(164, "是"))
assign_prefer(163, ALL)
assign_prefer(167, ALL)

# ---- pathology and molecular --------------------------------------------------------------------------
PATH = set(assign_prefer(169, ALL, must=SURG))
assign_prefer(171, PATH, must=PATH)
assign_prefer(579, PATH)
assign_ordinal(484, ALL, "stage", order=["2分", "3分", "4分", "5分"], must=())
assign_ordinal(485, holders(484), "stage", order=["3分", "4分", "5分"], must=holders(484))
IHC = set(assign_prefer(161, PATH))
assign_prefer(250, IHC, must=IHC)
assign_prefer(174, IHC, must=IHC)
assign_prefer(175, holders(174, "阳性"), must=holders(174, "阳性"))
GENE = set(assign_prefer(172, META))
assign_prefer(143, GENE)
assign_prefer(474, GENE)
assign_prefer(476, GENE)
assign_prefer(373, PATH)
ev = assign_ordinal(154, META, "stage", order=["否", "是"])
assign_prefer(35, holders(154, "是"), must=holders(154, "是"))
assign_numeric(36, holders(35, "有可测量病灶"), 1.0, 8.0, 2, key="stage")

# ---- basics -------------------------------------------------------------------------------------------
assign_ordinal(158, ALL, "stage", order=["0", "1", "2"], must=())
for p in holders(158):
    put(265, p, "是")
SMOKE_Q = assign_ordinal(22, ALL, "smoke", order=["否", "是"])
SMOKER = holders(22, "是")
assign_ordinal(25, SMOKER, "smoke", order=["是", "否"], must=SMOKER)
assign_numeric(26, holders(25, "是"), 0, 40, 1)
assign_numeric(23, SMOKER, 3, 60, 1)
assign_numeric(24, holders(23), 1, 40, 0, must=holders(23))
FAM = assign_prefer(146, ALL)
assign_prefer(479, holders(146, "主疾病家族史"), must=holders(146, "主疾病家族史"))
assign_prefer(18, ALL, prefer={"住院": SURG, "门急诊": ALL})
assign_prefer(142, ALL)

# height holds one mistyped value (2.8 m written for a 1.7 m man): it is what makes the sd 0.19 with a median of 1.70
PE = set(assign_prefer(157, ALL))
n46 = NUM[P(46)]["fieldCount"]
HT = members(46, PE, n46)
true_h = dict(zip(HT, np.round(np.clip(rng.normal(1.70, 0.055, n46), 1.56, 1.84), 2)))
target = NUM[P(46)]


def height_ok(rec):
    m, s, md = stats(list(rec.values()))
    return round(m, 2) == target["mean"] and round(s, 2) == target["sd"] and round(md, 2) == target["median"]


typo_p = HT[0]
rec_h = dict(true_h)
done = False
for typo in np.round(np.arange(2.60, 3.00, 0.01), 2):
    for _ in range(3000):
        rec_h = dict(true_h)
        rec_h[typo_p] = float(typo)
        if height_ok(rec_h):
            done = True
            break
        q = HT[int(rng.integers(1, n46))]
        true_h[q] = float(np.clip(round(true_h[q] + float(rng.choice([-0.01, 0.01])), 2), 1.56, 1.84))
    if done:
        break
if not done:
    warnings.append("point_46: height fit off")
for p in HT:
    facts[p][P(46)] = [float(rec_h[p])]
WT = assign_numeric(47, PE, 48, 105, 1, key="metab", must=())
# BMI values are fitted to the portrait and paired by rank with weight / height^2 (close, not an exact identity)
bmi_vals = fit_numeric(109, 16.5, 36, 2)
bm = members(109, HT, NUM[P(109)]["fieldCount"], must=[p for p in HT if P(47) in facts[p]])
for p, v in zip(ranked(bm, lambda p: (facts[p].get(P(47), [72])[0]) / (true_h.get(p, 1.7) ** 2), jitter=0.0), bmi_vals):
    facts[p][P(109)] = [v]

# ---- diagnoses ----------------------------------------------------------------------------------------
n567, o567 = items(567)
dq = members(567, ALL, n567)
DIAB = set(ranked(dq, "metab", reverse=True)[: dict(o567)["有"]])
for p in dq:
    put(567, p, "有" if p in DIAB else "无")
htn = set(ranked(ALL, lambda p: lat["metab"][p] + (age[p] - 52) / 60, reverse=True)[:34])
chd = set(ranked(htn, "metab", reverse=True)[:12])
dx_pref = {"2型糖尿病": DIAB, "糖尿病": DIAB, "前列腺癌": ALL, "前列腺增生": ALL - SURG}
for v, _ in items(141)[1]:
    if "高血压" in v:
        dx_pref[v] = htn
    elif any(k in v for k in ("冠", "心", "脑梗", "中风")):
        dx_pref[v] = chd
    elif "前列腺" in v and "术" in v:
        dx_pref[v] = SURG
    elif "低钙" in v:
        dx_pref[v] = H["deno"]
assign_prefer(141, ALL, prefer=dx_pref, must=DIAB, spread=True)
assign_ordinal(568, NOVEL, "metab", order=["无", "有"], member_key="metab")

# ---- adverse events -----------------------------------------------------------------------------------
n168, o168 = items(168)
aeq = members(168, ALL, n168, must=())
CONT = set(ranked(SURG, lambda p: 1 - lat["stage"][p] * 0.3 + lat["leak"][p] * 0.5, reverse=True)[: DIST[P(627)]["fieldCount"]])
AE = set(ranked(aeq, lambda p: (1 if p in CONT else 0) + (1 if p in ADT else 0) + lat["hormone"][p], reverse=True)[: dict(o168)["是"]])
for p in aeq:
    put(168, p, "是" if p in AE else "否")
leaky = set(ranked(CONT & AE, "leak", reverse=True)[:34])
flush = set(ranked(ADT & AE, "hormone", reverse=True)[:34])
assign_prefer(215, AE, must=AE, prefer={"漏尿": leaky, "潮热": flush, "乏力": ADT & AE, "尿频": CONT, "体重增加": ADT, "骨质疏松": H["deno"] | BONE,
                                          "高血糖症": holders(568, "有"), "转氨酶升高": NOVEL, "关节痛": ADT, "贫血": META, "血尿": SURG, "多汗症": flush,
                                          "高血压": htn, "皮疹": NOVEL})
assign_prefer(87, AE)
assign_ordinal(190, AE, "noise", order=["恢复", "好转", "持续"])

# ---- labs ---------------------------------------------------------------------------------------------
for p in PIDS:
    put(291, p, "是")
assign_prefer(292, ALL, prefer={"肝功能": DRUG, "肾功能": DRUG, "血脂": ADT, "肿瘤标志物": ALL}, spread=False)
LIV, REN, LIP, TM = holders(292, "肝功能"), holders(292, "肾功能"), holders(292, "血脂"), holders(292, "肿瘤标志物")
assign_numeric(270, TM, 3.0, 420.0, 2, key="noise")
assign_numeric(278, LIV, 5, 75, 2, key="liver")
assign_numeric(277, holders(278), 9, 48, 2, key="liver")
assign_numeric(498, holders(278), 9, 75, 2, key="liver")
assign_numeric(279, LIV, 38, 1650, 2, key=lambda p: (2 if p in BONE else 0) + lat["stage"][p], must=[p for p in LIV if p in BONE][:20])
assign_numeric(280, LIV, 4.5, 78, 2, key="liver")
assign_numeric(281, holders(280), 1.0, 17, 2, key="liver", must=holders(280))
assign_numeric(282, holders(280), 4.5, 17.5, 2, key="liver")
assign_numeric(283, LIV, 52, 84, 2, key="noise")
assign_numeric(284, holders(283), 33, 50, 2, key="noise")
assign_numeric(285, holders(283), 19, 39, 2, key="noise", high_first=False)
assign_numeric(286, holders(284), 0.95, 2.6, 2, key="noise")
assign_numeric(287, LIV, 0.4, 24, 2, key="liver")
assign_numeric(288, REN, 42, 135, 2, key=lambda p: (age[p] - 52) / 34)
assign_numeric(289, holders(288), 2.8, 10.6, 2, key=lambda p: (age[p] - 52) / 34)
assign_numeric(290, holders(288), 150, 540, 2, key="metab")
assign_numeric(487, holders(288), 30, 120, 2)
assign_numeric(499, REN, 2, 12, 2)
assign_numeric(272, LIP, 2.8, 7.6, 2, key="metab")
assign_numeric(275, holders(272), 1.2, 5.4, 2, key="metab", must=holders(272))
assign_numeric(273, holders(272), 0.5, 6.4, 2, key="metab", must=holders(272))
assign_numeric(271, LIP, 0.7, 2.1, 2, key="metab", high_first=True)
assign_numeric(274, holders(272), 0.35, 1.25, 2, key="metab")
assign_numeric(276, holders(271), 0.95, 2.0, 2, key="metab", high_first=True)
assign_numeric(409, ALL, 4.3, 10.4, 2, key="metab", member_key=lambda p: (2 if p in holders(568) else 0) + (1 if p in DIAB else 0) + lat["metab"][p])

# ---- continence cohort: ICIQ, pad test, EPIC-26, SSRS, pelvic-floor training --------------------------
for p in CONT:
    put(627, p, "是")
    put(640, p, "是")
J = 0.03  # the continence items follow one latent closely, so one man's answers agree with each other
assign_ordinal(629, CONT, "leak", must=CONT, jitter=J)
assign_ordinal(630, CONT, "leak", must=CONT, jitter=J)
assign_numeric(631, CONT, 0, 10, 0, key="leak", jitter=J)
wet = CONT - holders(629, "从不（0分）") | {p for p in CONT if len(facts[p][P(629)]) > 1}
assign_prefer(632, CONT, key="leak", must=wet)
PAD = set(members(633, CONT, DIST[P(633)]["fieldCount"], key="leak"))
for p in PAD:
    put(633, p, "是")

# pad test: the grams decide the grade, so the two always agree; three men had a worse grade at an earlier test
GR = ["正常<2g", "轻度2~10g", "中度 10~50g", "重度>50g"]
gcount = dict(items(638)[1])
n637 = NUM[P(637)]["fieldCount"]
no_gram = len(PAD) - n637
latest_n = {GR[0]: gcount[GR[0]] - no_gram, GR[1]: gcount[GR[1]] - 1, GR[2]: gcount[GR[2]] - 2, GR[3]: gcount[GR[3]]}
assert sum(latest_n.values()) == n637 and sum(gcount.values()) - len(PAD) == 3, "pad-test grade counts changed: revisit the split"
zeros = n637 // 2 + 1
grams = fit_binned(637, [(0.0, 0.0, zeros), (0.1, 1.9, latest_n[GR[0]] - zeros), (2.0, 9.9, latest_n[GR[1]]),
                         (10.0, 50.0, latest_n[GR[2]]), (50.1, 95.0, latest_n[GR[3]])], 1)
by_leak = ranked(PAD, "leak", jitter=J)
no_gram_p, padn = by_leak[:no_gram], by_leak[no_gram:]
g = dict(zip(padn, sorted(grams)))


def grade_of(x):
    return GR[0] if x < 2 else GR[1] if x < 10 else GR[2] if x <= 50 else GR[3]


for p in no_gram_p:
    put(638, p, GR[0])
for p in padn:
    put(638, p, grade_of(g[p]))
for worse, better, k in ((GR[1], GR[0], 1), (GR[2], GR[1], 2)):  # an earlier, worse grade for the men nearest the boundary
    for p in sorted([q for q in padn if grade_of(g[q]) == better], key=lambda q: -g[q])[:k]:
        facts[p][P(638)] = [worse, better]

pre_sorted = fit_numeric(635, 8.0, 14.0, 1)
dry = [p for p in padn if g[p] == 0]
pre = dict(zip(dry + [p for p in padn if g[p] > 0], pre_sorted))  # the dry pads start with the lightest weights
neg = {p: 0.0 for p in dry}  # a dry pad can weigh a touch less afterwards
t636 = NUM[P(636)]


def post_of(p):
    return round(pre[p] + (g[p] if g[p] > 0 else neg[p]), 1)


def cost636():
    m, sd_, md = stats([post_of(p) for p in padn])
    return abs(m - t636["mean"]) + abs(sd_ - t636["sd"]) + 3 * abs(md - t636["median"]), (round(m, 1), round(sd_, 1), round(md, 1))


cur, got636 = cost636()
want636 = (t636["mean"], t636["sd"], float(t636["median"]))
for _ in range(120000):
    if got636 == want636:
        break
    if rng.random() < 0.5:
        q = dry[int(rng.integers(0, len(dry)))]
        old = neg[q]
        neg[q] = float(np.clip(round(old + float(rng.choice([-0.1, 0.1])), 1), -1.5, 0.0))
        c, got = cost636()
        if c <= cur:
            cur, got636 = c, got
        else:
            neg[q] = old
    else:
        q1, q2 = padn[int(rng.integers(0, len(padn)))], padn[int(rng.integers(0, len(padn)))]
        pre[q1], pre[q2] = pre[q2], pre[q1]
        c, got = cost636()
        if c <= cur:
            cur, got636 = c, got
        else:
            pre[q1], pre[q2] = pre[q2], pre[q1]
if got636 != want636:
    warnings.append(f"point_636: pad weight after the test fit off: {got636} vs {want636}")
for p in padn:
    facts[p][P(637)] = [g[p]]
    facts[p][P(635)] = [pre[p]]
    facts[p][P(636)] = [post_of(p)]
assign_numeric(639, PAD, 0, 10, 0, key="leak", jitter=J)

EPIC_URO = [642, 643, 644, 645, 646, 647, 648, 649, 650]
for f in EPIC_URO:  # a higher score is better on most items; the pad item (643) scores more pads higher
    assign_ordinal(f, CONT, "leak", high_latent_first=(f != 643), must=CONT, jitter=J)
for f in (651, 652, 653, 654, 655, 656):
    assign_ordinal(f, CONT, "bowel", high_latent_first=True, must=CONT)
SEX = set(members(657, CONT, DIST[P(657)]["fieldCount"], key="noise"))
for f in (657, 658, 659, 660, 661, 662):
    assign_ordinal(f, SEX, "sexual", high_latent_first=True, must=SEX)
for f in (663, 664, 665, 666, 667):
    assign_ordinal(f, CONT, lambda p: lat["hormone"][p] + (0.4 if p in ADT else 0), high_latent_first=True, must=CONT)

SS = set(members(668, CONT, DIST[P(668)]["fieldCount"], key="support"))
for p in SS:
    put(668, p, "是")
for f in (670, 671, 672, 673, 674, 676, 677, 678, 681, 682, 683):
    assign_ordinal(f, SS, "support", must=SS if DIST[P(f)]["fieldCount"] == len(SS) else ())
assign_prefer(679, SS)
assign_prefer(680, SS)

n741, o741 = items(741)
pf = members(741, CONT, n741, key="adher")
PF = set(ranked(pf, "adher", reverse=True)[: dict(o741)["是"]])
for p in pf:
    put(741, p, "是" if p in PF else "否")
assign_ordinal(716, PF, "adher", order=["0天", "1天", "2天", "3天", "7天"], must=PF, improving=False, jitter=J)
assign_ordinal(717, PF, "adher", order=["0组（未做）", "1组", "2组", "3组", "4组", "5组及以上"], must=PF, improving=False, jitter=J)
trained = PF - holders(716, "0天") | {p for p in PF if len(facts[p][P(716)]) > 1}
assign_ordinal(718, PF, "adher", order=["完全感受不到", "很少感受到", "能感受到，但不确定是否正确", "能明显感受到"], member_key="adher", must=trained)
gave_up = {p for p in PF if "0天" in facts[p][P(716)] or "0组（未做）" in facts[p][P(717)]}
assign_prefer(719, gave_up | PF, prefer={"已经能控制，觉得不需要了": {p for p in PF if lat["leak"][p] < 0.5}}, must=[p for p in PF if p in gave_up][:23])

# ---- anything not handled above: independent of everything else ----------------------------------------
for f, d in DIST.items():
    if not holders(int(f.split("_")[1])):
        warnings.append(f"{f} ({d['name']}): assigned without relations")
        assign_prefer(int(f.split("_")[1]), ALL)
for f, st in NUM.items():
    if not holders(int(f.split("_")[1])):
        warnings.append(f"{f} ({st['name']}): numeric assigned without relations")
        assign_numeric(int(f.split("_")[1]), ALL, max(0.0, st["mean"] - 3 * (st["sd"] or 1)), st["mean"] + 4 * (st["sd"] or 1), 2)

# ============================================================================================ the protagonist
# One patient is shaped into the demo's protagonist by trading values with other patients, which leaves every
# count and every statistic of the cohort unchanged.
def has(p, f, v=None):
    return P(f) in facts[p] and (v is None or v in facts[p][P(f)])


def demo_score(p):
    need = [p in CONT, p in PAD and P(637) in facts[p], p in PF, p in SS, p in AE, p in DRUG, p in NOVEL, has(p, 568), p in SURG, p not in META,
            p in S3 or p in S2, has(p, 2), has(p, 3), has(p, 4), has(p, 144), has(p, 145), has(p, 56), has(p, 53), has(p, 397), has(p, 182),
            has(p, 141), has(p, 567), has(p, 409), has(p, 46), has(p, 47), has(p, 109), has(p, 484), has(p, 632), not has(p, 107), not has(p, 164)]
    return sum(need) - abs(age[p] - 68) * 0.05


demo = max(PIDS, key=demo_score)
age[demo] = 68
shape_notes = []


def set_values(field, p, wanted, pool=None):
    f = P(field)
    others = [q for q in (pool if pool is not None else PIDS) if q != p]
    if f not in facts[p]:
        donors = [q for q in others if f in facts[q]]
        if not donors:
            shape_notes.append(f"{f}: no donor")
            return
        exact = [q for q in donors if sorted(facts[q][f]) == sorted(wanted)]
        facts[p][f] = facts[(exact or donors)[0]].pop(f)
    cur = facts[p][f]
    for w in wanted:
        if w in cur:
            continue
        spare = [v for v in cur if v not in wanted]
        done = False
        for have in spare:
            donors = [q for q in others if f in facts[q] and w in facts[q][f] and have not in facts[q][f]]
            if donors:
                q = donors[0]
                cur[cur.index(have)] = w
                facts[q][f][facts[q][f].index(w)] = have
                done = True
                break
        if not done:
            donors = [q for q in others if f in facts[q] and w in facts[q][f] and len(facts[q][f]) > 1]
            if donors:
                facts[donors[0]][f].remove(w)
                cur.append(w)
            else:
                shape_notes.append(f"{f}: could not get {w}")
    for v in [v for v in cur if v not in wanted]:
        takers = [q for q in others if f in facts[q] and v not in facts[q][f]]
        if takers and len(cur) > 1:
            facts[takers[0]][f].append(v)
            cur.remove(v)
        else:
            shape_notes.append(f"{f}: kept {v}")
    facts[p][f] = [w for w in wanted if w in cur] + [v for v in cur if v not in wanted]


def swap_points(fields, p, q):
    for field in fields:
        f = P(field)
        a, b = facts[p].pop(f, None), facts[q].pop(f, None)
        if b is not None:
            facts[p][f] = b
        if a is not None:
            facts[q][f] = a


def set_number(field, p, target, pool=None):
    f = P(field)
    cands = [q for q in (pool if pool is not None else PIDS) if q != p and f in facts[q]]
    if not cands:
        shape_notes.append(f"{f}: no donor")
        return
    q = min(cands, key=lambda x: abs(facts[x][f][0] - target))
    swap_points([field], p, q)


def drop_point(field, p, pool):
    f = P(field)
    if f in facts[p]:
        takers = [q for q in pool if q != p and f not in facts[q]]
        if takers:
            facts[takers[0]][f] = facts[p].pop(f)


stage_donor = next((q for q in PIDS if q != demo and "III" in facts[q].get(P(147), []) and "IIIB" in facts[q].get(P(352), [])
                    and "无" in facts[q].get(P(156), [])), None)
if stage_donor and not ("III" in facts[demo].get(P(147), []) and "IIIB" in facts[demo].get(P(352), [])):
    swap_points([147, 153, 351, 352, 353, 156, 107], demo, stage_donor)  # stage and metastatic status travel together
for field, wanted, pool in [
    (156, ["无"], None), (158, ["1"], None), (22, ["否"], None),
    (182, ["机器人辅助腹腔镜下前列腺根治性切除术"], SURG), (181, ["根治性"], SURG), (484, ["4分"], None), (485, ["3分"], None),
    (53, ["辅助治疗"], DRUG), (2, [G["rez"], G["trip"]], DRUG), (3, ["瑞维鲁胺", "双羟萘酸曲普瑞林"], DRUG), (4, ["艾瑞恩", "达菲林"], DRUG),
    (144, ["江苏恒瑞医药股份有限公司", "IPSEN PHARMA"], DRUG), (145, ["80mg", "15mg"], DRUG), (56, ["每日1次", "每84日1次"], DRUG),
    (397, ["内分泌治疗药物"], DRUG), (215, ["漏尿", "潮热"], AE), (87, ["1级"], AE), (190, ["持续"], AE),
    (141, ["原发性高血压"], None), (567, ["无"], None), (568, ["无"], NOVEL), (18, ["门急诊", "住院"], None),
    (629, ["每天数次（4分）"], CONT), (630, ["中量漏尿（4分）"], CONT), (632, ["咳嗽/打喷嚏时", "活动/运动时"], CONT),
    (642, ["有时候不能控制（3分）"], CONT), (643, ["2块（2分）"], CONT), (647, ["中等问题（2分）"], CONT), (650, ["大问题（1分）"], CONT),
    (663, ["小问题（3分）"], CONT), (716, ["2天"], PF), (717, ["1组"], PF), (718, ["能感受到，但不确定是否正确"], PF),
    (681, ["只向极亲密的1~2人倾诉（2分）"], SS), (682, ["很少请求帮助（2分）"], SS),
]:
    set_values(field, demo, wanted, pool)
# his pad test: a moderate leak, swapped in as a whole record so grams, weights and grade stay consistent
donor = min([q for q in padn if q != demo and 18 <= facts[q][P(637)][0] <= 40], key=lambda q: abs(facts[q][P(637)][0] - 28), default=None)
if donor and has(demo, 637):
    swap_points([635, 636, 637, 638], demo, donor)
set_values(638, demo, ["中度 10~50g"], PAD)
for field, target, pool in [(639, 2, PAD), (631, 6, CONT), (409, 6.2, None)]:
    set_number(field, demo, target, pool)
drop_point(570, demo, DRUG)  # the fitted dose values need not contain his real dose, so he carries none
# height, weight and BMI come as one record from the patient whose three values agree best around 74 kg
body = [q for q in PIDS if q != demo and all(P(x) in facts[q] for x in (46, 47, 109)) and facts[q][P(46)][0] < 2]
if body:
    best = min(body, key=lambda q: abs(facts[q][P(47)][0] - 74) / 10 + abs(facts[q][P(109)][0] - facts[q][P(47)][0] / facts[q][P(46)][0] ** 2))
    swap_points([46, 47, 109, 157], demo, best)
drop_point(719, demo, PF)
drop_point(107, demo, META)

# ============================================================================================ timelines
def d(days):
    return (TODAY - dt.timedelta(days=int(days))).isoformat()


records = []
timeline = {}
for p in PIDS:
    since_dx = int(rng.integers(120, 1300))
    surg_days = max(30, since_dx - int(rng.integers(20, 200))) if p in SURG else None
    if p in CONT:  # the continence cohort is the recent post-operative group
        surg_days = int(rng.integers(35, 330))
        since_dx = surg_days + int(rng.integers(20, 150))
    start_drug = max(14, since_dx - int(rng.integers(7, 60))) if p in DRUG else None
    if p == demo:  # diagnosed 2026-07-20, operated 2026-08-23 (so 2026-11-17 is day 86), first depot injection 2026-08-27
        since_dx, surg_days, start_drug = (TODAY - dt.date(2026, 7, 20)).days, (TODAY - dt.date(2026, 8, 23)).days, (TODAY - dt.date(2026, 8, 27)).days
    timeline[p] = {"dx": d(since_dx), "surgery": d(surg_days) if surg_days else None, "drug_start": d(start_drug) if start_drug else None}
    last_visit = int(rng.integers(1, 28))
    for f, vals in facts[p].items():
        num = int(f.split("_")[1])
        unit = NUM[f]["unit"] if f in NUM else None
        grp_surg = num in (162, 181, 182, 169, 171, 579, 484, 485, 161, 250, 174, 175, 373)
        scale = 627 <= num <= 741 and num not in ()
        for i, v in enumerate(vals):
            if scale and surg_days:
                # assessments about every four weeks after surgery; a second value means a later assessment
                slots = max(1, surg_days // 28)
                when = max(1, surg_days - 28 * min(slots, (slots - len(vals) + 1 + i)))
                if i == len(vals) - 1:
                    when = min(when, last_visit + 0)
                if p == demo:  # his last questionnaire was at week 8, so the next one falls due in the demo
                    when = surg_days - 56 + 28 * (len(vals) - 1 - i)
            elif grp_surg and surg_days:
                when = surg_days - (0 if i == 0 else 7)
                if num in (484, 485) and len(vals) > 1 and i == 0:
                    when = since_dx  # biopsy grade before the surgical specimen
            elif f in NUM or num in (291, 292, 568, 87, 190, 215, 168):
                when = last_visit + (0 if i == len(vals) - 1 else 56 * (len(vals) - 1 - i))
            elif num in (2, 3, 4, 53, 55, 56, 144, 145, 397, 381, 488, 490, 570, 160, 602, 603) and start_drug:
                when = max(last_visit, start_drug - 120 * i)
            else:
                when = max(last_visit, since_dx - 30 * i)
            when = min(when, since_dx)  # nothing is recorded before the diagnosis
            rec = {"patient": p, "point": f, "value": v, "observed_at": d(max(0, when)),
                   "source": "量表" if scale else "化验单" if f in NUM and 270 <= num <= 499 else "口述" if num in (2, 3, 4, 488) else "病历"}
            if unit:
                rec["unit"] = unit
            records.append(rec)

# points the portrait does not have (clearly marked as invented)
for p in PIDS:
    records.append({"patient": p, "point": "x_age", "value": int(age[p]), "observed_at": timeline[p]["dx"], "source": "补充（虚构）"})
    if p == demo:
        for when, val in (("2026-07-18", 18.6), ("2026-08-20", 19.3), ("2026-10-04", 0.09), ("2026-11-13", 0.03)):
            records.append({"patient": p, "point": "x_tpsa", "value": val, "unit": "ng/mL", "observed_at": when, "source": "补充（虚构）"})
        records.append({"patient": p, "point": "x_testosterone", "value": 0.6, "unit": "nmol/L", "observed_at": "2026-11-13", "source": "补充（虚构）"})
        continue
    base = float(np.exp(rng.normal(2.6 + 2.2 * lat["stage"][p], 0.6)))  # total PSA at diagnosis, ng/mL
    t0 = (TODAY - dt.date.fromisoformat(timeline[p]["dx"])).days
    treated = p in SURG or p in DRUG
    for days in sorted({t0, max(1, t0 - 84), max(1, t0 - 168), max(1, t0 - 252), int(rng.integers(1, 28))}, reverse=True):
        since = t0 - days
        val = base * (math.exp(-since / 40.0) if treated else 1 + since / 900.0) + (0.008 if p in SURG else 0.05) * (1 + rng.random())
        records.append({"patient": p, "point": "x_tpsa", "value": round(float(val), 3), "unit": "ng/mL", "observed_at": d(days), "source": "补充（虚构）"})
    if p in LHRH:
        records.append({"patient": p, "point": "x_testosterone", "value": round(float(rng.uniform(0.2, 1.4)), 2), "unit": "nmol/L",
                        "observed_at": d(int(rng.integers(1, 60))), "source": "补充（虚构）"})

# ============================================================================================ recompute
def recompute(recs):
    by = {}
    for r in recs:
        if r["point"].startswith("x_"):
            continue
        by.setdefault(r["point"], {}).setdefault(r["patient"], []).append(r)
    dist, nums = [], []
    for d0 in portrait["distributions"]:
        per = by.get(d0["field"], {})
        counts = {}
        for pid, rs in per.items():
            for v in {r["value"] for r in rs}:
                counts[v] = counts.get(v, 0) + 1
        dist.append({"field": d0["field"], "name": d0["name"], "fieldCount": len(per), "multiple": d0["multiple"],
                     "items": [{"value": v, "count": c} for v, c in sorted(counts.items(), key=lambda kv: -kv[1])]})
    for s0 in portrait["numericStats"]:
        per = by.get(s0["field"], {})
        latest = [max(rs, key=lambda r: r["observed_at"])["value"] for rs in per.values()]
        dec = decimals_of(s0)
        m, s, md = stats(latest) if latest else (None, None, None)
        nums.append({"field": s0["field"], "name": s0["name"], "fieldCount": len(latest), "unit": s0["unit"],
                     "mean": round(m, dec) if m is not None else None, "sd": round(s, dec) if s is not None else None,
                     "median": round(md, dec) if md is not None else None})
    return {"updatedAt": portrait["updatedAt"], "totalPatients": len({r["patient"] for r in recs}), "distributions": dist, "numericStats": nums}


new = recompute(records)
cat_ok, cat_bad, num_ok, num_bad = 0, [], 0, []
for a, b in zip(portrait["distributions"], new["distributions"]):
    same = a["fieldCount"] == b["fieldCount"] and {i["value"]: i["count"] for i in a["items"]} == {i["value"]: i["count"] for i in b["items"]}
    cat_ok += same
    if not same:
        diff = {v: (c, {i["value"]: i["count"] for i in b["items"]}.get(v, 0)) for v, c in {i["value"]: i["count"] for i in a["items"]}.items()
                if {i["value"]: i["count"] for i in b["items"]}.get(v, 0) != c}
        cat_bad.append((a["field"], a["name"], a["fieldCount"], b["fieldCount"], diff))
for a, b in zip(portrait["numericStats"], new["numericStats"]):
    dec = decimals_of(a)
    same = a["fieldCount"] == b["fieldCount"] and all(
        (a[k] is None and (b[k] is None or a["fieldCount"] == 1)) or (a[k] is not None and b[k] is not None and round(a[k], dec) == round(b[k], dec))
        for k in ("mean", "sd", "median"))
    num_ok += same
    if not same:
        num_bad.append((a["field"], a["name"], {k: (a[k], b[k]) for k in ("fieldCount", "mean", "sd", "median") if a[k] != b[k]}))

# ============================================================================================ demo patient dates
for r in records:
    if r["patient"] == demo and r["point"] == "x_age":
        r["value"] = 68
# his dates are fixed so that 2026-11-17 is day 86 after surgery and the second depot injection is due on 2026-11-19
shift = {"surgery": "2026-08-23", "drug_start": "2026-08-27", "dx": "2026-07-20"}
timeline[demo].update(shift)
for r in records:
    if r["patient"] == demo and r["observed_at"] < "2026-07-20":
        r["observed_at"] = "2026-07-20" if not r["point"].startswith("x_tpsa") else r["observed_at"]

# ============================================================================================ write out
patients = []
for p in PIDS:
    patients.append({"id": p, "sex": "男", "age": int(age[p]), "timeline": timeline[p],
                     "groups": {"surgery": p in SURG, "metastatic": p in META, "on_drug": p in DRUG, "continence_cohort": p in CONT},
                     "facts": [r for r in records if r["patient"] == p]})
json.dump({"note": "Fabricated cohort calibrated to the portrait sample; no real patient data.", "generated_for": portrait["updatedAt"],
           "conventions": {"choice": "a patient counts under every option ever recorded", "numeric": "latest value per patient, sample sd"},
           "patients": patients}, open(os.path.join(OUT, "cohort.json"), "w", encoding="utf-8"), ensure_ascii=False)
json.dump(new, open(os.path.join(OUT, "portrait.recomputed.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
dp = next(x for x in patients if x["id"] == demo)
json.dump({"id": demo, "alias": "周叔", "age": 68, "timeline": timeline[demo],
           "summary": {f: facts[demo][f] for f in sorted(facts[demo], key=lambda k: int(k.split("_")[1]))}},
          open(os.path.join(OUT, "demo-patient.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)

lines = ["# Calibration report", "", f"Source portrait: {os.path.basename(SRC)} ({portrait['updatedAt']}, {N} patients)", "",
         f"- patients: {len(patients)}; dated facts: {len(records)} (of which invented extra points: {sum(r['point'].startswith('x_') for r in records)})",
         f"- choice points reproduced exactly: {cat_ok} of {len(portrait['distributions'])}",
         f"- numeric points reproduced exactly (after rounding as in the portrait): {num_ok} of {len(portrait['numericStats'])}",
         f"- demo patient: {demo}", ""]
if cat_bad:
    lines += ["## Choice points that differ", ""] + [f"- {f} {n}: filled {a} vs {b}; options (portrait, synthetic): {dff}" for f, n, a, b, dff in cat_bad] + [""]
if num_bad:
    lines += ["## Numeric points that differ (portrait, synthetic)", ""] + [f"- {f} {n}: {dff}" for f, n, dff in num_bad] + [""]
lines += ["## Notes from the generator", ""] + [f"- {w}" for w in warnings] + ["", "## Shaping the protagonist (trades that could not be made)", ""] + [f"- {w}" for w in shape_notes]
open(os.path.join(OUT, "calibration-report.md"), "w", encoding="utf-8").write("\n".join(lines) + "\n")
print("\n".join(lines[:9]))
print("choice mismatches:", len(cat_bad), "| numeric mismatches:", len(num_bad), "| generator notes:", len(warnings))

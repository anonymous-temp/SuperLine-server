"""The seven motions for any patient, generated from his disease spec, his ledger and the cohort.

Nothing here names a patient or a disease: the words come from the spec, the numbers from the model."""
import numpy as np

from superline import clock, config, wm
from . import layout

TIME_MACHINE_WEEKS = 12
NEW_FACT_WEEK = 8


def _time_machine(state, seed):
    """Run the population forward on copies with the same transitions the engine uses; nothing is written."""
    a = state.arrays
    rng = np.random.default_rng([seed, 31])
    work = {key: a[key].copy() for key in ("level", "dstate", "tx_day", "disease", "surgery_day", "live")}
    day = clock.today().toordinal()
    frames = []
    for week in range(1, TIME_MACHINE_WEEKS + 1):
        before = layout.groups(work, "disease")
        for spec in wm.specs.specs():
            member = (work["disease"] == spec.code) & ~work["live"]
            if spec.kind == "log_decay":
                idx = np.flatnonzero(member & (work["level"] >= 0) & (work["surgery_day"] > 0))
                work["level"][idx] = wm.transition(spec).step(work["level"][idx], a["k_recovery"][idx],
                                                               a["adherence"][idx], rng)
            else:
                idx = np.flatnonzero(member & (work[spec.state_field] >= 0) & (work["tx_day"] > 0))
                weeks_on = (day + 7 * week - work["tx_day"][idx]) / 7
                work[spec.state_field][idx] = wm.population_step(spec, work[spec.state_field][idx], weeks_on, rng)
        after = layout.groups(work, "disease")
        moved = before != after
        pairs, counts = np.unique(np.stack((before[moved], after[moved])), axis=1, return_counts=True)
        frames.append({
            "week": week,
            "groups": np.bincount(after, minlength=len(layout.MODES["disease"])).tolist(),
            "group_flows": [[int(f), int(t), int(n)] for (f, t), n in zip(pairs.T, counts)],
        })
    return frames


def _new_fact(spec, patient):
    """A next report the model itself finds plausible: the 90th percentile of its own forecast a few weeks out."""
    point = spec.outcome["points"][0]
    forecast = wm.predict({"patient": patient, "weeks": NEW_FACT_WEEK, "n": 1000})
    value = forecast["quantiles"]["p90"][NEW_FACT_WEEK]
    if value is None:
        return None
    return {"point": point, "value": round(float(value), 1), "observed_at": wm.model_time(patient).date().isoformat()}


def build(state, patient):
    spec = wm.disease_of(patient)
    if spec is None:
        return None
    current = wm.state({"patient": patient})
    words = spec.public
    short = words["short"]["zh"]
    level = current.get("level")
    here = words["states"][level]["zh"] if level is not None and level < len(words["states"]) else None
    total = state.n + len(state.placed)
    group = layout.patient_groups(state, patient)["disease"]
    forks = spec.forks()[:2]
    fact = _new_fact(spec, patient)
    outcome = words["outcome"]
    steps = [
        {"caption": f"{total:,} 位患者 · 按病种与病情聚团", "hold": 2600, "view": "overview"},
        {"caption": f"时间机 · 全人群按转移概率前进 {TIME_MACHINE_WEEKS} 周", "hold": 5200,
         "frames": _time_machine(state, config.CONFIG.seed), "frame_ms": 380},
        {"caption": f"飞入{short} · {here}" if here else f"飞入{short}", "action": "patient", "hold": 2400},
        {"caption": "推演 · 1,000 条可能的未来按周长出", "action": "forecast", "hold": 3600},
    ]
    for index, fork in enumerate(forks):
        steps.append({"caption": f"同一出发点 · {fork['zh']}", "action": "fork", "fork": index, "hold": 3400})
    if fact is not None:
        steps.append({"caption": f"新报告 · {outcome['zh']} {fact['value']:g} {outcome.get('unit', '')}".rstrip(),
                      "action": "fact", "fact": fact, "hold": 4200})
    steps.extend([
        {"caption": "同伴 · 情况最相近的人亮起", "action": "peers", "hold": 3400},
        {"caption": "个人轨道 · 医生、用药、预约、试验", "action": "orbit", "hold": 3800},
        {"caption": "回到全景", "action": "overview", "hold": 2400},
    ])
    return {"patient": patient, "disease": words, "grouping": "disease", "group": group, "forks": forks,
            "fact": fact, "steps": steps}

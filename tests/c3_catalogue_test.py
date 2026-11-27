"""C3: trials.json validity, derivation sources, the five hand-checked trials, prescreen tiers, summary."""
import json
import re
import time
from pathlib import Path

import jsonschema
import pytest

from superline import bus, clock
from superline.integrations import trials_catalogue as cat
from tests.c3_support import ROOT, ZHOU, patch_ledger

CTGOV = json.loads((ROOT / "data/trials.ctgov.json").read_text(encoding="utf-8"))
RAW = {r["registrationNo"]: r for r in json.loads((ROOT / "data/trials.raw.json").read_text(encoding="utf-8"))}
EVENT_SCHEMA = json.loads((ROOT / "contracts/schemas/event.schema.json").read_text(encoding="utf-8"))


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.replace("\\", "")).strip()


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    clock.init("2026-11-18T08:00:00+08:00")
    patch_ledger(monkeypatch)
    bus.reset()


def test_catalogue_loads_and_is_valid():
    doc = cat.load()
    ts = doc["trials"]
    assert 10 <= len(ts) <= 20
    assert not [t for t in ts if t["trial_id"].startswith("SLT-")], "enough real trials fit: no synthetic ones"
    assert cat.validate(doc) == []
    assert sum(1 for t in ts if t["registry"] == "clinicaltrials.gov") >= 7
    for t in ts:
        assert t["url"].startswith("https://")
        assert t["criteria_source"] == ("title_only" if t["registry"] == "chictr" else "eligibility_text")


def test_every_derivation_sentence_occurs_in_its_source_record():
    for t in cat.all_trials():
        items = t["checks"] + t["unresolved"]
        for c in items:
            src = norm(c["source"])
            if t["registry"] == "clinicaltrials.gov":
                p = CTGOV[t["trial_id"]]["protocolSection"]
                el = p["eligibilityModule"]
                if c["source_kind"] == "structured":
                    k, v = src.split(": ")
                    expect = {"sex": el.get("sex"), "minimumAge": el.get("minimumAge"), "maximumAge": el.get("maximumAge")}[k]
                    assert str(expect).upper() == v.upper(), (t["trial_id"], c["id"], src, expect)
                else:
                    assert src in norm(el["eligibilityCriteria"]), (t["trial_id"], c["id"], src)
            else:
                r = RAW[t["trial_id"]]
                assert src in norm(r["title"] + " " + " ".join(r["conditions"])), (t["trial_id"], c["id"], src)


def test_criteria_only_use_kernel_fields_and_match_their_checks():
    for t in cat.all_trials():
        merged = {"condition": "prostate_cancer"}
        for c in t["checks"]:
            merged.update(c.get("kernel") or {})
        assert merged == t["criteria"], t["trial_id"]


def test_title_only_trials_never_become_eligible():
    res = cat.prescreen_patient(ZHOU)
    for r in res["trials"]:
        if r["criteria_source"] == "title_only":
            assert r["status"] != "eligible" and "向研究团队索取完整的入选和排除标准" in [u["needs_zh"] for u in r["unknown"]]


# ---- the five hand-checked trials: expected criteria written out from the eligibility text, field by field

HAND_CHECKED = {
    # "ECOG score:0-1" / "4-6weeks after prostatectomy" (0.9-1.4 months) / "cT1-cT2, N0, M0" / maximumAge 75
    "NCT04972669": {"condition": "prostate_cancer", "age_max": 75, "ecog_max": 1, "prior_prostatectomy": True,
                    "months_since_surgery_min": 0.9, "months_since_surgery_max": 1.4, "metastatic": False},
    # "Men with metastatic prostate adenocarcinoma" / "Currently taking androgen deprivation therapy" / "ECOG ... <=1" / minimumAge 18
    "NCT06165302": {"condition": "prostate_cancer", "age_min": 18, "metastatic": True, "on_adt": True, "ecog_max": 1},
    # exclusion "Receiving androgen deprivation or other systemic therapy" -> on_adt False; "ECOG performance status of 0-1."
    "NCT07222436": {"condition": "prostate_cancer", "age_min": 18, "ecog_max": 1, "on_adt": False},
    # "aged 18-85" / "1 to 10 metastatic lesions" / ECOG 0-2 / exclusion "...radical prostatectomy" -> prior_prostatectomy False
    "NCT07015138": {"condition": "prostate_cancer", "age_min": 18, "age_max": 85, "metastatic": True, "ecog_max": 2, "prior_prostatectomy": False},
    # title "瑞维鲁胺治疗前列腺癌的多中心真实世界研究" -> regimen_any only (title_only)
    "ChiCTR2500102249": {"condition": "prostate_cancer", "regimen_any": ["瑞维鲁胺"]},
}


@pytest.mark.parametrize("tid", sorted(HAND_CHECKED))
def test_hand_checked_derivations(tid):
    assert cat.get(tid)["criteria"] == HAND_CHECKED[tid]


# ---- patient prescreen

def test_zhou_attributes_from_ledger():
    a = cat.patient_attributes(ZHOU)
    assert (a["age"], a["ecog"], a["stage"], a["metastatic"]) == (68, 1, "III", False)
    assert a["prior_prostatectomy"] and a["surgery_date"] == "2026-08-23" and 2.8 < a["months_since_surgery"] < 2.9
    assert a["on_adt"] and a["neoadjuvant_adt"] is False and a["adt_start"] == "2026-08-27"
    assert a["psa_latest"] == 0.03 and a["diabetes"] is False and a["comorbidities"] == ["原发性高血压"]
    assert a["pads_per_day"] == 2 and a["incontinence"] is True and a["urgency_incontinence"] is False


def test_prescreen_patient_statuses_and_reasons():
    res = cat.prescreen_patient(ZHOU)
    by = {r["trial_id"]: r for r in res["trials"]}
    assert res["counts"]["ineligible"] + res["counts"]["uncertain"] + res["counts"]["eligible"] == len(by)
    # timing window of the electro-acupuncture trial excludes him, and says why
    e = by["NCT04972669"]
    assert e["status"] == "ineligible" and [b["id"] for b in e["blocking"]] == ["window"]
    assert {c["id"] for c in e["passed"]} >= {"ecog", "surgery", "m0", "psa", "incont", "neoadj"}
    # metastatic-only trial
    assert by["NCT06165302"]["status"] == "ineligible"
    # rezvilutamide real-world study: he takes it -> not blocked, but title-only -> uncertain
    assert by["ChiCTR2500102249"]["status"] == "uncertain"
    # unknown items name the extra test
    assert any("T 分期" in n for n in by["NCT04972669"]["needs"])
    assert by["NCT06355336"]["status"] == "uncertain" and "居住地" in by["NCT06355336"]["needs"]
    # ordering: uncertain before ineligible, China sites first
    order = [r["status"] for r in res["trials"]]
    assert order == sorted(order, key={"eligible": 0, "uncertain": 1, "ineligible": 2}.get)
    first_unc = [r for r in res["trials"] if r["status"] == "uncertain"]
    assert first_unc[0]["trial"]["access"] == "china"


def test_unknown_value_is_uncertain_not_eligible(monkeypatch):
    facts = [f for f in patch_ledger(monkeypatch) if f["point"] != "point_158"]      # no ECOG on record
    patch_ledger(monkeypatch, facts)
    by = {r["trial_id"]: r for r in cat.prescreen_patient(ZHOU)["trials"]}
    r = by["NCT07426861"]                                                              # no free-text items; only surgery blocks
    assert r["status"] == "ineligible"
    t = cat.get("NCT06165302")
    out = cat.prescreen_one(t, cat.patient_attributes(ZHOU))
    ecog = next(c for c in out["checks"] if c["id"] == "ecog")
    assert ecog["result"] == "unknown" and "ECOG" in ecog["needs_zh"]


def test_patient_without_surgery_is_not_blocked_by_surgery_window():
    t = cat.get("NCT06511141")
    attrs = {"sex": "男", "age": 70.0, "prior_prostatectomy": False, "months_since_surgery": None, "urgency_incontinence": True}
    out = cat.prescreen_one(t, attrs)
    assert not out["blocking"] and out["status"] == "uncertain"


# ---- population tier

def test_prescreen_population_calls_kernel_and_publishes_event(monkeypatch):
    from superline import population
    seen = {}

    def fake(criteria):
        seen["criteria"] = criteria
        return {"eligible": 1234, "uncertain": 5678, "patients_sample": ["P000043"], "unknown_fields": {"ecog_max": 40}, "ms": 12.5}
    monkeypatch.setattr(population, "prescreen", fake)
    res = cat.prescreen_population("NCT04972669")
    assert seen["criteria"] == cat.get("NCT04972669")["criteria"] and res["eligible"] == 1234
    ev = bus.recent(1)[0]
    assert ev["kind"] == "trial.prescreen" and ev["data"] == {"trial_id": "NCT04972669", "eligible": 1234}
    jsonschema.validate(ev, EVENT_SCHEMA)
    # contract schema for the kernel answer
    jsonschema.validate({k: res[k] for k in ("eligible", "uncertain", "patients_sample", "unknown_fields", "ms")},
                        json.loads((ROOT / "contracts/schemas/prescreen.schema.json").read_text(encoding="utf-8")))


def test_prescreen_population_call_path_is_fast_with_a_stub(monkeypatch):
    from superline import population
    monkeypatch.setattr(population, "prescreen", lambda c: {"eligible": 1, "uncertain": 0, "patients_sample": [], "unknown_fields": {}, "ms": 1})
    t0 = time.perf_counter()
    for t in cat.all_trials():
        cat.prescreen_population(t["trial_id"])
    assert time.perf_counter() - t0 < 5


def test_prescreen_population_unknown_trial():
    with pytest.raises(KeyError):
        cat.prescreen_population("NCT00000000")


# ---- summary sent to the platform

def test_patient_summary_has_the_facts_and_no_name():
    s = cat.patient_summary(ZHOU)
    assert len(s) <= 2000
    for bad in ("周叔", "周建国", "P000043", "P043"):
        assert bad not in s
    for need in ("68 岁", "前列腺癌", "III", "2026-08-23", "瑞维鲁胺", "曲普瑞林", "0.03", "原发性高血压"):
        assert need in s, need
    assert "ECOG 体力状态 1" not in s and "按未知处理" in s


def test_summary_is_capped(monkeypatch):
    facts = patch_ledger(monkeypatch)
    facts += [{"id": 9000 + i, "patient": ZHOU, "point": "x_tpsa", "value": 0.03, "observed_at": f"2026-11-{(i % 17) + 1:02d}", "source_kind": "x"} for i in range(400)]
    patch_ledger(monkeypatch, facts)
    assert len(cat.patient_summary(ZHOU)) <= 2000


def test_consent_summary_mentions_notice_and_no_name():
    c = cat.consent_summary("NCT04972669")
    assert c["trial_id"] == "NCT04972669" and cat.NOTICE not in c["what_happens"] and "不带名字" in c["what_happens"]

#!/usr/bin/env python3
"""Build data/trials.json from the fetched registry data (data/trials.raw.json, data/trials.ctgov.json).

The structured criteria are derived by hand from the eligibility text; every derived check carries the
sentence it came from (`source`), and tests/c3_catalogue_test.py verifies that each sentence really occurs
in the source record. Re-running the script rewrites data/trials.json deterministically.

Check fields: id, kind (inclusion|exclusion), attr (patient attribute, see
superline/integrations/trials_catalogue.py ATTRS), op (eq|ge|le|between|contains), value, source, source_kind
(text|structured|title), text_zh, needs_zh (what would settle it), kernel (the prescreen-kernel field(s) this
check maps to, or null), inferred (true when the criterion is our reading, not a literal statement).
`unresolved` items have no patient attribute: they always stay "uncertain" until a doctor answers them.
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"


def chk(id, kind, attr, op, value, source, text_zh, needs_zh=None, kernel=None, source_kind="text", inferred=False):
    return {"id": id, "kind": kind, "attr": attr, "op": op, "value": value, "source": source, "source_kind": source_kind,
            "text_zh": text_zh, "needs_zh": needs_zh, "kernel": kernel, "inferred": inferred}


def unres(id, kind, source, text_zh, needs_zh, source_kind="text"):
    return {"id": id, "kind": kind, "source": source, "source_kind": source_kind, "text_zh": text_zh, "needs_zh": needs_zh}


MALE = lambda sk="structured": chk("sex", "inclusion", "sex", "eq", "男", "sex: MALE", "男性", None, None, "structured")
AGE_MIN = lambda n: chk("age_min", "inclusion", "age", "ge", n, f"minimumAge: {n} Years", f"年龄 ≥ {n} 岁", None, {"age_min": n}, "structured")
AGE_MAX = lambda n: chk("age_max", "inclusion", "age", "le", n, f"maximumAge: {n} Years", f"年龄 ≤ {n} 岁", None, {"age_max": n}, "structured")

CT = {
    "NCT04972669": dict(
        title_zh="电针治疗前列腺癌术后尿失禁", relevance=0.95, access="china",
        what_zh="用电针刺激改善前列腺癌根治术后早期的漏尿，研究医生会对比治疗前后的漏尿情况。",
        checks=[
            MALE(), AGE_MAX(75),
            chk("ecog", "inclusion", "ecog", "le", 1, "ECOG score:0-1", "ECOG 体力状态 0–1 分", "门诊医生评估的 ECOG 体力状态评分", {"ecog_max": 1}),
            chk("surgery", "inclusion", "prior_prostatectomy", "eq", True, "4-6weeks after prostatectomy", "已做前列腺切除术", "手术记录", {"prior_prostatectomy": True}),
            chk("window", "inclusion", "months_since_surgery", "between", [0.9, 1.4], "4-6weeks after prostatectomy", "术后 4–6 周内入组", "手术日期", {"months_since_surgery_min": 0.9, "months_since_surgery_max": 1.4}),
            chk("m0", "inclusion", "metastatic", "eq", False, "localized prostate cancer (stage: cT1-cT2, N0, M0)", "局限性前列腺癌，无转移", "影像分期报告", {"metastatic": False}),
            chk("psa", "inclusion", "psa_latest", "le", 0.2, "postprostatectomy prostate specific antigen (PSA) test below cured level",
                "术后 PSA 低于治愈水平（我们取 0.2 ng/mL 为界，这是对原文的解读）", "术后复查的 PSA", None, inferred=True),
            chk("incont", "inclusion", "incontinence", "eq", True, "incontinence one month after surgery", "术后一个月仍漏尿", "排尿日记或尿垫使用记录"),
            chk("neoadj", "exclusion", "neoadjuvant_adt", "eq", True, "history of neoadjuvant hormonal therapy", "术前做过内分泌治疗", "用药起始日期与手术日期", None),
        ],
        unresolved=[
            unres("ct12", "inclusion", "localized prostate cancer (stage: cT1-cT2, N0, M0)", "临床分期为 cT1–cT2、N0", "术前影像和穿刺报告里的临床 T 分期"),
            unres("turp", "exclusion", "history of transurethral resection of the prostate (TUPR)", "做过经尿道前列腺电切", "既往手术史"),
            unres("pelvis", "exclusion", "history of operation on pelvis", "做过盆腔手术", "既往手术史"),
            unres("pre_incont", "exclusion", "history of incontinence before prostatectomy", "手术前就有尿失禁", "术前排尿情况"),
        ]),
    "NCT06511141": dict(
        title_zh="骶神经调控治疗男性膀胱过度活动", relevance=0.45, access="overseas",
        what_zh="对尿急、尿频明显的男性，植入骶神经调控装置并随访一年，记录排尿日记和问卷。",
        checks=[
            MALE(), AGE_MIN(18),
            chk("urge", "inclusion", "urgency_incontinence", "eq", True, "Primary diagnosis of OAB (urinary urgency incontinence (UUI) or urinary frequency (UF)).",
                "主要诊断为膀胱过度活动（急迫性漏尿或尿频）", "排尿日记，是否以尿急、急迫性漏尿为主（他的漏尿多在咳嗽、活动时，更像压力性）"),
            chk("recent", "exclusion", "months_since_surgery", "le", 6, "Recent prostate therapy or procedure within the last 6 months at the time of enrollment",
                "6 个月内做过前列腺治疗或手术", "手术日期", None),
        ],
        unresolved=[
            unres("neuro", "exclusion", "Any neurological condition that could interfere with normal bladder function, including stroke, epilepsy, multiple sclerosis, Parkinson's disease, clinically significant peripheral neuropathy, or spinal cord injury (e.g., paraplegia)", "有影响膀胱功能的神经系统疾病", "既往病史"),
            unres("snm", "exclusion", "Previously implanted with a sacral neuromodulation device, including inactive SNM devices", "已植入过骶神经调控装置", "既往手术史"),
            unres("dm", "exclusion", "Uncontrolled diabetes", "糖尿病未控制", "空腹血糖、糖化血红蛋白"),
        ]),
    "NCT07096596": dict(
        title_zh="前列腺癌患者的生活体验线上问卷", relevance=0.3, access="overseas",
        what_zh="填写一份线上问卷，讲讲带着前列腺癌生活的体验和困难，不涉及用药或治疗。",
        checks=[MALE(), AGE_MIN(18),
                chk("dx", "inclusion", "has_prostate_cancer", "eq", True, "Diagnosed with prostate cancer at any stage (localized, locally advanced, metastatic, or recurrent).",
                    "确诊前列腺癌（任何分期）", "病理报告")],
        unresolved=[
            unres("survey", "inclusion", "Willing and able to complete the online survey in the available languages. Access to the internet and a device to complete the survey.", "愿意并能用可选的语言完成线上问卷，有上网设备", "问卷提供哪些语言，他是否愿意填"),
        ]),
    "NCT06165302": dict(
        title_zh="转移性前列腺癌患者的运动干预", relevance=0.4, access="overseas",
        what_zh="接受内分泌治疗的转移性前列腺癌患者做 12 周的运动干预，监测运动对病情指标的影响。",
        checks=[
            MALE(), AGE_MIN(18),
            chk("met", "inclusion", "metastatic", "eq", True, "Men with metastatic prostate adenocarcinoma", "转移性前列腺腺癌", "影像分期报告", {"metastatic": True}),
            chk("adt", "inclusion", "on_adt", "eq", True, "Currently taking androgen deprivation therapy alone or with an oral androgen axis inhibitor", "正在接受雄激素剥夺治疗", "当前用药", {"on_adt": True}),
            chk("adt3", "inclusion", "adt_months", "ge", 3, "have been on treatment for at least 3 months", "已治疗至少 3 个月", "内分泌治疗起始日期"),
            chk("psa", "inclusion", "psa_latest", "ge", 1, "Elevated (PSA \\>= 1ng/mL) or rising PSA", "PSA ≥ 1 ng/mL 或持续升高", "最近两次 PSA 化验"),
            chk("ecog", "inclusion", "ecog", "le", 1, "Eastern Cooperative Oncology Group (ECOG) performance status \\<=1", "ECOG 体力状态 ≤ 1", "门诊医生评估的 ECOG 评分", {"ecog_max": 1}),
        ],
        unresolved=[
            unres("ctc", "inclusion", "CTC + at screening", "筛查时循环肿瘤细胞阳性", "循环肿瘤细胞检测"),
            unres("pain", "exclusion", "Moderate to severe bone pain, including pain requiring the use of narcotics for prostate cancer related pain, or pain that limits any activities of daily living", "中重度骨痛", "疼痛评估"),
        ]),
    "NCT07222436": dict(
        title_zh="高危局限性前列腺癌的循环肿瘤 DNA 研究", relevance=0.25, access="overseas",
        what_zh="用抽血检测循环肿瘤 DNA，观察高危前列腺癌手术前后的肿瘤信号。需要定期抽血并提供手术组织。",
        checks=[
            MALE(), AGE_MIN(18),
            chk("ecog", "inclusion", "ecog", "le", 1, "ECOG performance status of 0-1.", "ECOG 体力状态 0–1", "门诊医生评估的 ECOG 评分", {"ecog_max": 1}),
            chk("adt", "exclusion", "on_adt", "eq", True, "Receiving androgen deprivation or other systemic therapy for prostate cancer.", "正在接受雄激素剥夺或其他全身治疗", "当前用药", {"on_adt": False}),
        ],
        unresolved=[
            unres("cohort", "inclusion", "Primary Cohort: High-risk localized prostate adenocarcinoma defined as one or more of the following:", "属于高危局限性（术前）队列，或探索队列（生化复发等）", "术前分期、Gleason 分级、PSA；术后是否生化复发"),
        ]),
    "NCT06355336": dict(
        title_zh="真实世界前列腺癌登记", relevance=0.2, access="overseas",
        what_zh="登记前列腺癌的诊断、治疗和结局，由患者报告相关信息。仅限美国俄亥俄、肯塔基、印第安纳州居民。",
        checks=[
            AGE_MIN(18),
            chk("dx_date", "inclusion", "dx_date", "ge", "2023-01-01", "Diagnosis since January 1st, 2023", "2023 年 1 月 1 日之后确诊", "确诊日期"),
        ],
        unresolved=[
            unres("resident", "inclusion", "Resident of Ohio, Kentucky or Indiana", "居住在美国俄亥俄、肯塔基或印第安纳州", "居住地"),
            unres("other_ca", "exclusion", "Having diagnosis of other cancer except squamous cell cancer of the skin", "有其他恶性肿瘤", "既往肿瘤史"),
        ]),
    "NCT07015138": dict(
        title_zh="寡转移前列腺癌的综合放疗与原发灶放疗对比", relevance=0.3, access="china",
        what_zh="寡转移前列腺癌患者随机接受全部病灶放疗或仅原发灶放疗，对比效果。",
        checks=[
            MALE(),
            chk("age", "inclusion", "age", "between", [18, 85], "Male patients aged 18-85 years.", "年龄 18–85 岁", None, {"age_min": 18, "age_max": 85}),
            chk("met", "inclusion", "metastatic", "eq", True, "demonstrating the presence of 1 to 10 metastatic lesions", "PSMA PET 显示 1–10 处转移病灶", "PSMA PET 报告", {"metastatic": True}),
            chk("adt12", "inclusion", "adt_months", "le", 12, "Prior androgen deprivation therapy (ADT) is permitted if the total duration was ≤ 12 months before enrollment.", "既往内分泌治疗不超过 12 个月", "内分泌治疗起始日期"),
            chk("ecog", "inclusion", "ecog", "le", 2, "Eastern Cooperative Oncology Group (ECOG) score 0-2.", "ECOG 体力状态 0–2", "门诊医生评估的 ECOG 评分", {"ecog_max": 2}),
            chk("rp", "exclusion", "prior_prostatectomy", "eq", True, "The primary focus has received external radiation therapy, brachytherapy, and radical prostatectomy.", "原发灶已做过放疗、近距离放疗或根治术", "手术记录", {"prior_prostatectomy": False}),
        ],
        unresolved=[
            unres("crpc", "exclusion", "Metastatic castration-resistant prostate cancer (mCRPC) phase (EAU Guidelines\\*).", "已进入转移性去势抵抗阶段", "睾酮和 PSA 变化"),
        ]),
    "NCT06575257": dict(
        title_zh="高危前列腺癌术前新辅助内分泌治疗加达罗他胺", relevance=0.25, access="china",
        what_zh="根治术前先用内分泌治疗，加或不加达罗他胺，之后手术，对比术前降期效果。",
        checks=[
            MALE(),
            chk("age", "inclusion", "age", "between", [18, 75], "Patients must be ≥ 18 and ≤75 years of age.", "年龄 18–75 岁", None, {"age_min": 18, "age_max": 75}),
            chk("ecog", "inclusion", "ecog", "le", 1, "Eastern Cooperative Oncology Group (ECOG) Performance Status score ≤1.", "ECOG 体力状态 ≤ 1", "门诊医生评估的 ECOG 评分", {"ecog_max": 1}),
            chk("pre_rp", "inclusion", "prior_prostatectomy", "eq", False, "must be eligible for radical prostatectomy", "尚未手术、适合做根治术", "手术记录", {"prior_prostatectomy": False}, inferred=True),
            chk("adt", "exclusion", "on_adt", "eq", True, "Prior androgen deprivation therapy (medical or surgical) or focal treatment of prostate cancer or prostate cancer radiotherapy or prostate cancer chemotherapy.", "既往做过内分泌治疗、局部治疗、放疗或化疗", "既往治疗史", {"on_adt": False}),
            chk("mets", "exclusion", "metastatic", "eq", True, "clinical or radiological evidence of regional or extra-regional lymph node metastases or bone metastases or visceral metastases.", "有淋巴结、骨或内脏转移", "影像分期报告", {"metastatic": False}),
        ],
        unresolved=[
            unres("highrisk", "inclusion", "multi-parameter MRI or PSMA PET / CT shows clinical staging of primary tumor ≥ cT2c or cN+or locally advanced, 2. Gleason score of primary tumor ≥ 8, 3. prostate specific antigen (PSA) ≥20 ng/ml.", "满足高危标准之一（临床 T 分期、Gleason 评分 ≥ 8 或 PSA ≥ 20）", "术前分期、Gleason 分级、PSA"),
        ]),
    "NCT07426861": dict(
        title_zh="术前护士宣教加直接转诊理疗，减少术后尿失禁", relevance=0.35, access="overseas",
        what_zh="根治术前的患者接受护士宣教并直接转诊盆底理疗，看能否减少术后漏尿。",
        checks=[
            MALE(), AGE_MIN(18),
            chk("pre_rp", "inclusion", "prior_prostatectomy", "eq", False, "Scheduled for radical prostatectomy (open, laparoscopic, or robotic-assisted)", "已排期但尚未做根治术", "手术记录", {"prior_prostatectomy": False}, inferred=True),
        ],
        unresolved=[]),
}

# ChiCTR records: the project pages refuse automated reads, so the criteria below come from the title and
# conditions only (criteria_source "title_only"); every trial also carries the unresolved item
# "full eligibility criteria not available".
CHICTR = {
    "ChiCTR2500099356": dict(
        title_zh="前列腺癌根治术后尿失禁预测模型研究（前瞻性队列）", relevance=0.6,
        what_zh="观察根治术后的患者，记录尿失禁恢复的过程，用来建立预测模型。",
        checks=[chk("post_rp", "inclusion", "prior_prostatectomy", "eq", True, "前列腺癌根治切除术后", "前列腺癌根治术后", "手术记录", {"prior_prostatectomy": True}, "title")]),
    "ChiCTR2100042500": dict(
        title_zh="针刺治疗前列腺癌术后尿失禁（多中心随机对照）", relevance=0.7,
        what_zh="用针刺治疗术后尿失禁，与对照组对比漏尿改善。",
        checks=[chk("post_rp", "inclusion", "prior_prostatectomy", "eq", True, "前列腺癌术后尿失禁", "前列腺癌术后", "手术记录", {"prior_prostatectomy": True}, "title"),
                chk("incont", "inclusion", "incontinence", "eq", True, "前列腺癌术后尿失禁", "术后尿失禁", "排尿日记或尿垫使用记录", None, "title")]),
    "ChiCTR2500102249": dict(
        title_zh="瑞维鲁胺治疗前列腺癌的多中心真实世界研究", relevance=0.65,
        what_zh="观察使用瑞维鲁胺的前列腺癌患者的真实用药情况和结局，通常只需随访记录，不改变治疗。",
        checks=[chk("rezvi", "inclusion", "regimen", "contains", "瑞维鲁胺", "瑞维鲁胺治疗前列腺癌", "使用瑞维鲁胺治疗", "当前用药", {"regimen_any": ["瑞维鲁胺"]}, "title")]),
    "ChiCTR2500112223": dict(
        title_zh="家庭参与式护理对术后尿失禁患者盆底肌训练的影响", relevance=0.6,
        what_zh="让家人一起参与盆底肌训练的督促和记录，看能否让训练坚持得更好。",
        checks=[chk("post_rp", "inclusion", "prior_prostatectomy", "eq", True, "前列腺癌术后尿失禁患者", "前列腺癌术后", "手术记录", {"prior_prostatectomy": True}, "title"),
                chk("incont", "inclusion", "incontinence", "eq", True, "前列腺癌术后尿失禁患者", "术后尿失禁", "排尿日记或尿垫使用记录", None, "title")]),
    "ChiCTR2300068049": dict(
        title_zh="新型内分泌治疗对肾上腺皮质功能影响的观察研究", relevance=0.5,
        what_zh="观察使用新型内分泌药物的患者肾上腺皮质功能的变化，需要按研究安排抽血检查。",
        checks=[chk("endo", "inclusion", "on_adt", "eq", True, "前列腺癌新型内分泌治疗", "正在接受新型内分泌治疗", "当前用药", {"on_adt": True}, "title")]),
    "ChiCTR2600117793": dict(
        title_zh="基于行为改变轮的盆底康复教育（低健康素养患者）", relevance=0.45,
        what_zh="为健康知识较少的术后患者提供盆底康复教育，对比教育前后的恢复。",
        checks=[chk("post_rp", "inclusion", "prior_prostatectomy", "eq", True, "前列腺癌术后尿失禁", "前列腺癌术后", "手术记录", {"prior_prostatectomy": True}, "title")]),
}

PHASE = {"PHASE1": "I期", "PHASE2": "II期", "PHASE3": "III期", "NA": "不适用", "EARLY_PHASE1": "早期I期"}
STATUS = {"RECRUITING": ("recruiting", "招募中"), "NOT_YET_RECRUITING": ("not_yet_recruiting", "尚未开始招募"),
          "ACTIVE_NOT_RECRUITING": ("active", "进行中，不再招募")}
CH_STATUS = {"正在进行": ("recruiting", "进行中"), "尚未开始": ("not_yet_recruiting", "尚未开始")}


def kernel_of(checks):
    k = {"condition": "prostate_cancer"}
    for c in checks:
        if c.get("kernel"):
            k.update(c["kernel"])
    return k


def build():
    ct = json.loads((DATA / "trials.ctgov.json").read_text(encoding="utf-8"))
    raw = {r["registrationNo"]: r for r in json.loads((DATA / "trials.raw.json").read_text(encoding="utf-8"))}
    out = []
    for nct, spec in CT.items():
        p = ct[nct]["protocolSection"]
        ident, st, dsg = p["identificationModule"], p["statusModule"], p["designModule"]
        locs = p.get("contactsLocationsModule", {}).get("locations", [])
        status, status_zh = STATUS[st["overallStatus"]]
        phases = dsg.get("phases") or []
        sites = "; ".join(f"{l.get('facility', '')}（{l.get('city', '')}，{l.get('country', '')}）" for l in locs[:3])
        out.append({
            "trial_id": nct, "registry": "clinicaltrials.gov", "title": ident["briefTitle"], "title_zh": spec["title_zh"],
            "phase": "/".join(PHASE.get(x, x) for x in phases) if phases else "观察性研究", "status": status, "status_zh": status_zh,
            "url": f"https://clinicaltrials.gov/study/{nct}", "sponsor": ident.get("organization", {}).get("fullName", ""),
            "sites": sites or "未列出研究点", "access": spec["access"], "relevance": spec["relevance"],
            "what_happens_zh": spec["what_zh"], "criteria_source": "eligibility_text",
            "criteria": kernel_of(spec["checks"]), "checks": spec["checks"], "unresolved": spec["unresolved"],
        })
    for cid, spec in CHICTR.items():
        r = raw[cid]
        status, status_zh = CH_STATUS[r["status"]]
        unresolved = [unres("full_text", "inclusion", r["title"], "完整的入选和排除标准没有取到（注册页不允许自动读取）", "向研究团队索取完整的入选和排除标准", "title")]
        out.append({
            "trial_id": cid, "registry": "chictr", "title": r["title"], "title_zh": spec["title_zh"],
            "phase": r["phase"], "status": status, "status_zh": status_zh, "url": r["url"], "sponsor": r.get("primarySponsor", ""),
            "sites": f"申办方：{r.get('primarySponsor', '')}（研究点未在注册摘要中列出）", "access": "china", "relevance": spec["relevance"],
            "what_happens_zh": spec["what_zh"], "criteria_source": "title_only",
            "criteria": kernel_of(spec["checks"]), "checks": spec["checks"], "unresolved": unresolved,
        })
    doc = {"version": 1, "built": "2026-11-18", "trials": out}
    (DATA / "trials.json").write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return doc


if __name__ == "__main__":
    d = build()
    print(len(d["trials"]), "trials written")

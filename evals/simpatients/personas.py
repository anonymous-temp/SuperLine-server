"""Sample simulated patients from MatrAIx Persona 1M and write them as persona records.

The dataset (arXiv 2608.04205, Hugging Face `MatrAIx2026/MatrAIx_Persona_1M`) packs 1,290 categorical attributes per
person as 4-bit codes. Only its synthetic shards carry every attribute, and those are what this reads. A record is kept
when it could be one of SuperLine's users: East Asia, Mandarin, and either 45+ with a chronic condition (a patient) or
caring for an elder (a family carer). The sample is stratified so each cell of role x health literacy x comfort with
technology is filled equally; within a cell the draw is random under a fixed seed.

What the dataset does not hold (which illness, which treatment, where the person lives) comes from `scenarios.json`,
assigned by the same seed. Nothing here is read by the product.

    python3 -P personas.py DATA_DIR OUT.jsonl [--n 24] [--seed 20261203] [--shards persona-1m-0009.parquet,...]
"""
import argparse
import json
import random
from pathlib import Path

import pyarrow.parquet as pq

HERE = Path(__file__).resolve().parent

# Attributes handed to the simulator: who the person is, their health, how they use a phone, how they talk and decide.
ATTRIBUTES = [
    "age_bracket", "gender_identity", "urbanicity", "socioeconomic_band", "register", "demo_marital_status",
    "lstyle_household_size", "demo_employment_status",
    "health_general_health", "health_chronic_condition", "health_medication_use", "health_health_literacy",
    "health_vision", "health_hearing", "health_text_size_need", "health_caregiver_status", "health_mental_health",
    "health_stress_level", "health_pain_level", "health_cognitive_load_capacity", "health_insurance_status",
    "att_alternative_medicine", "dospert_health_safety_risk_tolerance",
    "tech_savviness", "pref_text_vs_call", "device_context",
    "cog_verbosity", "cog_formality", "cog_directness", "cog_patience", "cog_politeness", "cog_precision_of_language",
    "cog_use_of_jargon", "cog_emoji_use", "cog_question_asking", "cog_skepticism", "cog_emotional_expressiveness",
    "cog_numeracy_comfort", "pref_detail_brief_vs_full", "tone_expected", "peeve_unexplained_jargon",
    "peeve_condescension",
    "emotional_state", "time_pressure", "risk_tolerance", "decision_style", "need_for_closure",
    "economic_motivation", "big5_trust", "big5_anxiety",
]
# Behaviours a reader can see in chat messages; the adherence check asks whether the simulated person showed them.
DECLARED = ["cog_verbosity", "cog_politeness", "cog_use_of_jargon", "cog_emoji_use", "cog_patience"]

OLD = {"45-54", "55-64", "65-74", "75-84", "85+"}
CARER_AGE = {"25-34", "35-44", "45-54", "55-64"}
ILL = {"Managed", "Multiple", "Undiagnosed concerns"}
PLACES = {
    "Dense urban": ["郑州市区", "成都市区", "武汉市区", "沈阳市区"],
    "Suburban": ["西安长安区", "合肥肥西县城边上", "石家庄鹿泉区", "南昌新建区"],
    "Small town": ["河南信阳下面的县城", "四川南充下面的县城", "安徽阜阳下面的县城", "山东菏泽下面的县城"],
    "Rural": ["河南周口农村", "湖南邵阳农村", "甘肃定西农村", "广西玉林农村"],
    "Nomadic / remote": ["内蒙古锡林郭勒牧区", "青海海南州牧区"],
}
SURNAMES = "王李张刘陈杨黄赵吴周徐孙马朱胡郭何高林罗"


class Codebook:
    def __init__(self, data_dir):
        self.columns = json.loads((Path(data_dir) / "persona_codes.schema.json").read_text())["columns"]
        self.index = {c["id"]: i for i, c in enumerate(self.columns)}

    def value(self, attributes, nulls, field):
        i = self.index[field]
        if nulls is not None and (nulls[i // 8] >> (i % 8)) & 1:
            return None
        code = (attributes[i // 2] & 0x0F) if i % 2 == 0 else (attributes[i // 2] >> 4)
        values = self.columns[i]["values"]
        return values[code] if code < len(values) else None


def level(value, low):
    return "low" if value in low else "high"


def candidates(data_dir, shards, book):
    """Records that could be SuperLine users, with their stratum."""
    for shard in shards:
        table = pq.read_table(Path(data_dir) / shard, columns=["source", "source_row_index", "attributes", "null_bitmap"])
        for row in range(table.num_rows):
            if table["source"][row].as_py() != "synthetic":
                continue
            attributes, nulls = table["attributes"][row].as_py(), table["null_bitmap"][row].as_py()
            get = lambda field: book.value(attributes, nulls, field)  # noqa: E731
            if get("region") != "East Asia" or get("primary_language") != "Mandarin":
                continue
            age = get("age_bracket")
            patient = age in OLD and get("health_chronic_condition") in ILL
            carer = age in CARER_AGE and get("health_caregiver_status") in {"Elder caregiver", "Both"}
            if not (patient or carer):
                continue
            role = "carer" if carer and not patient else "patient" if patient and not carer else None
            person = {field: get(field) for field in ATTRIBUTES}
            yield {
                "source_row_index": table["source_row_index"][row].as_py(), "shard": shard, "both": role is None,
                "role": role, "literacy": level(person["health_health_literacy"], {"Low", "None"}),
                "tech": level(person["tech_savviness"], {"Reluctant", "Avoidant"}), "attributes": person,
            }


def scenario_for(person, role, scenarios, rng, used):
    """An illness that fits the patient (the person, or the parent a carer looks after); the least used one first."""
    if role == "carer":
        mid = {"25-34": 30, "35-44": 40, "45-54": 50, "55-64": 60}[person["age_bracket"]]
        gender, age = rng.choice(["Man", "Woman"]), max(66, mid + rng.choice([24, 26, 28, 31]))
    else:
        gender = person["gender_identity"]
        age = {"45-54": 50, "55-64": 60, "65-74": 70, "75-84": 79, "85+": 86}[person["age_bracket"]]
    fits = [s for s in scenarios if s["who"].get("gender", gender) == gender and age >= s["who"].get("min_age", 0)]
    fits = fits or scenarios
    fewest = min(used.get(s["id"], 0) for s in fits)
    pick = rng.choice([s for s in fits if used.get(s["id"], 0) == fewest])
    used[pick["id"]] = used.get(pick["id"], 0) + 1
    return pick, gender, age


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("data_dir")
    parser.add_argument("out")
    parser.add_argument("--n", type=int, default=24)
    parser.add_argument("--seed", type=int, default=20261203)
    parser.add_argument("--shards", default="persona-1m-0009.parquet")
    args = parser.parse_args()

    book = Codebook(args.data_dir)
    labels = json.loads((Path(args.data_dir) / "labels.zh-Hans.json").read_text())["dimensions"]
    scenarios = json.loads((HERE / "scenarios.json").read_text())["scenarios"]
    rng = random.Random(args.seed)

    cells = {}
    pool = 0
    for record in candidates(args.data_dir, args.shards.split(","), book):
        pool += 1
        roles = ["patient", "carer"] if record["both"] else [record["role"]]
        for role in roles:
            cells.setdefault((role, record["literacy"], record["tech"]), []).append(record)
    per_cell = args.n // 8
    out = []
    used = set()
    scenario_use = {}
    for cell in sorted(cells):
        rows = [r for r in cells[cell] if r["source_row_index"] not in used]
        for record in rng.sample(rows, per_cell):
            used.add(record["source_row_index"])
            role = cell[0]
            person = record["attributes"]
            scenario, patient_gender, patient_age = scenario_for(person, role, scenarios, rng, scenario_use)
            relation = None
            if role == "carer":
                child = {"Man": "儿子", "Woman": "女儿"}.get(person["gender_identity"], "孩子")
                relation = f"你是病人的{child}，病人是你{'父亲' if patient_gender == 'Man' else '母亲'}，今年 {patient_age} 岁"
            out.append({
                "id": f"p{len(out) + 1:02d}", "source": "MatrAIx Persona 1M / synthetic", "shard": record["shard"],
                "source_row_index": record["source_row_index"], "role": role, "literacy": cell[1], "tech": cell[2],
                "surname": rng.choice(SURNAMES), "place": rng.choice(PLACES[person["urbanicity"]]),
                "relation": relation, "patient_gender": patient_gender, "patient_age": patient_age,
                "scenario": scenario["id"], "attributes": person,
                "attributes_zh": {labels[k]["label"]: labels[k]["values"].get(v, v) for k, v in person.items() if v},
                "declared": {labels[k]["label"]: labels[k]["values"].get(person[k], person[k]) for k in DECLARED},
            })
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    with open(args.out, "w") as handle:
        for row in out:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"pool {pool} records fit; cells {({'/'.join(k): len(v) for k, v in sorted(cells.items())})}; wrote {len(out)}")


if __name__ == "__main__":
    main()

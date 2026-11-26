"""FX2: lab extraction cleaning and point mapping, using shapes seen in the r11 evaluation (RJUA-MedDQA public
images and the four synthetic reports). The unit is clean, notes sit in their own field, a reference range never
rides inside the value, and a comparator value (<0.01) is writable as its bound with the raw text kept."""
import json

import pytest

from superline.appapi.lab_items import point_for, verified_items

DAY = "2026-11-17"


def run(text, *suggestions):
    model = json.dumps({"items": [{"ref_range": None, "date": DAY, **s} for s in suggestions]})
    items, unmatched, entries = verified_items(f"采样日期 {DAY}\n{text}", model)
    return items, unmatched, entries


def one(text, **suggestion):
    items, _, entries = run(text, suggestion)
    return items[0], entries


@pytest.mark.parametrize("label,point", [
    ("超敏PSA", "x_tpsa"), ("超敏前列腺特异性抗原", "x_tpsa"), ("Hs-PSA", "x_tpsa"),
    ("总前列腺特异性抗原(PSA)", "x_tpsa"), ("总前列腺特异性抗原[电化学发光]", "x_tpsa"),
    ("总前列腺特异性抗原", "x_tpsa"), ("PSA", "x_tpsa"), ("睾酮[电化学发光]", "x_testosterone"),
    ("总睾酮(TT)", "x_testosterone"), ("FPSA:TPSA", "point_270"), ("fPSA/PSA", "point_270"),
    ("游离PSA/总PSA", "point_270"), ("丙氨酸氨基转移酶(ALT)", "point_278"),
    ("天门冬氨酸氨基转移酶(AST)", "point_277"), ("γ谷氨酰基转移酶(GGT)", "point_498"),
    ("总胆红素(TBIL)", "point_280"), ("直接胆红素(DBIL)", "point_281"), ("碱性磷酸酶(ALP)", "point_279"),
    ("总胆汁酸(TBA)", "point_287"), ("总蛋白(TP)", "point_283"), ("白蛋白(ALB)", "point_284"),
    ("球蛋白(GLB)", "point_285"), ("白球比例(A:G)", "point_286"), ("肌酐(CREA)", "point_288"),
    ("尿素氮(BUN)", "point_499"), ("eGFR", "point_487"), ("空腹血糖(GLU)", "x_glucose"),
])
def test_common_follow_up_labels_map_to_points(label, point):
    assert point_for(label) == point


@pytest.mark.parametrize("label", [
    "同型半胱氨酸(HCY)", "铁蛋白(SF)", "降钙素原(PCT)", "D-二聚体", "前白蛋白(PA)",
])
def test_unmapped_labels_have_no_point(label):
    assert point_for(label) is None


@pytest.mark.parametrize("label", [
    "游离前列腺特异性抗原(FPSA)", "游离PSA", "free PSA", "游离前列腺特异抗原[电化学发光]",
])
def test_free_psa_labels_map_to_free_psa_never_total(label):
    assert point_for(label) == "x_fpsa"


def test_unit_with_a_remark_keeps_only_the_unit():
    item, entries = one("总PSA 0.08 ng/mL", name="总PSA", value="0.08", unit="ng/mL 未列出")
    assert item["writable"] is True and item["unit"] == "ng/mL" and item["unit_note"] == "未列出"
    assert entries[DAY]["x_tpsa"]["value"] == 0.08
    item, _ = one("睾酮 5.69 nmol/L", name="睾酮", value="5.69", unit="nmol/L 请查原报告")
    assert item["writable"] is True and item["unit"] == "nmol/L" and item["unit_note"] == "请查原报告"


def test_a_remark_alone_is_not_a_unit_and_the_item_says_the_unit_is_missing():
    item, entries = one("总PSA 0.08", name="总PSA", value="0.08", unit="未列出")
    assert item["writable"] is False and item["reason"] == "unit_missing" and item["unit"] is None
    assert not entries


def test_reference_range_in_the_value_is_split_off():
    text = "总前列腺特异性抗原(PSA) | 33.70 | 0.00-4.00ng/mL | 否(偏高)"
    item, entries = one(text, name="总前列腺特异性抗原(PSA)", value="33.70 (0.00-4.00)", unit=None)
    assert item["value"] == "33.70" and item["ref_range"] == "0.00-4.00"
    assert item["unit"] == "ng/mL" and item["writable"] is True
    assert entries[DAY]["x_tpsa"]["value"] == 33.7


def test_reference_range_glued_to_its_unit_gives_the_unit():
    text = "丙氨酸氨基转移酶(ALT) | 37 | 9-50U/L | 是"
    item, entries = one(text, name="丙氨酸氨基转移酶(ALT)", value="37", unit=None, ref_range="9-50U/L")
    assert item["unit"] == "U/L" and item["ref_range"] == "9-50" and item["writable"] is True
    assert entries[DAY]["point_278"]["value"] == 37


@pytest.mark.parametrize("source,model_value", [
    ("超敏PSA <0.01 ng/mL", "<0.01"), ("超敏PSA < 0.01 ng/mL", "< 0.01"),
    ("超敏PSA ＜0.01 ng/mL", "＜0.01"), ("超敏PSA | <0.01 | ng/mL | 0-0.1", "<0.01"),
])
def test_comparator_value_is_writable_as_its_bound_with_raw_text_kept(source, model_value):
    item, entries = one(source, name="超敏PSA", value=model_value, unit="ng/mL")
    assert item["writable"] is True and item["qualifier"] == "<" and item["value"] == "<0.01"
    entry = entries[DAY]["x_tpsa"]
    assert entry["value"] == 0.01 and "<0.01" in entry["source"].replace(" ", "").replace("＜", "<")


def test_greater_than_and_unsupported_qualifiers():
    item, _ = one("总PSA >100 ng/mL", name="总PSA", value=">100", unit="ng/mL")
    assert item["writable"] is True and item["qualifier"] == ">"
    item, _ = one("总PSA ≤0.05 ng/mL", name="总PSA", value="≤0.05", unit="ng/mL")
    assert item["writable"] is True and item["qualifier"] == "≤"
    item, _ = one("总PSA ≈0.05 ng/mL", name="总PSA", value="≈0.05", unit="ng/mL")
    assert item["writable"] is False


def test_bare_number_cannot_borrow_the_digits_of_a_comparator():
    items, unmatched, entries = run("超敏PSA <0.01 ng/mL", {"name": "超敏PSA", "value": "0.01", "unit": "ng/mL"})
    assert not entries and unmatched and unmatched[0]["reason"] == "value_not_in_text"


def test_comparator_still_needs_a_matching_row_and_unit():
    item, entries = one("超敏PSA <0.01 ng/mL", name="超敏PSA", value="<0.01", unit="pg/mL")
    assert item["writable"] is False and not entries


def test_count_units_in_any_spelling_are_recorded():
    text = "白细胞计数(WBC) 5.1 10^9/L"
    items, _, entries = run(text, {"name": "白细胞计数(WBC)", "value": "5.1", "unit": "10^9/L"})
    assert items[0]["reason"] is None and entries[DAY]["x_wbc"]["value"] == 5.1


def test_items_without_a_point_say_why_and_do_not_block_the_rest():
    text = "同型半胱氨酸(HCY) 12.8 umol/L\n游离PSA 0.012 ng/mL\n总PSA 0.08 ng/mL"
    items, _, entries = run(text, {"name": "同型半胱氨酸(HCY)", "value": "12.8", "unit": "umol/L"},
                            {"name": "游离PSA", "value": "0.012", "unit": "ng/mL"},
                            {"name": "总PSA", "value": "0.08", "unit": "ng/mL"})
    assert [i["reason"] for i in items] == ["unknown_point", None, None]
    assert entries[DAY]["x_tpsa"]["value"] == 0.08
    assert entries[DAY]["x_fpsa"]["value"] == 0.012

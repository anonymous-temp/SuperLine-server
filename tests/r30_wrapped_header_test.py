"""R30: a photographed report whose table header wrapped onto two lines (seen 2026-12-05 on the lab phone: every
item came back unwritable and the app said it could not read the photo). The header's last label sits on the next
line, and a row's reference range can wrap the same way."""
import json
from pathlib import Path

from superline.appapi.lab_items import verified_items

TEXT = (Path(__file__).parent / "fixtures" / "ocr-wrapped-header.txt").read_text(encoding="utf-8")


def suggest(name, value, unit, ref):
    return {"name": name, "value": value, "unit": unit, "ref_range": ref, "date": "2026-12-04"}


def test_rows_under_a_wrapped_header_are_written(wall_clock):
    wall_clock.set("2026-12-05T09:00:00+08:00")
    model = json.dumps({"sampling_date": "2026-12-04", "items": [
        suggest("空腹血糖(GLU)", "7.4", "mmol/L", "3.9-6.1"),
        suggest("糖化血红蛋白(HbA1c)", "7.0", "%", "4.0-6.0"),
        suggest("肌酐(Cr)", "98", "μmol/L", "41-81"),
        suggest("尿素(Urea)", "7.9", "mmol/L", "2.6-8.8"),
        suggest("尿酸(UA)", "412", "μmol/L", "155-357"),
        suggest("钾(K)", "4.8", "mmol/L", "3.5-5.3"),
        suggest("甘油三酯(TG)", "1.6", "mmol/L", "<1.70"),
    ]})
    items, _, entries = verified_items(TEXT, model)
    writable = {item["name"]: item for item in items if item["writable"]}
    assert set(writable) == {"空腹血糖(GLU)", "糖化血红蛋白(HbA1c)", "肌酐(Cr)", "尿素(Urea)", "尿酸(UA)", "钾(K)",
                             "甘油三酯(TG)"}, [(i["name"], i["reason"]) for i in items]
    assert writable["空腹血糖(GLU)"]["ref_range"] == "3.9-6.1" and writable["空腹血糖(GLU)"]["report_flag"] == "↑"
    # A reference range that wrapped to its own line is not on the row: it is not taken from the model either.
    assert writable["钾(K)"]["ref_range"] is None
    assert set(entries) == {"2026-12-04"} and len(entries["2026-12-04"]) == 7

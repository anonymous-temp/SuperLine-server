"""R18: one patient's memory ring - its document, its auth, its live stream, and that no patient is written into it."""
import asyncio
import json
import re
from urllib.parse import urljoin

import pytest

from scripts.capture_line import parse_args
from superline import auth, bus, db, profile
from superline.config import ROOT
from superline.pages import memory_map
from tests.s1_support import OPERATOR, call, client, confirm, s1_home  # noqa: F401

# Two patients with no seeded history and no profile of their own.
ONE, TWO = "P777801", "P777802"
HEADERS = {ONE: {"Authorization": "Bearer ring-one"}, TWO: {"Authorization": "Bearer ring-two"}}


@pytest.fixture
def two(s1_home, client):
    (s1_home / "test-credentials" / "devices.json").write_text(json.dumps({"ring-one": ONE, "ring-two": TWO}))
    return client


def report(client, patient, value, title, hospital="临江医院", day="2026-11-17", req="01"):
    body = call(client, "report_import", {
        "hospital": hospital, "report_date": day, "title": title, "request_id": f"ring-report-{patient}-{req}",
        "items": [{"name": "癌胚抗原", "value": value, "unit": "ng/mL", "flag": "↑"},
                  {"name": "丙氨酸氨基转移酶", "value": "72", "unit": "U/L"}]}, headers=HEADERS[patient])
    assert body["ok"], body
    return body


def remember(client, patient, text, req):
    body = call(client, "mem_remember", {"text": text, "request_id": f"ring-mem-{patient}-{req}"}, headers=HEADERS[patient])
    assert body["ok"], body
    return body["data"]["line_id"]


def line_id(client, patient, text):
    [node] = [node for node in document(client, patient)["nodes"] if node["type"] == "memory" and node["label"] == text]
    return node["id"]


def page_cookie(client, patient):
    client.cookies.clear()
    return auth.mint_page_token(patient, device_token=HEADERS[patient]["Authorization"].split()[1])


def document(client, patient):
    token = page_cookie(client, patient)
    response = client.get(f"/m/api/memory-map?t={token}&sync=1")
    assert response.status_code == 200, response.text
    return response.json()


def by_group(doc, group):
    return [node for node in doc["nodes"] if node["group"] == group]


def test_the_page_and_the_document_need_a_credential(two):
    client = two
    client.cookies.clear()
    for path in ("/m/ring", "/m/api/memory-map", "/m/api/memory-map/stream", f"/m/api/memory-map?patient={ONE}"):
        assert client.get(path).status_code == 401, path
    token = page_cookie(client, ONE)
    page = client.get(f"/m/ring?t={token}")
    assert page.status_code == 200 and "记忆星环" in page.text
    # A page token reads its own patient, whatever the address asks for.
    other = client.get(f"/m/api/memory-map?t={token}&patient={TWO}")
    assert other.status_code == 200 and other.json()["patient"] == ONE
    client.cookies.clear()
    named = client.get(f"/m/api/memory-map?patient={TWO}", headers=OPERATOR)
    assert named.status_code == 200 and named.json()["patient"] == TWO
    assert client.get("/m/api/memory-map?patient=nobody", headers=OPERATOR).status_code == 401


def test_document_has_the_capsule_shape_with_stored_relations(two):
    client = two
    report(client, ONE, "7.9", "肿瘤标志物复查")
    remember(client, ONE, "抽血喜欢约早上第一个号", "a1")
    line = line_id(client, ONE, "抽血喜欢约早上第一个号")
    doc = document(client, ONE)
    assert doc["ok"] and doc["version"] == 1 and doc["missing"] == [] and doc["you"] == "你"
    ids = [node["id"] for node in doc["nodes"]]
    assert len(ids) == len(set(ids))
    segments = {segment["id"] for segment in doc["segments"]}
    for node in doc["nodes"]:
        assert {"id", "type", "group", "label", "at", "weight", "state"} <= set(node) and node["group"] in segments
    assert all(edge["from"] in ids and edge["to"] in ids and edge["id"] for edge in doc["edges"])

    labs = by_group(doc, "labs")
    assert any("癌胚抗原 7.9 ng/mL" in node["label"] for node in labs)
    [report_node] = by_group(doc, "reports")
    assert report_node["type"] == "document" and report_node["label"] == "临江医院 App · 肿瘤标志物复查"
    [hospital] = by_group(doc, "care")
    assert hospital["label"] == "临江医院"
    rests = {(edge["from"], edge["to"]) for edge in doc["edges"] if edge["type"] == "rests-on"}
    assert (report_node["id"], hospital["id"]) in rests
    assert all((node["id"], report_node["id"]) in rests for node in labs)
    assert any(node["type"] == "memory" and node["id"] == line for node in doc["nodes"])
    assert {event["change"] for event in doc["events"]} >= {"recorded", "imported", "created"}
    assert all(event["ref"] == "" or event["ref"] in ids for event in doc["events"])


def test_another_hospital_is_named_by_its_own_report(two):
    client = two
    report(client, ONE, "3.1", "外院复查", hospital="第二人民医院")
    doc = document(client, ONE)
    assert [node["label"] for node in by_group(doc, "care")] == ["第二人民医院"]


def test_two_patients_never_share_a_node(two):
    client = two
    report(client, ONE, "7.9", "一号的报告")
    report(client, TWO, "2.2", "二号的报告", hospital="第二人民医院")
    remember(client, ONE, "周末常去钓鱼", "b1")
    remember(client, TWO, "晚饭后爱下象棋", "b2")
    profile.put(TWO, "simulated_hospital", True, "test")
    held = call(client, "booking_propose", {"request_id": "ring-proposal-1", "items": [
        {"service": "lab", "date": "2026-11-19", "time": "07:30"}]}, headers=HEADERS[TWO])
    assert held["ok"], held
    one, two_ = document(client, ONE), document(client, TWO)
    text_one, text_two = json.dumps(one, ensure_ascii=False), json.dumps(two_, ensure_ascii=False)
    assert "钓鱼" in text_one and "象棋" not in text_one and "二号" not in text_one and "第二人民医院" not in text_one
    assert "象棋" in text_two and "钓鱼" not in text_two and "一号" not in text_two
    assert not {n["id"] for n in one["nodes"] if n["type"] != "entity"} & {n["id"] for n in two_["nodes"] if n["type"] != "entity"}
    assert [node["state"] for node in by_group(two_, "visits")] == ["check"] and not by_group(one, "visits")


def test_booking_links_to_its_doctor(two):
    client = two
    profile.put(ONE, "simulated_hospital", True, "test")
    body = call(client, "booking_propose", {"request_id": "ring-clinic-1", "items": [
        {"service": "clinic", "date": "2026-11-19", "time": "10:30", "dept": "D000001"}]}, headers=HEADERS[ONE])
    assert body["ok"], body
    proposal = body["data"]["proposal_id"]
    token = confirm(client, proposal, headers=HEADERS[ONE]).json()["confirm_token"]
    booked = call(client, "booking_submit", {"proposal_id": proposal, "confirm_token": token, "request_id": "ring-submit-1"},
                  headers=HEADERS[ONE])
    assert booked["ok"], booked
    doc = document(client, ONE)
    [booking] = by_group(doc, "visits")
    [doctor] = by_group(doc, "care")
    assert booking["id"].startswith("booking:") and doctor["id"] == "doctor:D000001" and "陈立群" in doctor["label"]
    assert {"from": booking["id"], "to": doctor["id"], "type": "links"}.items() <= doc["edges"][0].items()


def test_corrections_and_rewrites_draw_what_replaced_what(two):
    client = two
    report(client, ONE, "7.9", "复查")
    fact = db.connect().execute("SELECT id FROM facts WHERE patient=? AND point='x_cea'", (ONE,)).fetchone()[0]
    corrected = call(client, "ledger_correct", {"fact_id": fact, "value": 6.9, "request_id": "ring-fix-0001"}, headers=HEADERS[ONE])
    assert corrected["ok"], corrected
    remember(client, ONE, "抽血约周二上午", "c1")
    line = line_id(client, ONE, "抽血约周二上午")
    updated = call(client, "mem_update", {"line_id": line, "new_text": "抽血约周三上午", "request_id": "ring-update-1"},
                   headers=HEADERS[ONE])
    assert updated["ok"] and updated["data"]["status"] == "updated", updated
    doc = document(client, ONE)
    nodes = {node["id"]: node for node in doc["nodes"]}
    replaced = [(nodes[e["from"]], nodes[e["to"]]) for e in doc["edges"] if e["type"] == "replaces"]
    labels = {(new["label"], old["label"]) for new, old in replaced}
    assert any("6.9" in new and "7.9" in old for new, old in labels)
    assert ("抽血约周三上午", "抽血约周二上午") in labels
    assert all(old["state"] == "replaced" and new["state"] == "current" for new, old in replaced)


def test_a_read_of_everything_marks_the_memories_recalled(two):
    client = two
    remember(client, ONE, "喜欢听评书", "d1")
    line = line_id(client, ONE, "喜欢听评书")
    before = document(client, ONE)
    assert not next(n for n in before["nodes"] if n["id"] == line).get("recalledAt")
    assert call(client, "mem_open", {}, headers=HEADERS[ONE])["ok"]
    after = document(client, ONE)
    assert next(n for n in after["nodes"] if n["id"] == line)["recalledAt"]
    assert any(event["change"] == "recalled" for event in after["events"])
    assert not any(event["change"] == "recalled" for event in document(client, TWO)["events"])


def test_a_failing_source_is_named_and_the_rest_still_draws(two, monkeypatch):
    client = two
    report(client, ONE, "7.9", "复查")

    def broken(*_args):
        raise RuntimeError("no bookings")

    monkeypatch.setattr(memory_map, "_add_bookings", broken)
    doc = document(client, ONE)
    assert doc["missing"] == ["bookings"] and by_group(doc, "labs")


def test_a_long_history_folds_into_one_cell_per_segment(two, monkeypatch):
    client = two
    monkeypatch.setitem(memory_map.SPEC, "perSegment", 3)
    for index in range(5):
        report(client, ONE, str(index + 1), f"第 {index} 次", day=f"2026-11-{10 + index:02d}", req=f"f{index}")
    doc = document(client, ONE)
    labs = by_group(doc, "labs")
    assert len(labs) == 3 and doc["truncated"]["nodes"] > 0
    cluster = next(node for node in labs if node["type"] == "cluster")
    assert cluster["count"] == 8 and cluster["memberType"] == "reference"
    ids = {node["id"] for node in doc["nodes"]}
    assert all(e["from"] in ids and e["to"] in ids for e in doc["edges"])


def test_the_stream_says_only_that_this_patients_things_changed(s1_home):
    async def run():
        frames = memory_map.changes(ONE, heartbeat=0.05)
        assert (await anext(frames)).startswith(": connected")
        bus.publish({"kind": "patient.lab", "actor": {"type": "patient", "id": TWO}, "data": {"value": "theirs"}})
        bus.publish({"kind": "xiaoyin.memory_add", "actor": {"type": "xiaoyin", "id": "xiaoyin"},
                     "target": {"type": "patient", "id": ONE}, "data": {"text_preview": "private words"}})
        frame = await anext(frames)
        assert frame.startswith("event: change") and '"xiaoyin.memory_add"' in frame and "private words" not in frame
        assert (await anext(frames)).startswith(": heartbeat")
        await frames.aclose()
        assert not [fn for fn in bus._subs if getattr(fn, "__qualname__", "").startswith("changes.")]

    asyncio.run(run())


def test_no_patient_is_written_into_the_page():
    sources = [ROOT / "superline" / "pages" / "memory_map.py", ROOT / "superline" / "pages" / "memory_ring.json",
               *sorted((ROOT / "web" / "line" / "memory").iterdir())]
    assert len(sources) >= 8
    for path in sources:
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"P[0-9]{6}(?![0-9])", text.replace("P000001", "")), path.name
        for name in ("周叔", "林叔", "前列腺", "肺癌", "腺癌", "PSA", "CEA", "ZHOU"):
            assert name not in text, f"{path.name}: {name}"


def test_the_capture_script_opens_the_memory_page(tmp_path):
    token = tmp_path / "operator.token"
    token.write_text("op-token")
    args = parse_args(["--url", "http://127.0.0.1:8000/", "--operator-token-file", str(token), "--page", "memory",
                       "--patient", "P000001", "--seconds", "2", "--out", str(tmp_path / "a.mp4")])
    assert args.url == "http://127.0.0.1:8000/m/ring?k=op-token&capture=1&patient=P000001"
    with pytest.raises(SystemExit):
        parse_args(["--url", "http://127.0.0.1:8000/", "--operator-token-file", str(token), "--page", "memory",
                    "--seconds", "2", "--out", str(tmp_path / "b.mp4")])


def test_patient_ring_loads_its_entire_module_graph(two):
    client = two
    token = page_cookie(client, ONE)
    entry = client.get(f"/m/ring?t={token}")
    assert entry.status_code == 200
    import_map = json.loads(re.search(r'<script type="importmap">(.*?)</script>', entry.text)[1])["imports"]
    pending = re.findall(r'(?:href|src)="(/static/[^"]+)"', entry.text)
    fetched = set()
    while pending:
        path = pending.pop()
        if path in fetched:
            continue
        response = client.get(path)
        assert response.status_code == 200, path
        fetched.add(path)
        if path.endswith(".js"):
            for specifier in re.findall(r"""(?:\bfrom|\bimport)\s*['"]((?:three(?:/[^'"]+)?|\.[^'"]+\.js))['"]""", response.text):
                if specifier.startswith("three/addons/"):
                    specifier = import_map["three/addons/"] + specifier.removeprefix("three/addons/")
                pending.append(urljoin(path, import_map.get(specifier, specifier)))
    assert "/static/vendor/three/three.core.min.js" in fetched
    for path in ("/static/line/index.html", "/static/line/memory/index.html",
                 "/static/vendor/three/OrbitControls.js", "/static/line/memory/../index.html"):
        assert client.get(path).status_code == 401, path
    client.cookies.clear()
    assert all(client.get(path).status_code == 401 for path in fetched)

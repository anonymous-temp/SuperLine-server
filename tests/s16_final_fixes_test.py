"""Round 4 regression cases for the patient-facing service paths."""
import asyncio
from datetime import timedelta
from urllib.parse import urlsplit

import httpx
import pytest

from superline import clock, db
from superline.integrations import frontier
from tests.c3_matching_test import make, run_one
from tests.c3_support import FakePlatform
from tests.s1_support import DEVICE, PATIENT, call, client, rpc, s1_home
from tests.s89_support import install_upstreams, png, upload


async def test_match_poll_recovers_and_reads_report_without_redispatch(tmp_db):
    class IntermittentPlatform(FakePlatform):
        failures = 0
        report_unavailable = True

        def handle(self, request):
            path = request.url.path
            if path == "/api/agent-runs" and self.list_polls:
                self.failures += 1
                if self.failures == 1:
                    raise httpx.ConnectTimeout("network interrupted", request=request)
                if self.failures == 2:
                    raise httpx.ReadTimeout("network interrupted", request=request)
            if path == self.ARTIFACT and self.report_unavailable:
                self.report_unavailable = False
                return httpx.Response(500)
            return super().handle(request)

    platform = IntermittentPlatform()
    delays = []

    async def sleep(delay):
        if delay:
            delays.append(delay)

    adapter, _ = make(platform, tmp_db, sleep=sleep)
    _, result = await run_one(adapter)
    assert result["status"] == "done" and result["report_artifact"] == platform.ARTIFACT
    assert len(platform.dispatches) == platform.calls.count(("POST", "/api/agent-runs/dispatch")) == 1
    assert delays and delays[0] < delays[1]


async def test_match_fails_when_polling_outage_budget_expires(tmp_db):
    class OfflinePlatform(FakePlatform):
        def handle(self, request):
            if request.url.path == "/api/agent-runs":
                raise httpx.ReadTimeout("network interrupted", request=request)
            return super().handle(request)

    platform = OfflinePlatform()
    adapter, _ = make(platform, tmp_db, sleep=asyncio.sleep, outage_timeout_s=0.03)
    _, result = await run_one(adapter)
    assert result["status"] == "failed" and result["error"]["code"] == "unavailable"
    assert len(platform.dispatches) == 1


def test_snapshot_has_shanghai_time_and_relative_reminder_uses_wall_clock(client, wall_clock):
    wall_clock.set("2026-11-20T09:24:38+00:00")
    snapshot = client.get("/app/v1/snapshot", headers=DEVICE).json()
    assert snapshot["text"].startswith("现在是 2026-11-20 17:24（星期五）。")
    assert len(snapshot["text"]) <= 600
    catalogue = rpc(client, "tools/list").json()["result"]["tools"]
    tool = next(entry for entry in catalogue if entry["name"] == "reminder_set")
    assert "N 分钟后" in tool["description"] and "N 小时后" in tool["description"]
    args = {"request_id": "s16-relative", "in_minutes": 2, "text": "喝水"}
    result = call(client, "reminder_set", args)
    assert result["ok"] and result["data"]["at"] == "2026-11-20T17:26:38+08:00"
    wall_clock.set("2026-11-20T17:25:10+08:00")
    replay = call(client, "reminder_set", args)
    assert replay["duplicate"] and replay["data"] == result["data"]


@pytest.mark.parametrize("timing", [{}, {"in_minutes": 0}, {"in_minutes": 1441}, {"in_minutes": True},
                                    {"in_minutes": 2, "at": "2026-11-20T17:26:38+08:00"}])
def test_reminder_requires_exactly_one_valid_timing(client, timing):
    result = call(client, "reminder_set", {"request_id": "s16-invalid-timing", "text": "喝水", **timing})
    assert result["error"]["code"] == "invalid_argument"


def test_foryou_groups_reported_results_and_filters_basic_research(client):
    reports = [
        ("darolutamide-journal", "达罗他胺将前列腺癌进展风险降低58%", "NEJM", "journal", ""),
        ("darolutamide-media", "前列腺癌治疗有新数据，死亡或进展风险减少 58％", "健康报道", "news",
         "达罗他胺相关结果发表于《新英格兰医学杂志》。"),
        ("darolutamide-other", "达罗他胺将前列腺癌进展风险降低58%（ESMO大会）", "ESMO", "conference", ""),
        ("apalutamide", "阿帕他胺将前列腺癌进展风险降低62%（ASCO大会）", "ASCO", "conference", ""),
        ("apalutamide-media", "ASCO：阿帕他胺有望降低进展风险", "医学报道", "news", "前列腺癌患者进展风险下降62%。"),
        ("apalutamide-hr", "阿帕他胺降低远处转移风险（HR 0.53）", "JCO", "journal", ""),
        ("apalutamide-hr-media", "临床肿瘤学杂志公布阿帕他胺新结果", "医学报道", "news",
         "前列腺癌患者远处转移风险比为0.530。"),
        ("dasl", "DASL-HiCaP：高危前列腺癌放疗的三期结果", "ASCO", "conference", ""),
        ("dasl-media", "高危前列腺癌迎来新数据，DASL HiCaP 研究公布", "医学报道", "news", ""),
        ("plasticity", "TPH1介导的5-羟色胺合成稳定神经内分泌前列腺癌可塑性", "期刊", "journal", ""),
        ("trna", "Nature：tRNAArg(UCU)-1减少…", "Nature", "journal", ""),
        ("organoids", "前列腺癌进展的新发现", "期刊", "journal", "患者来源类器官用于探索信号通路和细胞可塑性。"),
        ("clinical", "前列腺癌患者的临床研究结果", "期刊", "journal", "临床试验纳入了 90 名患者，并结合小鼠实验探索机制。"),
    ]
    frontier.upsert_items([
        {"item_id": f"fr:{key}", "title": title,
         "summary": (summary or "研究报告了前列腺癌患者的随访结果。") + "报道涉及术后盆底训练。",
         "url": f"https://example.test/{key}", "source": source, "source_type": source_type,
         "published_at": clock.real.iso(clock.real.now() - timedelta(hours=1)), "topics": ["前列腺癌"]}
        for key, title, source, source_type, summary in reports
    ])
    link = client.get("/app/v1/page-link", headers=DEVICE, params={"page": "foryou"}).json()["url"]
    rows = client.get("/m/api/foryou?all=news&" + urlsplit(link).query).json()["news"]
    tested_ids = {f"fr:{key}" for key, *_ in reports}
    selected = {row["item_id"]: row.get("also_count", 0) for row in rows if row["item_id"] in tested_ids}
    # Same-class drug reports (darolutamide, apalutamide) are held back until a rewrite says they are not
    # his drug; the grouped DASL report and the clinical one still show.
    assert selected == {"fr:dasl": 1, "fr:clinical": 0}


@pytest.mark.parametrize(("name", "expected"), [
    ("a9bc51e7a6844036a2fc5eae8ff33cba.png", "化验单照片（11-20 17:30）"),
    ("IMG_20261120_173001.png", "化验单照片（11-20 17:30）"),
    ("kdc8WmfpZcqB3j156a1g.png", "化验单照片（11-20 17:30）"),
    ("十一月复查.png", "十一月复查.png"),
])
def test_upload_card_uses_neutral_name_for_machine_names(client, monkeypatch, wall_clock, name, expected):
    wall_clock.set("2026-11-20T17:30:25+08:00")
    install_upstreams(monkeypatch)
    result = upload(client, name, png(), "image/png")
    path = "/app/v1/cards/" + result["card_id"]
    assert client.get(path, headers=DEVICE).json()["data"]["source"]["file_name"] == expected
    assert db.connect().execute("SELECT patient FROM uploads WHERE id=?", (result["doc_id"],)).fetchone()[0] == PATIENT


def test_existing_lab_card_repairs_redacted_file_name(client, monkeypatch, wall_clock):
    wall_clock.set("2026-11-20T17:30:25+08:00")
    install_upstreams(monkeypatch)
    result = upload(client, "report.png", png(), "image/png")
    db.connect().execute("UPDATE cards SET data_json=json_set(data_json, '$.source.file_name', ?) WHERE id=?",
                         ("[凭证].jpg", result["card_id"]))
    wall_clock.set("2026-11-21T09:00:00+08:00")
    path = "/app/v1/cards/" + result["card_id"]
    assert client.get(path, headers=DEVICE).json()["data"]["source"]["file_name"] == "化验单照片（11-20 17:30）"

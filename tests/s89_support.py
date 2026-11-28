"""Synthetic OCR and model responses for lab-route tests."""
import asyncio
import json
import struct
import zlib

import httpx

from superline import proxy
from superline.appapi import uploads
from tests.s1_support import DEVICE

DATE = "2026-11-17"
REPORT = f"采样日期 {DATE}\n总PSA 0.040 ng/mL\n未知指标 12.5 U/L\n睾酮 <0.3 nmol/L\n空腹血糖 6.30 mmol/L"


def item(name, value, unit, **kwargs):
    return {"name": name, "value": value, "unit": unit, "date": DATE, "ref_range": None, **kwargs}


def install_upstreams(monkeypatch, *, text=REPORT, items=None, delay=0, sampling_date=None):
    requests = []
    if items is None:
        items = [
            item("总PSA", "0.040", "ng/mL"),
            item("未知指标", "12.5", "U/L", point="x_glucose"),
            item("睾酮", "<0.3", "nmol/L"),
            item("空腹血糖", "6.30", "mmol/L"),
            item("总PSA", "0.04", "ng/mL"),
            item("睾酮", "0.3", "nmol/L"),
            item("总PSA", "99.3", "ng/mL"),
        ]

    async def ocr(request):
        requests.append(request)
        assert request.url.path == "/inputbase/voice-input/documents/extract"
        assert b'name="file"' in await request.aread()
        assert "authorization" not in request.headers
        await asyncio.sleep(delay)
        return httpx.Response(200, json={"data": {"recognized_text": text, "pages": 1}})

    async def model(request):
        requests.append(request)
        assert str(request.url) == proxy.UPSTREAM
        assert request.headers["authorization"] == "Bearer fake-model-key"
        body = json.loads(await request.aread())
        assert body["model"] == "deepseek-flash"
        assert text in body["messages"][-1]["content"]
        assert not body.get("tools")
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"sampling_date": sampling_date, "items": items})}}]})

    monkeypatch.setenv("SUPERLINE_DOCS_BASE", "https://documents.test")
    monkeypatch.setattr(uploads, "docs_transport", httpx.MockTransport(ocr))
    monkeypatch.setattr(proxy, "transport", httpx.MockTransport(model))
    secret = uploads.CONFIG.secret
    monkeypatch.setattr(uploads.CONFIG, "secret", lambda name: "fake-model-key" if name == "deepseek.key" else secret(name))
    return requests


def png():
    def chunk(kind, content):
        return (struct.pack(">I", len(content)) + kind + content
                + struct.pack(">I", zlib.crc32(kind + content)))

    header = struct.pack(">IIBBBBB", 2, 1, 8, 6, 0, 0, 0)
    pixels = bytes((1, 10, 30, 90, 255, 20, 30, 10, 125))  # Sub-filtered RGBA.
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b"")


def upload(client, file_name="report.txt", content=None, mime="text/plain", headers=DEVICE):
    if content is None:
        content = REPORT.encode()
    result = client.post("/app/v1/uploads", headers=headers, files={"file": (file_name, content, mime)})
    assert result.status_code == 201, result.text
    return result.json()


def decide(client, proposal, decision="confirm", request_id=None, headers=DEVICE):
    payload = {"kind": "labs", "ref": proposal["proposal_id"], "decision": decision}
    if request_id:
        payload["request_id"] = request_id
    return client.post("/app/v1/confirm", headers=headers, json=payload)

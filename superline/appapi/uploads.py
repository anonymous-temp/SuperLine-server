"""Device uploads, OCR, model structuring, and the one-time lab decision."""
import asyncio
import hashlib
import json
import math
import os
import struct
import time
import uuid
import zipfile
import zlib
from collections.abc import Mapping
from io import BytesIO
from pathlib import PurePosixPath

import httpx
from starlette.concurrency import run_in_threadpool

from .. import clock, db, ids, ledger
from ..config import CONFIG
from . import document_pdf, lab_items, store

MAX_UPLOAD = 10 * 1024 * 1024
MAX_OCR_BODY = 1024 * 1024
MAX_TEXT = 150_000
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
DEFAULT_BASE = "http://43.248.117.249:8454"
EXTRACT_PATH = "/inputbase/voice-input/documents/extract"
DECISION_TTL = 600
docs_transport = None
MIME_BY_SUFFIX = {".pdf": "application/pdf", ".docx": DOCX, ".txt": "text/plain",
                  ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                  ".webp": "image/webp", ".heic": "image/heic", ".heif": "image/heif"}

SCHEMA = """CREATE TABLE IF NOT EXISTS lab_imports (
    doc_id TEXT PRIMARY KEY REFERENCES uploads(id) ON DELETE CASCADE,
    patient TEXT NOT NULL,
    digest TEXT NOT NULL,
    proposal_id TEXT NOT NULL UNIQUE,
    card_id TEXT NOT NULL,
    items_json TEXT NOT NULL,
    unmatched_json TEXT NOT NULL,
    entries_json TEXT NOT NULL,
    expires_wall REAL NOT NULL,
    decision TEXT,
    result_json TEXT
)"""


def init():
    with db.tx() as conn:
        conn.execute(SCHEMA)
        schema = conn.execute("SELECT sql FROM sqlite_master WHERE name='lab_imports'").fetchone()[0]
        if "UNIQUE(patient, digest)" in schema:
            conn.execute("ALTER TABLE lab_imports RENAME TO lab_imports_v1")
            conn.execute(SCHEMA)
            conn.execute("INSERT INTO lab_imports SELECT * FROM lab_imports_v1")
            conn.execute("DROP TABLE lab_imports_v1")
        conn.execute("CREATE INDEX IF NOT EXISTS lab_imports_digest ON lab_imports(patient,digest)")


def _filename(name):
    name = PurePosixPath((name or "").replace("\\", "/")).name
    return "".join(char for char in name if char.isprintable())[:180] or "report"


def _outbound(filename, mime, content):
    invalid = ledger.RuleError("invalid_argument", "请上传 JPEG、PNG、PDF、Word 或文本报告")
    if mime == "application/pdf" and content.startswith(b"%PDF-"):
        return filename, mime, content
    if mime == "text/plain" and content and b"\0" not in content:
        return filename, mime, content
    if mime == DOCX and content.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(BytesIO(content)) as archive:
                if archive.getinfo("word/document.xml").file_size <= 20 * MAX_UPLOAD:
                    return filename, mime, content
        except (ValueError, KeyError, zipfile.BadZipFile):
            pass
    if ((mime == "image/jpeg" and content.startswith(b"\xff\xd8\xff"))
            or (mime == "image/png" and content.startswith(document_pdf.PNG))):
        try:
            pdf = document_pdf.single_page(content, mime)
        except (ValueError, zlib.error, struct.error) as exc:
            raise ledger.RuleError("invalid_argument", "图片无法转换，请另存为 JPEG 或 PDF 后上传") from exc
        return str(PurePosixPath(filename).with_suffix(".pdf")), "application/pdf", pdf
    if mime in ("image/webp", "image/heic", "image/heif"):
        raise ledger.RuleError("invalid_argument", "请将图片另存为 JPEG、PNG 或 PDF 后上传")
    raise invalid


def _timeout(name, default):
    try:
        value = float(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if math.isfinite(value) and value > 0 else default


def _recognized(payload):
    if isinstance(payload, str):
        return payload, None
    if not isinstance(payload, Mapping):
        return "", None
    pages = payload.get("pages", payload.get("page_count", payload.get("pageCount", payload.get("num_pages"))))
    if isinstance(pages, list):
        snippets = [_recognized(page)[0] for page in pages]
        page_text = "\n".join(filter(None, snippets))
        pages = len(pages)
    else:
        page_text = ""
    pages = pages if type(pages) is int and pages > 0 else None
    keys = ("text", "recognized_text", "recognizedText", "extracted_text", "extractedText",
            "full_text", "fullText", "content", "markdown", "document_text", "ocr_text", "plain_text")
    for key in keys:
        if isinstance(value := payload.get(key), str) and value.strip():
            return value, pages
    if page_text:
        return page_text, pages
    for key in ("data", "result", "document", "extraction"):
        text, count = _recognized(payload.get(key))
        if text.strip():
            return text, count or pages
    return "", pages


async def _ocr(file):
    timeout = _timeout("SUPERLINE_DOCS_TIMEOUT_S", 8.0)
    url = os.getenv("SUPERLINE_DOCS_BASE", DEFAULT_BASE).rstrip("/") + EXTRACT_PATH
    try:
        async with asyncio.timeout(timeout), httpx.AsyncClient(
            transport=docs_transport, timeout=timeout, trust_env=False,
        ) as client:
            filename, mime, content = file
            async with client.stream("POST", url, files={"file": (filename, content, mime)}) as response:
                if response.status_code == 504:
                    raise TimeoutError
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_OCR_BODY:
                        raise ValueError
                if response.headers.get("content-type", "").startswith("text/plain"):
                    text, pages = body.decode(), None
                else:
                    text, pages = _recognized(json.loads(body))
                if not text.strip() or len(text) > MAX_TEXT:
                    raise ValueError
                return text, pages
    except (httpx.TimeoutException, TimeoutError) as exc:
        raise ledger.RuleError("unavailable", "报告识别超时，请稍后重试", retry=True, reason="ocr_timeout") from exc
    except (httpx.HTTPError, ValueError, RecursionError) as exc:
        raise ledger.RuleError("unavailable", "报告识别服务暂不可用，请稍后重试",
                               retry=True, reason="ocr_unavailable") from exc


async def _structure(request, text):
    # Reuse authentication, upstream handling, redaction and usage accounting in the existing model proxy.
    timeout = _timeout("SUPERLINE_LAB_MODEL_TIMEOUT_S", 8.0)
    try:
        async with asyncio.timeout(timeout), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=request.app), base_url="http://superline.internal",
        ) as client:
            response = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": request.headers["authorization"]},
                json={"model": "deepseek-flash", "stream": False, "thinking": {"type": "disabled"},
                      "response_format": {"type": "json_object"}, "temperature": 0,
                      "messages": [{"role": "system", "content": lab_items.PROMPT},
                                   {"role": "user", "content": text}]},
            )
            if response.status_code == 504:
                raise TimeoutError
            response.raise_for_status()
            output = response.json()["choices"][0]["message"]["content"]
            if not isinstance(output, str) or len(output) > MAX_TEXT:
                raise ValueError
        return await run_in_threadpool(lab_items.verified_items, text, output)
    except (httpx.TimeoutException, TimeoutError) as exc:
        raise ledger.RuleError("unavailable", "报告整理模型超时，请稍后重试", retry=True, reason="model_timeout") from exc
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError, RecursionError, ledger.RuleError) as exc:
        raise ledger.RuleError("unavailable", "报告整理模型暂不可用，请稍后重试",
                               retry=True, reason="model_unavailable") from exc


def _find(conn, patient, field, value):
    return conn.execute(f"SELECT * FROM lab_imports WHERE patient=? AND {field}=? ORDER BY rowid DESC LIMIT 1",
                        (patient, value)).fetchone()


def _status(row):
    return row["decision"] or ("expired" if row["expires_wall"] <= time.time() else "pending")


def _reusable(row):
    return row is not None and _status(row) in ("pending", "confirm")


def _payload(row):
    return {key: row[key] for key in ("doc_id", "proposal_id", "card_id")} | {
        "items": json.loads(row["items_json"]), "unmatched": json.loads(row["unmatched_json"]),
        "decision": row["decision"], "status": _status(row),
    }


def _persist(patient, digest, filename, mime, content, pages, parsed):
    doc_id, proposal_id = "doc_" + uuid.uuid4().hex, ids.new_proposal()
    folder = CONFIG.home / "uploads"
    folder.mkdir(exist_ok=True, parents=True)
    path = folder / doc_id
    items, unmatched, entries = parsed
    try:
        with db.tx() as conn:
            row = _find(conn, patient, "digest", digest)
            if _reusable(row):
                return _payload(row)
            path.write_bytes(content)
            conn.execute("INSERT INTO uploads VALUES(?,?,?,?,?)", (doc_id, patient, str(path), mime, clock.real.iso()))
            card_id = store.create_card(patient, "confirm.labs", "核对化验单",
                                        {"proposal_id": proposal_id, "items": items,
                                         "source": {"file_name": filename, "pages": pages}}, conn=conn)
            conn.execute("""INSERT INTO lab_imports(doc_id,patient,digest,proposal_id,card_id,items_json,unmatched_json,
                                                    entries_json,expires_wall) VALUES(?,?,?,?,?,?,?,?,?)""",
                         (doc_id, patient, digest, proposal_id, card_id, json.dumps(items, ensure_ascii=False),
                          json.dumps(unmatched, ensure_ascii=False), json.dumps(entries, ensure_ascii=False),
                          time.time() + DECISION_TTL))
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return {"doc_id": doc_id, "proposal_id": proposal_id, "card_id": card_id, "items": items, "unmatched": unmatched,
            "decision": None, "status": "pending"}


async def process(request, filename, mime, content):
    from ..tools import request_lock

    if len(content) > MAX_UPLOAD:
        raise ledger.RuleError("invalid_argument", "单个文件最多 10 MB")
    patient = request.state.patient
    filename = _filename(filename)
    mime = (mime or "").split(";", 1)[0].strip().lower()
    if mime in ("", "application/octet-stream"):
        mime = MIME_BY_SUFFIX.get(PurePosixPath(filename).suffix.lower(), mime)
    digest = hashlib.sha256(content).hexdigest()
    # The per-app lock avoids repeated upstream work. The transaction rechecks across processes.
    async with request_lock(request, patient, ("lab-upload", digest)):
        row = _find(db.connect(), patient, "digest", digest)
        if _reusable(row):
            return _payload(row)
        file = await run_in_threadpool(_outbound, filename, mime, content)
        text, pages = await _ocr(file)
        items = await _structure(request, text)
        return _persist(patient, digest, filename, mime, content, 1 if mime.startswith("image/") else pages, items)


def preview(patient, doc_id):
    conn = db.connect()
    row = _find(conn, patient, "doc_id", doc_id)
    if row is None:
        legacy = conn.execute("SELECT 1 FROM uploads WHERE patient=? AND id=?", (patient, doc_id)).fetchone()
        if legacy:
            raise ledger.RuleError("unavailable", "请重新上传原报告以生成确认卡")
        raise ledger.RuleError("not_found", "找不到这份上传的报告")
    data = _payload(row)
    data["receipt"] = json.loads(row["result_json"])["receipt"] if row["result_json"] else None
    pending = data["status"] == "pending"
    return {"data": data, "cards": [row["card_id"]] if pending else []}


def _write_entries(conn, effects, patient, doc_id, entries, request_id):
    # Roll back earlier sampling days if a later batch hits the ledger's natural-key guard.
    conn.execute("SAVEPOINT lab_entries")
    pending, fact_ids = [], []
    for day, group in sorted(entries.items()):
        values = {point: item["value"] for point, item in group.items()}
        source = "\n".join(dict.fromkeys(item["source"] for item in group.values()))[:200]
        result = ledger.store_batch(conn, pending, patient, values, day, "lab", source_ref=doc_id,
                                    source_text=source, request_id=request_id if not fact_ids else None)
        if result.get("status") == "already_recorded":
            conn.execute("ROLLBACK TO lab_entries")
            conn.execute("RELEASE lab_entries")
            return [], {"status": "already_recorded", "observed_at": day}
        fact_ids.extend(result["recorded"])
    conn.execute("RELEASE lab_entries")
    effects.extend(pending)
    if fact_ids:
        conn.execute("INSERT INTO committed_uploads(doc_id) VALUES (?)", (doc_id,))
    return fact_ids, {}


def decide(patient, ref, decision, request_id):
    def operation(conn, effects):
        row = _find(conn, patient, "proposal_id", ref)
        if row is None:
            raise ledger.RuleError("not_found", "找不到这份化验确认单")
        if row["decision"] is not None:
            if decision == row["decision"]:
                return json.loads(row["result_json"])
            raise ledger.RuleError("confirm_invalid", "这份化验确认单已处理")
        if row["expires_wall"] <= time.time():
            raise ledger.RuleError("confirm_expired", "确认已过期，请重新上传报告")
        fact_ids, details = [], {}
        if decision == "confirm":
            entries = json.loads(row["entries_json"])
            fact_ids, details = _write_entries(conn, effects, patient, row["doc_id"], entries, request_id)
        result = {"decision": decision, "receipt": {"written": len(fact_ids), "fact_ids": fact_ids}, **details}
        conn.execute("UPDATE lab_imports SET decision=?,result_json=? WHERE doc_id=?",
                     (decision, json.dumps(result), row["doc_id"]))
        return result

    return ledger.write(patient, request_id, "confirm_labs", operation,
                        arguments={"ref": ref, "decision": decision})

"""Device uploads, OCR, model structuring, and the one-time lab decision."""
import asyncio
import hashlib
import json
import math
import os
import re
import struct
import time
import uuid
import zipfile
import zlib
from collections.abc import Mapping
from datetime import datetime
from io import BytesIO
from pathlib import PurePosixPath

import httpx
from starlette.concurrency import run_in_threadpool

from .. import clock, db, ids, lab_flags, ledger
from ..recognition import service_base
from ..config import CONFIG
from . import confirmations, document_pdf, lab_items, store

MAX_UPLOAD = 10 * 1024 * 1024
MAX_DOCX_ENTRIES = 512
MAX_DOCX_ENTRY = 20 * 1024 * 1024
MAX_DOCX_TOTAL = 40 * 1024 * 1024
MAX_OCR_BODY = 1024 * 1024
MAX_TEXT = 150_000
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
EXTRACT_PATH = "/inputbase/voice-input/documents/extract"
DECISION_TTL = 600
VALIDATION_VERSION = 2
docs_transport = None
ACCEPT = ("image/jpeg", "image/png", "application/pdf", DOCX, "text/plain")
MIME_BY_SUFFIX = {".pdf": "application/pdf", ".docx": DOCX, ".txt": "text/plain",
                  ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                  ".webp": "image/webp", ".heic": "image/heic", ".heif": "image/heif"}
GENERIC_NAME = re.compile(
    r"(?:(?:img|image|photo|picture|screenshot|scan|report|upload|document|file|camera|pxl|snap|dsc|mvimg)"
    r"[-_ .]*(?:[\d_-]+)?|[\d_ .-]+)", re.I,
)
DOCUMENT_LABELS = {"application/pdf": "PDF 文件", DOCX: "Word 文档", "text/plain": "文本文件"}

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
    result_json TEXT,
    validation_version INTEGER NOT NULL DEFAULT 0
)"""


def init():
    with db.tx() as conn:
        conn.execute(SCHEMA)
        schema = conn.execute("SELECT sql FROM sqlite_master WHERE name='lab_imports'").fetchone()[0]
        if "UNIQUE(patient, digest)" in schema:
            conn.execute("ALTER TABLE lab_imports RENAME TO lab_imports_v1")
            conn.execute(SCHEMA)
            conn.execute("""INSERT INTO lab_imports(doc_id,patient,digest,proposal_id,card_id,items_json,unmatched_json,
                                                   entries_json,expires_wall,decision,result_json)
                         SELECT doc_id,patient,digest,proposal_id,card_id,items_json,unmatched_json,
                                entries_json,expires_wall,decision,result_json FROM lab_imports_v1""")
            conn.execute("DROP TABLE lab_imports_v1")
        elif "validation_version" not in {row["name"] for row in conn.execute("PRAGMA table_info(lab_imports)")}:
            conn.execute("ALTER TABLE lab_imports ADD COLUMN validation_version INTEGER NOT NULL DEFAULT 0")
        conn.execute("CREATE INDEX IF NOT EXISTS lab_imports_digest ON lab_imports(patient,digest)")


def _basename(name):
    return PurePosixPath((name or "").replace("\\", "/")).name


def _display_name(name, mime, uploaded_at, device_token):
    name = "".join(char for char in _basename(name) if char.isprintable())
    if device_token:
        name = name.replace(device_token, "[凭证]")
    name = confirmations.TOKEN.sub("[凭证]", name)
    name = re.sub(r"(?:Bearer[ _-]+[A-Za-z0-9_.~-]+|eyJ[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){2}|[A-Za-z0-9_-]{24,})",
                  "[凭证]", name, flags=re.I)
    stem = PurePosixPath(name).stem.replace("[凭证]", "").strip(" -_.")
    # Format only: a name with Chinese characters or at least two separated words was typed by a person; a camera
    # or app default (GENERIC_NAME) is replaced by a neutral label.
    separated_words = re.findall(r"\b[A-Z]?[a-z]{3,}\b", re.sub(r"[_.-]", " ", stem))
    human_readable = re.search(r"[\u3400-\u9fff]", stem) or len(separated_words) >= 2
    if human_readable and not GENERIC_NAME.fullmatch(stem):
        return name[:100]
    label = "化验单照片" if mime.startswith("image/") else DOCUMENT_LABELS.get(mime, "化验单文件")
    return f"{label}（{uploaded_at:%m-%d %H:%M}）"


def _valid_docx(content):
    with zipfile.ZipFile(BytesIO(content)) as archive:
        entries = archive.infolist()
        if not (0 < len(entries) <= MAX_DOCX_ENTRIES
                and sum(entry.file_size for entry in entries) <= MAX_DOCX_TOTAL
                and 0 < archive.getinfo("word/document.xml").file_size
                and all(entry.file_size <= MAX_DOCX_ENTRY
                        and entry.compress_type in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED)
                        and not entry.flag_bits & 1 for entry in entries)):
            return False
        # Stream each member to check the ZIP metadata and CRC with bounded working memory.
        for entry in entries:
            with archive.open(entry) as member:
                while member.read(64 * 1024):
                    pass
        return True


def _outbound(mime, content):
    filename = "report-" + uuid.uuid4().hex
    invalid = ledger.RuleError("invalid_argument", "不支持这种文件，请上传 JPG、PNG、PDF、Word 或文本文件。",
                               reason="unsupported_type")
    if mime == "application/pdf" and content.startswith(b"%PDF-"):
        return filename + ".pdf", mime, content
    if mime == "text/plain" and content and b"\0" not in content:
        return filename + ".txt", mime, content
    if mime == DOCX and content.startswith(b"PK\x03\x04"):
        try:
            if _valid_docx(content):
                return filename + ".docx", mime, content
        except (ValueError, KeyError, zipfile.BadZipFile, NotImplementedError, EOFError, zlib.error):
            pass
    if ((mime == "image/jpeg" and content.startswith(b"\xff\xd8\xff"))
            or (mime == "image/png" and content.startswith(document_pdf.PNG))):
        try:
            pdf = document_pdf.single_page(content, mime)
        except document_pdf.ConversionBusy as exc:
            raise ledger.RuleError("unavailable", "照片识别服务正忙，请稍后再试。",
                                   retry=True, reason="recognition_unavailable") from exc
        except (ValueError, zlib.error, struct.error) as exc:
            raise ledger.RuleError("invalid_argument", "这张照片打不开，请重拍一张。",
                                   reason="unreadable_photo") from exc
        return filename + ".pdf", "application/pdf", pdf
    if mime in ("image/jpeg", "image/png"):
        raise ledger.RuleError("invalid_argument", "这张照片打不开，请重拍一张。", reason="unreadable_photo")
    if mime in ACCEPT:
        raise ledger.RuleError("invalid_argument", "这个文件打不开，请检查文件后再上传。", reason="unreadable_document")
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
        page_text = "\f".join(snippets) if snippets and all(snippets) else ""
        pages = len(pages)
    else:
        page_text = ""
    pages = pages if type(pages) is int and pages > 0 else None
    if page_text:
        return page_text, pages
    keys = ("text", "recognized_text", "recognizedText", "extracted_text", "extractedText",
            "full_text", "fullText", "content", "markdown", "document_text", "ocr_text", "plain_text")
    for key in keys:
        if isinstance(value := payload.get(key), str) and value.strip():
            return value, pages
    for key in ("data", "result", "document", "extraction"):
        text, count = _recognized(payload.get(key))
        if text.strip():
            return text, count or pages
    return "", pages


def _unreadable(photo):
    if photo:
        return ledger.RuleError("invalid_argument", "照片上的字认不清，请重拍一张清晰的照片。", reason="unreadable_photo")
    return ledger.RuleError("invalid_argument", "文件里没有可识别的文字，请检查后再上传。", reason="unreadable_document")


async def _ocr(file, *, photo):
    timeout = _timeout("SUPERLINE_DOCS_TIMEOUT_S", 8.0)
    try:
        url = service_base("SUPERLINE_DOCS_BASE") + EXTRACT_PATH
        async with asyncio.timeout(timeout), httpx.AsyncClient(
            transport=docs_transport, timeout=timeout, trust_env=False,
        ) as client:
            filename, mime, content = file
            async with client.stream("POST", url, files={"file": (filename, content, mime)}) as response:
                if response.status_code == 504:
                    raise TimeoutError
                if response.status_code in (400, 415, 422):
                    raise _unreadable(photo)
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
                if not text.strip():
                    raise _unreadable(photo)
                if len(text) > MAX_TEXT:
                    raise ledger.RuleError("invalid_argument", "文件内容太长，请分成几份再上传。", reason="too_large")
                return text, pages
    except (httpx.TimeoutException, TimeoutError) as exc:
        raise ledger.RuleError("unavailable", "读取文字超时，请稍后再试。", retry=True, reason="ocr_timeout") from exc
    except (httpx.HTTPError, ValueError, RecursionError) as exc:
        raise ledger.RuleError("unavailable", "文字识别服务暂时不可用，请稍后再试。",
                               retry=True, reason="ocr_unavailable") from exc


async def _structure(request, text):
    from ..proxy import BUDGET_CODE, BUDGET_MESSAGE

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
            if response.status_code == 429 and response.json().get("error", {}).get("code") == BUDGET_CODE:
                raise ledger.RuleError(BUDGET_CODE, BUDGET_MESSAGE, reason=BUDGET_CODE)
            response.raise_for_status()
            output = response.json()["choices"][0]["message"]["content"]
            if not isinstance(output, str) or len(output) > MAX_TEXT:
                raise ValueError
        return await run_in_threadpool(lab_items.verified_items, text, output)
    except ledger.RuleError:
        raise
    except (httpx.TimeoutException, TimeoutError) as exc:
        raise ledger.RuleError("unavailable", "整理检验结果超时，请稍后再试。", retry=True, reason="model_timeout") from exc
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError, RecursionError) as exc:
        raise ledger.RuleError("unavailable", "检验结果整理服务暂时不可用，请稍后再试。",
                               retry=True, reason="model_unavailable") from exc


def _find(conn, patient, field, value):
    return conn.execute(f"SELECT * FROM lab_imports WHERE patient=? AND {field}=? ORDER BY rowid DESC LIMIT 1",
                        (patient, value)).fetchone()


def _status(row):
    if row["decision"]:
        return row["decision"]
    return ("expired" if row["expires_wall"] <= time.time()
            or row["validation_version"] != VALIDATION_VERSION else "pending")


def _reusable(row):
    return row is not None and _status(row) in ("pending", "confirm")


def _count_entries(entries):
    return sum(len(group) for group in entries.values())


def _receipt(row):
    if not row["result_json"]:
        return None
    result = json.loads(row["result_json"])
    receipt = result["receipt"]
    if "written_items" not in receipt:
        count = min(_count_entries(json.loads(row["entries_json"])), receipt["written"])
        receipt.update(written_items=count, derived_facts=receipt["written"] - count)
    if receipt["written_items"]:
        receipt["message"] = _written_message(receipt["written_items"], len(result.get("skipped_points", [])))
    return receipt


def _written_message(count, duplicates=0):
    return f"记下了 {count} 项化验结果" + (f"，{duplicates} 项之前记过" if duplicates else "")


def _payload(row):
    status = _status(row)
    items = json.loads(row["items_json"])
    writable = _count_entries(json.loads(row["entries_json"]))
    result = json.loads(row["result_json"] or "{}")
    skipped = {(item["date"], item["point"]) for item in result.get("skipped_points", [])}
    if "skipped_points" in result:
        writable = result["receipt"]["written_items"]
    for item in items:
        if "skipped_points" in result:
            item["recorded"] = item["writable"] and (item.get("date"), item.get("point")) not in skipped
            if item["writable"] and not item["recorded"]:
                item.update(writable=False, reason="already_recorded")
        if "flag" not in item:
            item.update(lab_flags.flag(item.get("value"), item.get("ref_range")))
        if status == "expired":
            item.update(writable=False, reason="expired")
        else:
            item.setdefault("reason", None)
    return {key: row[key] for key in ("doc_id", "proposal_id", "card_id")} | {
        "items": items, "unmatched": json.loads(row["unmatched_json"]),
        "writable_count": writable if status != "expired" else 0,
        "decision": row["decision"], "status": status, "receipt": _receipt(row),
    }


def enrich_card(patient, card, device_token):
    data = card["data"]
    source = data["source"] = data.get("source") or {}
    conn = db.connect()
    row = _find(conn, patient, "proposal_id", data["proposal_id"])
    upload = conn.execute("SELECT mime,created_at FROM uploads WHERE id=?", (row["doc_id"],)).fetchone() if row else None
    name = source.get("file_name")
    mime = upload["mime"] if upload else MIME_BY_SUFFIX.get(PurePosixPath(_basename(name)).suffix.lower(), "")
    stamp = datetime.fromisoformat(upload["created_at"] if upload else card["created_at"]).astimezone(clock.WALL_TZ)
    source["file_name"] = _display_name(name, mime, stamp, device_token)
    if row is None:
        return
    payload = _payload(row)
    data.update({key: payload[key] for key in ("items", "writable_count", "status", "receipt")})


def _persist(patient, digest, filename, mime, content, pages, parsed, uploaded_at):
    doc_id, proposal_id = "doc_" + uuid.uuid4().hex, ids.new_proposal()
    folder = CONFIG.home / "uploads"
    folder.mkdir(exist_ok=True, parents=True)
    path = folder / doc_id
    items, unmatched, entries = parsed
    writable_count = _count_entries(entries)
    try:
        with db.tx() as conn:
            row = _find(conn, patient, "digest", digest)
            if _reusable(row):
                return _payload(row)
            path.write_bytes(content)
            conn.execute("INSERT INTO uploads VALUES(?,?,?,?,?)",
                         (doc_id, patient, str(path), mime, clock.real.iso(uploaded_at)))
            card_id = store.create_card(patient, "confirm.labs", "看看认得对不对",
                                        {"proposal_id": proposal_id, "items": items, "writable_count": writable_count,
                                         "source": {"file_name": filename, "pages": pages}}, conn=conn)
            conn.execute("""INSERT INTO lab_imports(doc_id,patient,digest,proposal_id,card_id,items_json,unmatched_json,
                                                    entries_json,expires_wall,validation_version) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                         (doc_id, patient, digest, proposal_id, card_id, json.dumps(items, ensure_ascii=False),
                          json.dumps(unmatched, ensure_ascii=False), json.dumps(entries, ensure_ascii=False),
                          time.time() + DECISION_TTL, VALIDATION_VERSION))
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return {"doc_id": doc_id, "proposal_id": proposal_id, "card_id": card_id, "items": items, "unmatched": unmatched,
            "decision": None, "status": "pending", "writable_count": writable_count, "receipt": None}


async def process(request, filename, mime, content):
    from ..tools import request_lock

    if len(content) > MAX_UPLOAD:
        raise ledger.RuleError("invalid_argument", "文件超过 10 MB，请压缩或分开上传。", reason="too_large")
    uploaded_at = clock.real.now().astimezone(clock.WALL_TZ)
    patient = request.state.patient
    mime = (mime or "").split(";", 1)[0].strip().lower()
    if mime in ("", "application/octet-stream"):
        mime = MIME_BY_SUFFIX.get(PurePosixPath(_basename(filename)).suffix.lower(), mime)
    digest = hashlib.sha256(content).hexdigest()
    # The per-app lock avoids repeated upstream work. The transaction rechecks across processes.
    async with request_lock(request, patient, ("lab-upload", digest)):
        row = _find(db.connect(), patient, "digest", digest)
        if _reusable(row):
            return _payload(row)
        file = await run_in_threadpool(_outbound, mime, content)
        text, pages = await _ocr(file, photo=mime.startswith("image/"))
        items = await _structure(request, text)
        display_name = _display_name(filename, mime, uploaded_at, request.state.device_token)
        return _persist(patient, digest, display_name, mime, content, 1 if mime.startswith("image/") else pages,
                        items, uploaded_at)


def preview(patient, doc_id):
    conn = db.connect()
    row = _find(conn, patient, "doc_id", doc_id)
    if row is None:
        legacy = conn.execute("SELECT 1 FROM uploads WHERE patient=? AND id=?", (patient, doc_id)).fetchone()
        if legacy:
            raise ledger.RuleError("unavailable", "再发一次原单子吧。")
        raise ledger.RuleError("not_found", "这张单子找不到了，再发一次吧。")
    data = _payload(row)
    pending = data["status"] == "pending"
    return {"data": data, "cards": [row["card_id"]] if pending else []}


def _write_entries(conn, effects, patient, doc_id, entries, request_id):
    fact_ids, skipped_points = [], []
    written_items = 0
    for day, group in sorted(entries.items()):
        values = {point: item["value"] for point, item in group.items()}
        source = "\n".join(dict.fromkeys(item["source"] for item in group.values()))[:200]
        metadata = {point: {**{key: item[key] for key in ("unit", "qualifier", "report_flag") if key in item},
                            "reference_range": item.get("ref_range")} for point, item in group.items()}
        result = ledger.store_batch(conn, effects, patient, values, day, "lab", source_ref=doc_id,
                                    source_text=source, request_id=request_id if not fact_ids else None,
                                    lab_metadata=metadata, skip_existing=True)
        skipped = values.keys() & set(result["skipped"])
        skipped_points.extend({"date": day, "point": point} for point in values if point in skipped)
        written_items += len(values) - len(skipped)
        fact_ids.extend(result.get("recorded", []))
    if fact_ids:
        conn.execute("INSERT INTO committed_uploads(doc_id) VALUES (?)", (doc_id,))
    return fact_ids, written_items, skipped_points


def decide(patient, ref, decision, request_id):
    def operation(conn, effects):
        row = _find(conn, patient, "proposal_id", ref)
        if row is None:
            raise ledger.RuleError("not_found", "这张单子找不到了，再发一次吧。")
        if row["decision"] is not None:
            if decision == row["decision"]:
                return {**json.loads(row["result_json"]), "receipt": _receipt(row), "already": True}
            raise ledger.RuleError("confirm_invalid", "这张单子已经处理过了。")
        if _status(row) == "expired":
            raise ledger.RuleError("confirm_expired", "隔得太久了，再发一次单子吧。")
        fact_ids, details, written_items = [], {}, 0
        if decision == "confirm":
            entries = json.loads(row["entries_json"])
            if not _count_entries(entries):
                raise ledger.RuleError("invalid_argument", "这张单子上没认出能记的项目。")
            fact_ids, written_items, skipped = _write_entries(conn, effects, patient, row["doc_id"], entries, request_id)
            details["skipped_points"] = skipped
            if not written_items:
                details["status"] = "already_recorded"
        receipt = {"written": len(fact_ids), "written_items": written_items,
                   "derived_facts": len(fact_ids) - written_items, "fact_ids": fact_ids}
        result = {"decision": decision, "receipt": receipt, **details}
        conn.execute("UPDATE lab_imports SET decision=?,result_json=? WHERE doc_id=?",
                     (decision, json.dumps(result), row["doc_id"]))
        return result

    result = ledger.write(patient, request_id, "confirm_labs", operation,
                          arguments={"ref": ref, "decision": decision})
    if "written_items" not in result["receipt"]:
        row = _find(db.connect(), patient, "proposal_id", ref)
        if row:
            result["receipt"] = _receipt(row)
    count = result["receipt"]["written_items"]
    duplicates = len(result.get("skipped_points", []))
    if decision == "confirm" and "skipped_points" in result:
        row = _find(db.connect(), patient, "proposal_id", ref)
        result["items"] = _payload(row)["items"]
    if decision == "decline":
        result.update(status="declined", say="好，这张单子先不记。")
    elif result.get("status") == "already_recorded":
        result["say"] = (f"这张单子有 {duplicates} 项之前记过，这次没重复记。" if duplicates else
                         "这几天的化验之前记过了，这次没重复记。")
    elif count:
        message = _written_message(count, duplicates)
        result["receipt"]["message"] = message
        row = _find(db.connect(), patient, "proposal_id", ref)
        partial = row and any(not item.get("writable") for item in json.loads(row["items_json"]))
        if duplicates:
            result.update(status="partial", say=f"{message}。")
        elif result.get("duplicate") or result.get("already"):
            result.update(status="already_recorded", say=f"这张单子之前处理过，当时{message}。")
        elif partial:
            result.update(status="partial", say=f"{message}，其余的没记。")
        else:
            result.update(status="written", say=message)
    result["proposal_id"] = ref
    return result

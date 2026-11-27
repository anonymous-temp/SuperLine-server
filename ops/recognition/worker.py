"""Loopback Mandarin dictation and text extraction for the managed recognition gateway."""
import asyncio
import json
import os
import re
import subprocess
import tempfile
import uuid
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocketDisconnect
from vosk import KaldiRecognizer, Model, SetLogLevel

SetLogLevel(-1)
model = Model(os.environ["SUPERLINE_ASR_MODEL"])
prefix = "/inputbase/voice-input"
ocr_slots = asyncio.Semaphore(2)
MAX_TEXT = 150000


async def health(request):
    return JSONResponse({"ok": True, "provider": "superline-local", "realtime_provider": "vosk"})


async def speech(ws):
    await ws.accept()
    session = uuid.uuid4().hex
    async def emit(event, **fields):
        await ws.send_json({"type": event, "session_id": session, **fields})

    try:
        async with asyncio.timeout(180):
            if (await ws.receive_json()).get("type") != "start":
                return
            recognizer = await run_in_threadpool(KaldiRecognizer, model, 16000)
            committed, last = "", ""
            await emit("session.created")
            await emit("status", status="recording")
            while True:
                frame = await ws.receive()
                if frame["type"] == "websocket.disconnect":
                    return
                data = frame.get("bytes")
                if data is not None:
                    if len(data) % 2 or len(data) > 65536:
                        return
                    if await run_in_threadpool(recognizer.AcceptWaveform, data):
                        committed += json.loads(recognizer.Result())["text"].replace(" ", "")
                        text = committed
                    else:
                        text = committed + json.loads(recognizer.PartialResult())["partial"].replace(" ", "")
                    if text != last:
                        await emit("insert.replace", text=text)
                        last = text
                    continue
                event = json.loads(frame["text"]).get("type")
                if event == "stop":
                    result = await run_in_threadpool(recognizer.FinalResult)
                    await emit("insert.done", text=committed + json.loads(result)["text"].replace(" ", ""))
                return
    except (WebSocketDisconnect, TimeoutError, ValueError, AttributeError):
        pass
    finally:
        try:
            await ws.close()
        except (RuntimeError, WebSocketDisconnect):
            pass


def command(*args):
    result = subprocess.run(args, capture_output=True, check=True, timeout=18)
    return result.stdout.decode("utf-8", errors="replace")


def pdf_pages(src):
    info = command("pdfinfo", str(src))
    match = re.search(r"^Pages:\s+(\d+)$", info, re.MULTILINE)
    if not match or not 1 <= int(match[1]) <= 30:
        raise ValueError("page limit")
    text = command("pdftotext", "-layout", str(src), "-").split("\f")
    result = []
    for index in range(int(match[1])):
        page = text[index].strip() if index < len(text) else ""
        if not page:
            output = src.parent / "page"
            command("pdftoppm", "-f", str(index + 1), "-l", str(index + 1), "-scale-to", "2300",
                    "-singlefile", "-gray", str(src), str(output))
            page = command("tesseract", str(output) + ".pgm", "stdout", "-l", "chi_sim+eng").strip()
        result.append(page)
        if sum(map(len, result)) > MAX_TEXT:
            raise ValueError("text limit")
    return result


def extract_content(src, mime):
    if mime == "text/plain":
        return [src.read_text(encoding="utf-8-sig")]
    if mime == "application/pdf":
        return pdf_pages(src)
    if mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        with ZipFile(src) as z:
            item = z.getinfo("word/document.xml")
            if item.file_size > 20 * 1024 * 1024:
                raise ValueError("document limit")
            doc = ElementTree.fromstring(z.read(item))
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        return ["\n".join("".join(t.text or "" for t in p.iter(ns + "t")) for p in doc.iter(ns + "p"))]
    raise ValueError("unsupported type")


async def extract(request):
    if ocr_slots.locked():
        return JSONResponse({"error": "busy"}, status_code=503)
    async with ocr_slots:
        try:
            async with request.form(max_files=1, max_fields=0) as form:
                file = form["file"]
                if not file.size or file.size > 12 * 1024 * 1024:
                    return JSONResponse({"error": "size"}, status_code=413)
                with tempfile.TemporaryDirectory() as directory:
                    src = Path(directory) / "document"
                    with src.open("wb") as output:
                        while chunk := await file.read(65536):
                            output.write(chunk)
                    pages = await run_in_threadpool(extract_content, src, file.content_type)
            text = "\f".join(pages)
            if not text.strip() or len(text) > MAX_TEXT:
                raise ValueError("text size")
            return JSONResponse({"text": text, "pages": len(pages)})
        except (ValueError, OSError, subprocess.SubprocessError, ElementTree.ParseError, KeyError):
            return JSONResponse({"error": "unreadable"}, status_code=422)


app = Starlette(routes=[Route(prefix + "/health", health), WebSocketRoute(prefix + "/realtime", speech),
                        Route(prefix + "/documents/extract", extract, methods=["POST"])])

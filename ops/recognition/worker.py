"""Loopback Mandarin dictation and text extraction for the managed recognition gateway."""
import asyncio
import json
import os
import re
import subprocess
import tempfile
import uuid
from pathlib import Path
from threading import Lock
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

import numpy as np
from sherpa_onnx import OfflineRecognizer
from opencc import OpenCC
from rapidocr_onnxruntime import RapidOCR

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocketDisconnect
from vosk import KaldiRecognizer, Model, SetLogLevel

SetLogLevel(-1)
model = Model(os.environ["SUPERLINE_ASR_MODEL"])
model_dir = Path(os.environ["SUPERLINE_FINAL_ASR_MODEL"])
final_model = OfflineRecognizer.from_qwen3_asr(
    conv_frontend=str(model_dir / "conv_frontend.onnx"),
    encoder=str(model_dir / "encoder.int8.onnx"),
    decoder=str(model_dir / "decoder.int8.onnx"),
    tokenizer=str(model_dir / "tokenizer"),
    num_threads=2, max_new_tokens=128, temperature=0.0,
)
decoder_lock = Lock()
simplify = OpenCC("t2s")
scanner = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
speech_slots = asyncio.Semaphore(3)
prefix = "/inputbase/voice-input"
ocr_slots = asyncio.Semaphore(2)
MAX_TEXT = 150000


async def health(request):
    return JSONResponse({"ok": True, "provider": "superline-local", "realtime_provider": Path(os.environ["SUPERLINE_FINAL_ASR_MODEL"]).name})


def transcribe(pcm):
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
    if not samples.size or np.max(np.abs(samples)) < 0.0001:
        return ""
    with decoder_lock:
        stream = final_model.create_stream()
        stream.set_option("language", "Chinese")
        stream.accept_waveform(16000, samples)
        final_model.decode_stream(stream)
        return simplify.convert(stream.result.text.strip())


async def speech(ws):
    if speech_slots.locked():
        await ws.close()
        return
    async with speech_slots:
        await recognize(ws)


async def recognize(ws):
    await ws.accept()
    session = uuid.uuid4().hex
    async def emit(event, **fields):
        await ws.send_json({"type": event, "session_id": session, **fields})

    try:
        async with asyncio.timeout(180):
            if (await ws.receive_json()).get("type") != "start":
                return
            recognizer = await run_in_threadpool(KaldiRecognizer, model, 16000)
            committed, partial_prefix, last = "", "", ""
            pcm = bytearray()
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
                    pcm.extend(data)
                    boundary = await run_in_threadpool(recognizer.AcceptWaveform, data)
                    partial = ""
                    if boundary:
                        partial_prefix += json.loads(recognizer.Result())["text"].replace(" ", "")
                    else:
                        partial = json.loads(recognizer.PartialResult()).get("partial", "").replace(" ", "")
                    if len(pcm) >= 25 * 32000 or boundary and len(pcm) >= 15 * 32000:
                        committed += await run_in_threadpool(transcribe, bytes(pcm))
                        pcm.clear()
                        partial_prefix = ""
                        partial = ""
                        recognizer.Reset()
                    text = committed + partial_prefix + partial
                    if text != last:
                        await emit("insert.replace", text=text)
                        last = text
                    continue
                event = json.loads(frame["text"]).get("type")
                if event == "stop":
                    text = await run_in_threadpool(transcribe, bytes(pcm))
                    await emit("insert.done", text=committed + text)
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


def scan(page):
    words, _ = scanner(str(page))
    lines = []
    for box, text, _ in sorted(words or [], key=lambda w: (min(pt[1] for pt in w[0]), min(pt[0] for pt in w[0]))):
        top, bottom = min(pt[1] for pt in box), max(pt[1] for pt in box)
        centre = (top + bottom) / 2
        if not lines or abs(centre - lines[-1][0]) > max(1, min(bottom - top, lines[-1][1]) / 2):
            lines.append((centre, bottom - top, []))
        lines[-1][2].append((min(pt[0] for pt in box), text))
    return "\n".join(" ".join(text for _, text in sorted(words)) for _, _, words in lines)


def pdf_pages(src):
    info = command("pdfinfo", str(src))
    match = re.search(r"^Pages:\s+(\d+)$", info, re.MULTILINE)
    if not match or not 1 <= int(match[1]) <= 30:
        raise ValueError("page limit")
    text_file = src.parent / "text"
    command("pdftotext", "-layout", str(src), str(text_file))
    if text_file.stat().st_size > MAX_TEXT * 4:
        raise ValueError("text limit")
    text = text_file.read_text().split("\f")
    result = []
    for index in range(int(match[1])):
        page = text[index].strip() if index < len(text) else ""
        if not page:
            output = src.parent / "page"
            command("pdftoppm", "-f", str(index + 1), "-l", str(index + 1), "-scale-to", "1700",
                    "-singlefile", "-png", str(src), str(output))
            page = scan(output.with_suffix(".png"))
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
        except (ValueError, OSError, subprocess.SubprocessError, ElementTree.ParseError, KeyError, BadZipFile):
            return JSONResponse({"error": "unreadable"}, status_code=422)


app = Starlette(routes=[Route(prefix + "/health", health), WebSocketRoute(prefix + "/realtime", speech),
                        Route(prefix + "/documents/extract", extract, methods=["POST"])])

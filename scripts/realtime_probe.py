"""Measure one realtime call through the real public entry, stage by stage.

    SUPERLINE_PROBE_TOKEN_FILE=<file with a probe account's device token> \\
        python scripts/realtime_probe.py https://<public host> [sentence]

The sentence is spoken with the server's own speech relay (`/v1/audio/speech`, 24 kHz), sent at real time as 16 kHz
PCM, followed by silence until the reply ends. Printed: end of speech -> transcript, -> first reply audio, the tools
the call ran, and the two transcripts. The token is read from the file and never printed. The probe changes nothing
but the call's own record and whatever a tool the model chooses writes: use a probe account, not a patient's.
It imports no server code (it runs against the live process, not one of its own).
"""
import array
import asyncio
import base64
import json
import os
import sys
import time

import httpx
from websockets.asyncio.client import connect

BUILD = "107"
FRAME_MS = 20
SILENCE = b"\x00\x00" * (16000 * FRAME_MS // 1000)
WAIT_S = 30


def to_16k(pcm):
    """24 kHz to 16 kHz: every three samples become two (positions 0 and 1.5), as the relay does."""
    samples = array.array("h")
    samples.frombytes(pcm[:len(pcm) - len(pcm) % 6])
    out = array.array("h")
    for i in range(0, len(samples), 3):
        out.extend((samples[i], (samples[i + 1] + samples[i + 2]) // 2))
    return out.tobytes()


async def probe(base, token, sentence):
    headers = {"Authorization": f"Bearer {token}", "X-SuperLine-Build": BUILD}
    async with httpx.AsyncClient(timeout=30, trust_env=False) as http:
        boot = (await http.get(base + "/app/v1/bootstrap", headers=headers)).json()
        call = (boot.get("voice") or {}).get("realtime_call")
        if not call:
            print("FAIL bootstrap offers no realtime_call (build", BUILD, ")")
            return 1
        speech = await http.post(base + "/v1/audio/speech", headers=headers,
                                 json={"model": "superline-voice", "input": sentence, "voice": "stella", "response_format": "pcm"})
        speech.raise_for_status()
    pcm = to_16k(speech.content)
    marks, tools, heard, said = {}, [], [], []
    pending, responses = set(), []
    began = time.monotonic()
    async with connect(call["url"], additional_headers=headers, open_timeout=10, max_size=2**20, proxy=None) as ws:
        first = json.loads(await ws.recv())
        if first["type"] != "session.created":
            print("FAIL", first.get("error", {}).get("code", first["type"]), "(the app would use the ordinary call)")
            return 1
        await ws.send(json.dumps({"type": "session.update", "session": {
            "type": "realtime", "audio": {"input": {"format": {"type": "audio/pcm", "rate": 16000}}}}}))
        marks["ready"] = None
        done = asyncio.Event()

        async def speak():
            await asyncio.sleep(0)
            step = len(SILENCE)
            start = time.monotonic()
            for n, offset in enumerate(range(0, len(pcm), step)):
                await ws.send(json.dumps({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm[offset:offset + step]).decode()}))
                await asyncio.sleep(max(0.0, start + (n + 1) * FRAME_MS / 1000 - time.monotonic()))
            marks["speech_end"] = time.monotonic()
            while not done.is_set():
                await ws.send(json.dumps({"type": "input_audio_buffer.append", "audio": base64.b64encode(SILENCE).decode()}))
                await asyncio.sleep(FRAME_MS / 1000)

        async def listen():
            quiet_after = None  # a reply ended with no tool running: end unless another reply starts within 2.5 s
            while True:
                try:
                    frame = await asyncio.wait_for(ws.recv(), 0.5)
                except TimeoutError:
                    if quiet_after is not None and time.monotonic() >= quiet_after:
                        done.set()
                        return
                    continue
                event = json.loads(frame)
                kind, now = event["type"], time.monotonic()
                if kind == "response.created":
                    quiet_after = None
                if kind == "session.updated" and marks["ready"] is None:
                    marks["ready"] = now
                    sender.append(asyncio.create_task(speak()))
                elif kind == "conversation.item.input_audio_transcription.completed":
                    marks.setdefault("transcript", now)
                    heard.append(event.get("transcript", ""))
                elif kind == "superline.tool":
                    tools.append(f"{event['name']}:{event['state']}")
                    pending.add(event["name"]) if event["state"] == "running" else pending.discard(event["name"])
                elif kind == "response.created":
                    responses.append(now)
                elif kind == "response.output_audio.delta":
                    marks.setdefault("first_audio", now)
                elif kind == "response.output_audio_transcript.delta":
                    said.append(event.get("delta", ""))
                elif kind == "response.done" and "first_audio" in marks and not pending:
                    # A reply that announced a tool is followed by the reply with its result: wait briefly for one.
                    quiet_after = now + 2.5
                elif kind in ("error", "superline.call.ended"):
                    print("FAIL", json.dumps(event, ensure_ascii=False))
                    done.set()
                    return

        sender = []
        try:
            await asyncio.wait_for(listen(), WAIT_S)
        except TimeoutError:
            print("FAIL no spoken reply within", WAIT_S, "s")
        finally:
            done.set()
            for task in sender:
                task.cancel()

    # Measured from the end of the sentence; a reply that began before it (a pause read as the end) is negative.
    end = marks.get("speech_end") or marks.get("ready")
    def since(key):
        return f"{marks[key] - end:+.2f} s" if end and key in marks else "-"
    print(f"setup {marks['ready'] - began:.2f} s" if marks.get("ready") else "setup -")
    origin = "end of speech" if "speech_end" in marks else "session ready (the reply began before the sentence ended)"
    print(origin, "-> transcript", since("transcript"), "| -> first audio", since("first_audio"))
    print("tools", tools or "none")
    print("heard:", "".join(heard))
    print("said:", "".join(said))
    return 0 if "first_audio" in marks else 1


def main():
    if len(sys.argv) < 2 or not os.environ.get("SUPERLINE_PROBE_TOKEN_FILE"):
        print(__doc__)
        return 2
    with open(os.environ["SUPERLINE_PROBE_TOKEN_FILE"], encoding="utf-8") as stream:
        token = stream.read().strip()
    sentence = sys.argv[2] if len(sys.argv) > 2 else "帮我查一下北京明天的天气。"
    return asyncio.run(probe(sys.argv[1].rstrip("/"), token, sentence))


if __name__ == "__main__":
    sys.exit(main())

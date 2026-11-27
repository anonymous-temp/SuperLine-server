# Recognition

The application origin provides authenticated WSS at `/inputbase/voice-input/realtime` and HTTPS uploads at `/app/v1/uploads`. The edge must pass the WebSocket upgrade. Health at `/inputbase/voice-input/health` reports the upstream status. The public edge has no raw document extraction route.

`SUPERLINE_RECOGNITION_BASE` and `SUPERLINE_DOCS_BASE` are the private speech and extraction origins. Both accept verified HTTPS or a loopback address and default to `http://127.0.0.1:18454`. To use the original company engines, point them to the company TLS endpoint or to the local port of an SSH tunnel terminating on the recognition host. The application never forwards the device bearer to either engine.

The supplied loopback worker performs Mandarin streaming recognition using Vosk and extracts existing PDF text, scans Chinese and English pages with Tesseract, and reads text and Word documents. On Ubuntu install `tesseract-ocr`, `tesseract-ocr-chi-sim`, `tesseract-ocr-eng` and `poppler-utils`. Put worker.py, a Python virtual environment with requirements.txt, and the extracted model in `/opt/superline-recognition/`. Install the supplied systemd service and run it as its dynamic user.

Download the [Vosk small Chinese 0.22 model](https://alphacephei.com/vosk/models/vosk-model-small-cn-0.22.zip) over HTTPS and check SHA-256 `3af8b0e7e0f835ae9d414ce5df580237a3cfb08d586c9fbbb0f7ff29ad5b14ba` before extraction. Test a synthetic dictation through `insert.done` and upload a synthetic scanned document before a provider switch. A speech connection is owned by one enrolled device account at a time.

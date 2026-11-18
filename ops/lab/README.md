# Lab and production ops scripts (Super-Line campaign, 2026-11-18)

No secrets live here; scripts read tokens from `/root/superline/secrets/` on the lab and never print them.

| Script | Where it runs | What |
|---|---|---|
| `deploy.sh [ref]` | dev box | ship `git archive <ref>` of this repo to the lab, install, (re)start systemd `superline` on :8791 |
| `buildd.py` | lab (systemd `superline-buildd`, 127.0.0.1:18800) | remote Android compile/test service; returns failed JUnit tests |
| `labbuild <lane> <task> [props]` | dev box, app worktree root | client for buildd through `tunnel.sh` (local 18800) |
| `release_build.sh` | lab | build the managed APK with the real device token (lane `release`) |
| `rotate_device_token.sh` | lab | replace 周叔's device token (then rebuild the APK) |
| `android-up.sh` | lab | redroid bring-up: binder, start, boot wait, keep-awake, accessibility, **lmkd stub** (do not just stop lmkd: AMS deadlocks and the watchdog kills system_server) |
| `lmkd_stub.py` | lab | host-side lmkd stand-in on the container's /dev/socket/lmkd |
| `shot.py`, `page_shots.sh`, `line_shots.sh` | lab | headless Chromium screenshots (software WebGL) |
| `live_check.py` | lab | MCP/app smoke against the running server |
| `prod-hashcheck.sh`, `prod-flip-plan.sh`, `prod-flip-apply.sh` | Tencent production host | how `OPEN_SCIENCE_AGENT_MEMORY_API_INTERNAL_USERS=superline-svc` was added (hash check → plan on a candidate .env → apply, web container only) |

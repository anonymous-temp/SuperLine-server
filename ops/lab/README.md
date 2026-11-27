# Lab and production ops scripts (Super-Line campaign, 2026-11-18)

No secrets live here; scripts read tokens from `/root/superline/secrets/` on the lab and never print them.

| Script | Where it runs | What |
|---|---|---|
| `deploy.sh [ref]` | dev box | ship `git archive <ref>` of this repo to the lab, install, (re)start systemd `superline` on :8791 |
| `buildd.py` | lab (systemd `superline-buildd`, 127.0.0.1:18800) | remote Android compile/test service; returns failed JUnit tests |
| `labbuild <lane> <task> [props]` | dev box, app worktree root | client for buildd through `tunnel.sh` (local 18800) |
| `release_build.sh` | lab | build and verify signed public APKs with per-installation enrollment |
| `rotate_device_token.sh` | lab | rotate a private pilot device credential |
| `android-up.sh` | lab | redroid bring-up: binder, start, boot wait, keep-awake, accessibility, **lmkd stub** (do not just stop lmkd: AMS deadlocks and the watchdog kills system_server) |
| `lmkd_stub.py` | lab | host-side lmkd stand-in on the container's /dev/socket/lmkd |
| `shot.py`, `page_shots.sh`, `line_shots.sh` | lab | headless Chromium screenshots (software WebGL) |
| `live_check.py` | lab | MCP/app smoke against the running server |
| `prod-hashcheck.sh`, `prod-flip-plan.sh`, `prod-flip-apply.sh` | Tencent production host | how `OPEN_SCIENCE_AGENT_MEMORY_API_INTERNAL_USERS=superline-svc` was added (hash check → plan on a candidate .env → apply, web container only) |
| `nginx-superline.conf` | lab `/etc/nginx/sites-available/superline` | public HTTPS entry `https://85.189.66.192` → `127.0.0.1:8791` (buffering off for SSE/long polls; forwarded headers the server trusts only from 127.0.0.1); `/dl/<random>/` serves the test APK (segment in `/root/superline/secrets/dl-path`, no listing). nginx must not listen on :80 |
| `superline-certbot.cron` | lab `/etc/cron.d/superline-certbot` | Let's Encrypt short-lived (6-day) IP certificate via `/opt/certbot` (certbot 5.8, `--ip-address`, profile `shortlived`, standalone on :80); deploy hook `/etc/letsencrypt/renewal-hooks/deploy/superline-nginx.sh` reloads nginx |

Legacy lab server environment (`/root/superline/server.env`, besides the unit's defaults): `SUPERLINE_PUBLIC_BASES=https://85.189.66.192,http://172.17.0.1:8791` (per-request public origin), `SUPERLINE_MATCH_PROJECT_PER_JOB=1` (one platform project per trial check until the platform's cross-study egress fix is live), `FORWARDED_ALLOW_IPS=` (uvicorn must not rewrite the peer; the app trusts forwarded headers only from 127.0.0.1). `release_build.sh` builds for `SUPERLINE_APK_BASE` (default the HTTPS entry).

## Upstream adoption

The maintainer's user timer runs `prepare-upstream.sh` every six hours against the Android checkout. It checks the whole upstream main branch, including voice and plugin changes. When new changes merge cleanly, the script creates an `upstream-review/<released>-<upstream>` branch with both commit histories. Conflicts appear in `journalctl --user -u superline-upstream`. Build and test the candidate with the medical layer, then sign and publish the next version. The release branch, current worktree and public downloads only change at release.

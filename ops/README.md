# Super-Line operations

## Public accounts

New installations send a locally generated `sl2.` bearer to `POST /app/v1/enroll`. The same bearer can retry enrollment
without spending quota or creating another patient. Previously bound R18 `sl1.` installations retain their accounts.
The server no longer uses the private grant or a reserved list to allocate a patient.

| Environment variable | Default | Purpose |
| --- | --- | --- |
| `SUPERLINE_ENROLLMENT_ENABLED` | `1` | Set to `0` to halt new accounts during an incident. |
| `SUPERLINE_ENROLLMENT_PER_IP_HOUR` | `10` | Limit registrations from a single source, while allowing shared networks. |
| `SUPERLINE_ENROLLMENT_PER_DAY` | `1000` | Bound daily storage and downstream workload across all sources. |
| `SUPERLINE_RECOVERY_PER_IP_HOUR` | `20` | Limit attempts to enumerate recovery codes from one source. |
| `SUPERLINE_RECOVERY_PER_CODE_HOUR` | `5` | Slow attempts against the same code across multiple sources. |

The limits use UTC clock hours and days. Requests that hit a quota return a reason and `Retry-After`. Successful
enrollments increment the source and global counts. Recovery attempts count toward the source limit, with well-formed
codes also counted by hash. The database `account_limits` table stores active-window counters. For denial totals by reason
use `SELECT key, count FROM account_limits WHERE kind='denied' AND expires>unixepoch();`. The forwarded address has to come
from the trusted reverse proxy. The lab nginx instance appends its observed peer to `X-Forwarded-For`, and the server's
Uvicorn instance trusts its loopback peer by default.

`GET /app/v1/account/recovery-code` reads the current code and creates one if needed. `POST` rotates it.
Both responses use `Cache-Control: no-store`. On the first read of a pre-upgrade account, the server issues a
displayable code and keeps the older hash valid until rotation or transfer. Successful transfer rotates the code
and revokes the previous installation and its signed patient page links. Back up the mode-0600
`account-recovery.key` file from `SUPERLINE_SECRETS_DIR` with the operator secrets. The service creates it
on first use and uses it to decrypt the recovery codes in the database.
A confirmed deletion disables normal access immediately. The client can retry the same deletion request until it reports
`deleted`. The service resumes pending deletions after a restart and retries transient platform memory failures.

## Sign-in by mobile number

Off by default: with no provider, `GET /app/v1/auth/methods` and bootstrap say `"sms": false`, the app shows the
recovery-code first-run page, and the SMS routes answer `503 sms_unavailable`. The routes and their replies are in
`docs/contracts/08-app-and-web.md` (Accounts and sign-in). To switch it on, set in `/etc/superline/server.env`:

| Environment variable | Default | Purpose |
| --- | --- | --- |
| `SUPERLINE_SMS_PROVIDER` | `disabled` | `tencent` (Tencent Cloud SMS) or `aliyun` (Alibaba Cloud SMS). Any other value stops the service at start. |
| `SUPERLINE_SMS_SIGN_NAME` | | The approved signature text (签名内容), not its id. |
| `SUPERLINE_SMS_TEMPLATE` | | The approved verification template: Tencent `TemplateId`, Alibaba `TemplateCode`. |
| `SUPERLINE_SMS_TEMPLATE_PARAMS` | `code` | What fills the template, in order: `code`, or `code,minutes` (minutes = 5). Tencent fills `{1}`, `{2}` in this order; Alibaba fills `${code}` and `${minutes}` by name. |
| `SUPERLINE_SMS_APP_ID` | | Tencent only: `SmsSdkAppId` of the SMS application. |
| `SUPERLINE_SMS_REGION` | `ap-guangzhou` | Tencent only: `X-TC-Region`. |
| `SUPERLINE_SMS_PER_NUMBER_HOUR` | `5` | Codes texted to one number per UTC hour. |
| `SUPERLINE_SMS_PER_NUMBER_DAY` | `10` | Codes texted to one number per UTC day. |
| `SUPERLINE_SMS_PER_DEVICE_HOUR` | `5` | Codes one installation may ask for per hour. |
| `SUPERLINE_SMS_PER_IP_HOUR` | `20` | Codes asked for from one source address per hour. |
| `SUPERLINE_SMS_PER_DAY` | `2000` | All codes per UTC day: the bound on the provider bill. |
| `SUPERLINE_SMS_VERIFY_PER_IP_HOUR` | `30` | Code checks from one source address per hour. |

Credentials go in `SUPERLINE_SECRETS_DIR`, mode 0600, as one JSON object per provider:
`sms-tencent.json` = `{"secret_id": "…", "secret_key": "…"}` (a CAM key allowed `sms:SendSms`), or
`sms-aliyun.json` = `{"access_key_id": "…", "access_key_secret": "…"}` (a RAM user allowed `dysms:SendSms`).
After writing the file, check `GET /api/v1/health` (operator): `sms.ready` must be true; otherwise `sms.problem` names
the missing setting or the malformed file (never a value). Then send one code to a real phone through the app.

The service keeps no phone number. It writes `account-phone.key` (32 random bytes, mode 0600) to the secrets directory
on first use and stores an HMAC of each number under it, with a masked form (`138****1234`) for display; codes are
stored as an HMAC too. Back this key up with `account-recovery.key`: without it no bound number can sign in, and the
service turns SMS sign-in off rather than make a new key while numbers depend on the old one.
Each send and check writes an `sms_send` / `sms_verify` line to the audit log with its outcome (`sent`, `failed` with
the provider's error code, a refusal reason, `created`, `signed_in`, `bound` …) and no number or code. Refusals are
also counted by reason in `account_limits` (`kind='denied'`, keys `sms_*`), as above.

The privacy policy shows its paragraph on phone numbers and names the provider only while SMS sign-in is available,
without a new `LEGAL_VERSION`; the release that switches a provider on should also bump the legal version (and
`legal_version` in the release manifest).

## Lab release

The first R19 release uses a stable release certificate and installs as `com.superline.mobile`. The R18 lab APK uses
`com.superline.mobile.dev`. Build an R18 migration APK with the original debug key and private distribution grant so
existing users can open the account screen and copy a recovery code with their original credential. They can then open
the public APK alongside it and use the recovery code to move their account. The public build uses no shared token.

Install the reviewed `ops/lab/buildd.py` to `/root/superline/buildd.py` and restart `superline-buildd` when its queue is
idle. Run `ops/lab/init_release_signing.sh` on the lab once. Back up the restricted signing key and its properties using
the operator's secret storage. Keep the build endpoint private and submit only trusted source tarballs.

Run `/root/superline/release_build.sh /path/to/source.tar.gz` after the app merge. It asks buildd for the signed release
variants and verifies their signatures. The input archive has the app repository files at its root, including `gradlew`.
The lab supplies the bundled runtime asset from its build seed.

## Backups and logs

Install the distro `logrotate` package if it is absent. Run `sudo ops/install.sh` on the lab, then check
`systemctl list-timers superline-backup.timer`. The timer runs daily at 03:00 UTC. It uses SQLite's online backup API, checks
the copy, publishes it gzip-compressed (`superline-<UTC>.db.gz`, about a quarter of the database) and expires snapshots older
than `--keep-days` (default 7) after a successful backup. Restore with `gunzip -c <snapshot> > superline.db` while the service is stopped. The installer also
enables daily rotation of the app audit log via the distro logrotate timer. Server stdout and stderr go to journald.

The public `/healthz` returns `ok`, `server_time` and `today`. Use the operator-authenticated
`GET /api/v1/health` for the integration modes, simulation rate, `disk_free_bytes` on the database volume,
`db_size_bytes` for the database file, and `last_backup_at`
in UTC. It reports a null timestamp until the first successful snapshot. Check space for seven days of snapshots and the
next in-progress copy before enabling the timer. Historical copies and audit logs age out on their retention schedules.

## Population start and state file

A start restores the simulated population from `population.npz` and the `transitions` table. Replaying the whole table
took 85–96 s in production on 2026-12-01 (7.5 M rows) and grows every day. The service therefore keeps
`population-state.npz` in `SUPERLINE_HOME`: the restored state at one transitions rowid, about 40 MB at 400,000
patients. A start loads it and replays only the rows written after it, in well under a second on the lab.

| Environment variable | Default | Purpose |
| --- | --- | --- |
| `SUPERLINE_POP_SNAPSHOT` | `1` | `0` turns the file off: every start replays the whole table and nothing is written. |
| `SUPERLINE_POP_SNAPSHOT_HOURS` | `6` | Hours between periodic writes; a write is skipped when nothing changed. `0` keeps only the shutdown write. |

The file is written on every clean shutdown (`systemctl restart` and `stop`), every `SUPERLINE_POP_SNAPSHOT_HOURS`, and
30 seconds after a start that had to replay the whole table. The first start after installing this release has no file
yet, so it is slow once; the file exists 30 seconds later. A write copies the changed columns under the population lock
(about 50 ms at 400,000 patients) and writes them in a background thread to a temporary file that is synced and renamed.
Leftover `population-state.npz.*.tmp` files from a killed writer are removed on start.

A start ignores the file and replays the whole table, giving the reason, when the file is missing, unreadable or from
another format or replay code; `population.npz` was regenerated or the population size or seed changed; the database is
another or a recreated one; the database was restored from an older backup or vacuumed, or rows below the file's rowid
were reused; or the purge log was pruned past the file. Deleting the file is always safe. Deleted transitions (operator
reseed, account deletion, `scripts/purge_patient.py`) are recorded by a trigger in `population_purges`, and the next start
rebuilds those patients from the baseline and their remaining rows. The file is not part of the database backup and
does not need to be.

Each start writes one audit record to `var/logs/superline.log`: `kind` `population_start`, `path` (`snapshot` or
`replay`), `reason` for a replay, `seconds` for the whole population start, `restore_seconds`, `tail_rows` and
`covered_rowid`. Each write records `kind` `population_snapshot` with `reason` (`periodic` or `shutdown`), `outcome`
(`written`, `unchanged` or `failed`), `seconds`, `copy_ms`, `bytes` and `covered_rowid`. A full replay with the file
enabled is also logged as a warning to journald. Check after a deploy with `grep '"population_' var/logs/superline.log | tail`.

## Public launch and subsequent APK releases

Install the checkout with its pinned dependencies, including Segno for the local QR encoder. Configure
`SUPERLINE_PUBLIC_BASE` and, when needed, `SUPERLINE_PUBLIC_BASES` for the public HTTPS origin and any
separately allowed internal origin. Keep the application listener reachable only through the intended proxy
or tunnel. Forward the public host and scheme and the verified client address from nginx. Configure Uvicorn's
`FORWARDED_ALLOW_IPS` for the actual trusted peer on the application host, and verify distinct public client
addresses before opening enrollment. Do not trust arbitrary incoming forwarding headers.

- Serve the signed APK from nginx's `/download/` location before handing other routes to the app.
  Configure `application/vnd.android.package-archive`. Use the same HTTPS origin as the product page.
- Put `super-line.mp4` and `super-line-poster.jpg` in the running checkout's `web/site/`. The landing page
  shows a placeholder until the video is present. When nginx serves both assets directly, verify them at the public edge and set `SUPERLINE_SITE_MEDIA_AT_EDGE=1`.
- Copy and fill `data/release.json` with the exact APK version name and code, oldest supported code, published
  path such as `/download/superline-1.0.1.apk` (or its absolute URL on an allowed origin), `sha256sum`,
  byte count, release notes and offset-aware publication timestamp. Write the file atomically. Set
  `SUPERLINE_RELEASE_MANIFEST` to keep that file in persistent storage across checkout switches.
  `legal_version` must match `/legal/version`. Until the manifest is complete, `/app/v1/version`
  returns `503 release_unavailable` and the public download button is absent.
- Back up SQLite before deployment. Startup creates the appointment, feedback and budget tables
  automatically. Review existing intended test accounts and add the boolean `simulated_hospital`
  profile row only to those accounts, without reseeding existing records. The `lung-demo` seed grants it
  automatically for new seeded profiles. To preserve existing records, the operator can use a local,
  parameterized call to `profile.put(patient, "simulated_hospital", True, "operator")` after verifying
  the account. Unentitled accounts' prior simulated bookings no longer reserve capacity or generate reports.
- For the production data paths documented in the privacy policy, configure the platform adapters and
  credentials for EviMed and DeepSeek. The device opens its authenticated speech socket on the HTTPS application origin. The public upload
  endpoint accepts each device's own files. Configure the private recognition workers using the
  [recognition deployment notes](recognition/README.md). Install and verify the daily seven-day backup rotation on the application host. Verify that nginx access logs containing IP addresses expire after seven days on every public proxy.

| Environment variable | Default |
| --- | ---: |
| `SUPERLINE_MODEL_ACCOUNT_DAILY_TOKENS` | 1000000000000 (no practical cap; owner 2026-12-01) |
| `SUPERLINE_MODEL_GLOBAL_DAILY_TOKENS` | 1000000000000 |
| `SUPERLINE_MODEL_CACHED_WEIGHT` | 0.1 |
| `SUPERLINE_TRIAL_DAILY_LIMIT` | 1000000 |
| `SUPERLINE_VOICE_FINAL` | `deepseek`: the final text of an utterance comes from DeepSeek's speech API, the private recogniser is the fallback. `local` keeps it on the private recogniser (about twice the speech length on this host). |
| `SUPERLINE_FEEDBACK_PER_ACCOUNT_HOUR` | 5 |
| `SUPERLINE_FEEDBACK_PER_IP_HOUR` | 30 |
| `SUPERLINE_REALTIME_ENABLED` | `1`: build 107 and later are offered the realtime call (`voice.realtime_call` in bootstrap) when the secret file `dashscope.key` exists. `0` keeps every phone on the ordinary call. |
| `SUPERLINE_REALTIME_MODEL` | `qwen3.8-omni-flash-realtime`. Live relay 2026-12-02 (persona, snapshot, 33 tools, spoken input): qwen3.5-omni-flash-realtime said it had set a reminder and noted a cough without calling any tool; qwen3.8-omni-flash-realtime called reminder_set, ledger_add and web_search and spoke the results, first audio 2.9–3.5 s after the end of speech including the tool. |
| `SUPERLINE_REALTIME_UPSTREAM` | `wss://dashscope.aliyuncs.com/api-ws/v1/realtime` (the model is added as `?model=`). |
| `SUPERLINE_REALTIME_TURN_DETECTION` | `server_vad`; `semantic_vad` or `semantic_vad_ec` (qwen3.8, better barge-in); `none` leaves turns to the phone. |
| `SUPERLINE_REALTIME_SILENCE_MS` | 500 (silence that ends a turn under `server_vad`). |
| `SUPERLINE_REALTIME_VOICE` | empty: the model's default voice. `Cherry` is refused by qwen3.5; `Ethan` and `Tina` are accepted. |
| `SUPERLINE_REALTIME_ASR_MODEL` | `qwen3-asr-flash-realtime` (the transcript of what the person says). |
| `SUPERLINE_REALTIME_MAX_S` | 1800: longest call. |
| `SUPERLINE_REALTIME_IDLE_S` | 60: a call whose phone sent nothing at all for this long is closed (a live phone sends audio 50 times a second). |
| `SUPERLINE_REALTIME_MAX_SESSIONS` | 50: calls at once across all accounts (one per account; a new call from the same account replaces the old). |
| `SUPERLINE_REALTIME_TOOL_TIMEOUT_S` | 25: a server tool in a call answers "timeout" after this; a write already started still finishes. |
| `SUPERLINE_REALTIME_CANCEL_ON_SPEECH` | `1`: when the person starts speaking, the relay cancels the reply in flight upstream. |

The realtime call opens a WebSocket at `/v1/realtime`, so every public nginx entry needs the `location = /v1/realtime`
block in [the design note](../docs/design/realtime-call.md#nginx) (the catch-all `location /` sends no Upgrade
header). Its audit line (`kind: realtime_call`) keeps the outcome, duration, tool names and turn counts, never words.
Call transcripts (`realtime_calls`) are kept seven days for the app to copy into its conversation.

The model quota charges uncached input and output at full weight and cached input at the configured weight.
Model quota and trial starts reset at midnight in Asia/Shanghai. Trial confirmations that dispatch a
new upstream request count toward the trial limit.
`GET /api/v1/usage` adds `today_budget` with per-account and global usage and in-flight reservations.
A request that cannot fit in the remaining allowance receives HTTP 429. The proxy reserves conservatively
before dispatch and reconciles with the reported usage. If a call may have incurred charges without a usage
receipt, including interruption or a restart, the reservation is charged. Feedback uses fixed UTC hours.
The operator can review the latest submissions at `/admin/feedback`. Account deletion removes patient-owned
appointments, feedback and usage rows. The global counter remains aggregate for the full day.

## Public entries (2026-12-02)

- **Beijing (primary):** `https://82.156.128.153:9334`, nginx site `ops/tencent/nginx-superline-entry.conf` on the
  application host (TLS with the host's IP certificate, renewed by `evimed-certbot-renew`; access log without query
  strings, kept 7 days by `ops/tencent/superline-entry.logrotate`; `ufw allow 9334/tcp`; the cloud security group was
  opened by the owner). `SUPERLINE_PUBLIC_BASE` points here, so bootstrap advertises it as `api_base` and installed apps
  (1.0.2 and later) move to it after verifying the same account answers there.
- **Overseas (fallback, downloads):** `https://85.189.66.192` on the lab host, reverse-tunnelled to the service
  (`ops/lab/nginx-superline.conf`). It keeps serving `/download/` and `/static/site/` (the Beijing entry redirects those
  two paths there: the application host's outbound bandwidth is small and shared) and answers apps that still use it.
- `SUPERLINE_PUBLIC_BASES` lists both entries plus the cloud phone's `http://172.17.0.1:8791`; `SUPERLINE_VOICE_BASE` is
  unset, so the voice socket follows whichever entry the phone uses.
- The overseas entry depends on `superline-tunnel` (systemd on the application host, `ssh -R 18791` to the lab as user
  `sltunnel`). On 2026-12-02 it restart-looped with `remote port forwarding failed for listen port 18791`: the lab still
  held the previous session. The lab's sshd now drops a dead `sltunnel` session after 45 s
  (`/etc/ssh/sshd_config.d/60-sltunnel.conf`); check with `systemctl is-active superline-tunnel` and
  `curl https://85.189.66.192/app/v1/version`.
- The application host's outbound bandwidth is shared with other products: on 2026-12-02 another product's transfer took
  ~2 MB/s and Beijing downloads fell to ~25 KB/s. A slow download there is not a SuperLine fault; the overseas copy is the
  fallback.

## Cloud phone executors (R25, P0)

Cloud errands (`docs/design/cloud-local-phones.md`, routes in `docs/contracts/08-app-and-web.md`) let a person's chat run a
step that needs no login on a cloud phone. They are offered to person apps of build 106 and later while
`SUPERLINE_CLOUD_ERRANDS=1` (default; `0` switches them off at once) and at least one executor is enrolled. Each step may run
`SUPERLINE_ERRAND_STEP_LIMIT_S` seconds (default 600, between 60 and 3600) from assignment; one step per executor, at most five
queued. With no executor online (seen in the last 90 s) a new step is refused and runs on the person's phone instead.

An executor is a **service account** the operator creates; the cloud phone's app takes it over with the printed recovery code.
Run on the application host with the service's environment (the command refuses to run without the service database, so it
never creates a stray one):

```bash
# as root: server.env is root-only, and SUPERLINE_HOME / SUPERLINE_SECRETS_DIR come from the systemd unit, not from it
cd /srv/superline/server/current
sudo -u superline env SUPERLINE_HOME=/srv/superline/var SUPERLINE_SECRETS_DIR=/srv/superline/secrets \
  $(grep -v '^#' /etc/superline/server.env | grep -v '^$' | xargs) /srv/superline/venv/bin/python -m superline executor create --label 云手机一号
# executor account P4xxxxx (云手机一号)
# recovery code XXXX-XXXX-XXXX-XXXX  — enter it on the cloud phone's first-run page (用恢复码找回)
… python -m superline executor list            # account, label, when it was last seen, the step it holds
… python -m superline executor remove P4xxxxx  # stop using it (a step it holds fails with executor_removed)
```

To put the cloud phone's app into executor mode: in SuperLine on the cloud phone open 账号 › 退出登录 (or
`adb shell pm clear com.superline.mobile`), open SuperLine again, agree to the terms and choose 用恢复码找回 with the code. The
next bootstrap carries `executor` and turns the medical layer off; the app logs `SuperLineCloud: executor mode on` and polls
its inbox. Keep SuperLine open on the cloud phone's screen (its steps run on a virtual display; a backgrounded app may not start
its task service). `executor list` then shows `seen 0 s ago`.

The executor holds no patient data: a step brings only the goal and title the person's chat model wrote, plus the server's
brief and limits. After each step the app deletes the step's conversation record and workspace and clears the built-in
browser's cookies and web storage. Not reset in P0: apps the step opened (Mika keeps them behind the main screen), the
browser's HTTP cache, and Mika's own run records of the last runs (step logs and screenshots, pruned by Mika); P1 resets from
a clean snapshot. The executor's model calls are charged to its own account; whether it sends screenshots to the model is its
`vision` entry in `model-policy.json`. Frames of the cloud screen go to the server only while the person's small window shows
them (about one JPEG a second, longest edge 480 px) and are kept in memory, latest only.

### End-to-end check (lab cloud phone + a second phone)

1. Server: deploy this build; `executor create --label 云手机一号`; note the account and code.
2. Cloud phone: put SuperLine (build 107) into executor mode as above; `executor list` shows it seen within seconds.
3. Second phone: SuperLine build 107 signed in to an ordinary account (not a demo account). Its bootstrap now carries
   `cloud_errands` (check with `GET /app/v1/bootstrap` and `X-SuperLine-Build: 107`, or simply go on).
4. On the second phone say: 「帮我在美团外卖找评分高的烤串店，挑一家我确认后下单」. Expected: the chat answers in one line and a
   task row appears whose line reads 「在云手机上…」 (queued: 「云手机正忙，前面还有 N 件，轮到就开始」); the small window shows the cloud phone's
   screen within a few seconds; the second phone's own screen stays free (no virtual display, its apps untouched).
5. Watch the cloud phone: the task runs in the mobile web (the built-in browser) and stops before any login. Close the small
   window on the second phone, then reopen it: frames stop and resume (`frame` requests stop in the audit log while closed).
6. When the step ends the chat shows the comparison (the handover's summary and the shops found) and asks which one. Answer
   「第一家」. Expected: a local task starts on the second phone whose goal opens that shop (the handover's link, or its path)
   in the person's own 美团 app, fills the cart and stops at the payment confirmation, which the person gives or declines.
7. Stop: start another cloud step and say 「停下」 (or tap the task row › 停止任务). The row ends as 「云手机上那一步停了。」, the
   cloud phone's task stops within seconds, and `executor list` shows no step held.
8. Unavailable: `executor remove` the account (or close SuperLine on the cloud phone for 2 minutes) and repeat step 4: the
   step runs on the second phone and the chat says 「云手机现在用不了，这一步改在用户自己的手机上办…」.
9. Record per step: time on each side (row start → handover, local start → payment page), the step counts, and whether the
   local step landed on the right shop page. Then `executor create` again if step 8 removed it.

### The production cloud phone (Wuying, Beijing)

Since 2026-12-03 the only executor is **云手机二号** on a rented Alibaba Wuying cloud phone (instance
`acp-acm4bxo5707wjnqv8`, group `ag-acm4bxo5707wetnqz`, region cn-beijing; Android 12, arm64 + 32-bit, 2 CPU / 4 GB, shared
5 Mbps uplink measured at 5.8 Mbps, 6.6 ms to Tencent). The lab redroid's executor was removed: it sits abroad (domestic sites
redirect or ask for login) and its app was killed in the background beside the person app. It is managed through the
eds-aic OpenAPI (endpoint `eds-aic.cn-shanghai.aliyuncs.com`) with a RAM key allowed `eds-aic:*`; its **remote commands run
as root**. A shared-network instance has no public adb, no `su` for apps and Wi-Fi off, so none of the app's three ways of
starting its phone helper (wireless debugging, a computer over USB, root) is available. Instead:

- `ops/cloudphone/Drop.java`, built to a dex with `d8` on the lab (`/root/superline/dropper/`) and kept at
  `/data/local/tmp/drop.dex`, turns a root remote command into shell (uid 2000, SELinux context unchanged `u:r:shell:s0`)
  and runs the app's own `usb-start.sh` from a root-made copy, because shell lacks `ext_data_rw` for the original.
- `ops/cloudphone/sl-keepalive.sh` (on the phone at `/data/local/tmp/sl-keepalive.sh`) restores only what is missing: the
  accessibility service (an install clears it), the app, the helper (waiting for the app to rewrite `usb-start.sh` with a
  fresh one-time code), and brings SuperLine to the front after any restore.
- `ops/cloudphone/keepalive.py` with `superline-cloudphone-keepalive.{service,timer}` runs it every 3 minutes from the
  Tencent host (`/opt/superline-cloudphone/`, key and instance id in root-only `/etc/superline/cloudphone/`);
  `journalctl -u superline-cloudphone-keepalive` shows one line a run (`nothing to do`, or what it restored).

Set-up from a new instance (each line is one remote command): `curl` the release APK from the Beijing entry into
`/data/local/tmp` and `pm install -r -g` it; push `drop.dex` and `sl-keepalive.sh` (base64 in the command) and run the
keepalive; take the first-run page to 用恢复码找回 with `input tap`. Type the recovery code with the Wuying pseudo IME
(`ime set com.wuying.wyime/.PseudoImeService`, then back to Gboard): Gboard's pinyin mode garbles `input text`. Screenshots
come back in 16 KB pieces (`screencap`, `dd`, `base64`), since one remote command returns at most about 24 KB; do not
use `uiautomator dump`, which can unbind the accessibility service. Update the app the same way as the install; the
keepalive then restores accessibility and the helper.

From app 1.0.11 the executor starts each step **unattended** (`TaskService.start(…, unattended = true)`): the step is not
offered the tools that ask a person or hand the phone over, and pays, signs in and confirms nothing. At a login wall or a
verification page it tries another source and hands back what it found and where it was stopped; before, it asked a
person who is not there and was cancelled after five seconds with only 「已取消」. Check a new executor build with
`python3 evals/simpatients/cloudstep.py http://127.0.0.1:8791 "<goal>"` on the application host before relying on it.

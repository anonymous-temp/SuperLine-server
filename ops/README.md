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

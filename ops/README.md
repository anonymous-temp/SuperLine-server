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

`GET /app/v1/account/recovery-code` rotates the code and returns the replacement with `Cache-Control: no-store`. The old
code immediately stops working. A successful transfer revokes the previous installation and its signed patient page links.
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

Run `/root/superline/release_build_r19.sh /path/to/source.tar.gz` after the app merge. It asks buildd for the signed release
variants and verifies their signatures. The input archive has the app repository files at its root, including `gradlew`.
The lab supplies the bundled runtime asset from its build seed.

## Backups and logs

Install the distro `logrotate` package if it is absent. Run `sudo ops/install.sh` on the lab, then check
`systemctl list-timers superline-backup.timer`. The timer runs daily at 03:00 UTC. It uses SQLite's online backup API, checks
the copy, publishes it gzip-compressed (`superline-<UTC>.db.gz`, about a quarter of the database) and expires snapshots older
than `--keep-days` (default 7) after a successful backup. Restore with `gunzip -c <snapshot> > superline.db` while the service is stopped. The installer also
enables daily rotation of the app audit log via the distro logrotate timer. Server stdout and stderr go to journald.

`/healthz` reports `disk_free_bytes` on the database volume, `db_size_bytes` for the database file, and `last_backup_at`
in UTC. It reports a null timestamp until the first successful snapshot. Check space for seven days of snapshots and the
next in-progress copy before enabling the timer. Historical copies and audit logs age out on their retention schedules.

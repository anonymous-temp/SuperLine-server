"""Configuration from environment variables. Read once at import; tests may call `reload()`."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from starlette.requests import Request

ROOT = Path(__file__).resolve().parent.parent
HOSPITAL_DIRECTORY = json.loads((ROOT / "data/hospital/directory.json").read_text(encoding="utf-8"))


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _integration_mode(name: str) -> str:
    mode = _env(name, "fake")
    if mode not in {"fake", "platform"}:
        raise ValueError(f"{name} must be 'fake' or 'platform'")
    return mode


SMS_PROVIDERS = ("disabled", "tencent", "aliyun")


def _sms_provider() -> str:
    provider = _env("SUPERLINE_SMS_PROVIDER", "disabled").strip().lower() or "disabled"
    if provider not in SMS_PROVIDERS:
        raise ValueError(f"SUPERLINE_SMS_PROVIDER must be one of {', '.join(SMS_PROVIDERS)}")
    return provider


@dataclass
class Config:
    managed_model: str = field(default_factory=lambda: _env("SUPERLINE_MANAGED_MODEL", "deepseek-flash"))
    bind: str = field(default_factory=lambda: _env("SUPERLINE_BIND", "0.0.0.0"))
    port: int = field(default_factory=lambda: int(_env("SUPERLINE_PORT", "8791")))
    public_base: str = field(default_factory=lambda: _env("SUPERLINE_PUBLIC_BASE", "http://172.17.0.1:8791"))
    app_api_base: str = field(default_factory=lambda: _env("SUPERLINE_PUBLIC_BASE", "").strip().rstrip("/"))
    public_bases: tuple[str, ...] = field(init=False)
    home: Path = field(default_factory=lambda: Path(_env("SUPERLINE_HOME", str(ROOT / "var"))))
    secrets_dir: Path = field(default_factory=lambda: Path(_env("SUPERLINE_SECRETS_DIR", str(ROOT / "var" / "secrets"))))
    start: str = field(default_factory=lambda: _env("SUPERLINE_START", "2026-11-18T08:00:00+08:00"))
    pop_n: int = field(default_factory=lambda: int(_env("SUPERLINE_POP_N", "400000")))
    doc_n: int = field(default_factory=lambda: int(_env("SUPERLINE_DOC_N", "300000")))
    detail_n: int = field(default_factory=lambda: int(_env("SUPERLINE_DETAIL_N", "20000")))
    seed: int = field(default_factory=lambda: int(_env("SUPERLINE_SEED", "20261118")))
    memory: str = field(default_factory=lambda: _integration_mode("SUPERLINE_MEMORY"))
    frontier: str = field(default_factory=lambda: _integration_mode("SUPERLINE_FRONTIER"))
    matching: str = field(default_factory=lambda: _integration_mode("SUPERLINE_MATCHING"))
    wm_delay_ms: int = field(default_factory=lambda: int(_env("SUPERLINE_WM_DELAY_MS", "0")))
    engine: bool = field(default_factory=lambda: _env("SUPERLINE_ENGINE", "1") == "1")
    pop_snapshot: bool = field(default_factory=lambda: _env("SUPERLINE_POP_SNAPSHOT", "1") == "1")
    pop_snapshot_hours: float = field(default_factory=lambda: float(_env("SUPERLINE_POP_SNAPSHOT_HOURS", "6")))

    enrollment_enabled: bool = field(default_factory=lambda: _env("SUPERLINE_ENROLLMENT_ENABLED", "1") == "1")
    enrollment_per_ip_hour: int = field(default_factory=lambda: int(_env("SUPERLINE_ENROLLMENT_PER_IP_HOUR", "10")))
    enrollment_per_day: int = field(default_factory=lambda: int(_env("SUPERLINE_ENROLLMENT_PER_DAY", "1000")))
    recovery_per_ip_hour: int = field(default_factory=lambda: int(_env("SUPERLINE_RECOVERY_PER_IP_HOUR", "20")))
    recovery_per_code_hour: int = field(default_factory=lambda: int(_env("SUPERLINE_RECOVERY_PER_CODE_HOUR", "5")))

    # Sign-in with a mobile number and a texted code. Off until a provider and its credential file are set (ops/README.md).
    sms_provider: str = field(default_factory=_sms_provider)
    sms_sign_name: str = field(default_factory=lambda: _env("SUPERLINE_SMS_SIGN_NAME", "").strip())
    sms_template: str = field(default_factory=lambda: _env("SUPERLINE_SMS_TEMPLATE", "").strip())
    sms_template_params: str = field(default_factory=lambda: _env("SUPERLINE_SMS_TEMPLATE_PARAMS", "code").strip())
    sms_app_id: str = field(default_factory=lambda: _env("SUPERLINE_SMS_APP_ID", "").strip())
    sms_region: str = field(default_factory=lambda: _env("SUPERLINE_SMS_REGION", "").strip())
    sms_per_number_hour: int = field(default_factory=lambda: int(_env("SUPERLINE_SMS_PER_NUMBER_HOUR", "5")))
    sms_per_number_day: int = field(default_factory=lambda: int(_env("SUPERLINE_SMS_PER_NUMBER_DAY", "10")))
    sms_per_device_hour: int = field(default_factory=lambda: int(_env("SUPERLINE_SMS_PER_DEVICE_HOUR", "5")))
    sms_per_ip_hour: int = field(default_factory=lambda: int(_env("SUPERLINE_SMS_PER_IP_HOUR", "20")))
    sms_per_day: int = field(default_factory=lambda: int(_env("SUPERLINE_SMS_PER_DAY", "2000")))
    sms_verify_per_ip_hour: int = field(default_factory=lambda: int(_env("SUPERLINE_SMS_VERIFY_PER_IP_HOUR", "30")))

    feedback_per_account_hour: int = field(default_factory=lambda: int(_env("SUPERLINE_FEEDBACK_PER_ACCOUNT_HOUR", "5")))
    feedback_per_ip_hour: int = field(default_factory=lambda: int(_env("SUPERLINE_FEEDBACK_PER_IP_HOUR", "30")))
    model_account_daily_tokens: int = field(default_factory=lambda: int(_env("SUPERLINE_MODEL_ACCOUNT_DAILY_TOKENS", "1000000000000")))
    model_global_daily_tokens: int = field(default_factory=lambda: int(_env("SUPERLINE_MODEL_GLOBAL_DAILY_TOKENS", "1000000000000")))
    model_cached_weight: float = field(default_factory=lambda: float(_env("SUPERLINE_MODEL_CACHED_WEIGHT", "0.1")))
    trial_daily_limit: int = field(default_factory=lambda: int(_env("SUPERLINE_TRIAL_DAILY_LIMIT", "1000000")))
    site_media_at_edge: bool = field(default_factory=lambda: _env("SUPERLINE_SITE_MEDIA_AT_EDGE", "0") == "1")
    # Cloud errands (docs/design/cloud-local-phones.md): offered only when this is on and an executor is enrolled.
    cloud_errands: bool = field(default_factory=lambda: _env("SUPERLINE_CLOUD_ERRANDS", "1") == "1")
    errand_step_limit_s: int = field(default_factory=lambda: int(_env("SUPERLINE_ERRAND_STEP_LIMIT_S", "600")))
    release_manifest: Path = field(default_factory=lambda: Path(_env("SUPERLINE_RELEASE_MANIFEST", str(ROOT / "data" / "release.json"))))

    # The realtime voice call (phone <-> this server <-> Bailian). See docs/design/realtime-call.md.
    realtime_enabled: bool = field(default_factory=lambda: _env("SUPERLINE_REALTIME_ENABLED", "1") == "1")
    # qwen3.5-omni-flash-realtime measured faster to its first audio (0.37 s against 1.35 s for qwen3.8, 2026-12-02).
    realtime_model: str = field(default_factory=lambda: _env("SUPERLINE_REALTIME_MODEL", "qwen3.8-omni-flash-realtime"))
    realtime_upstream: str = field(default_factory=lambda: _env(
        "SUPERLINE_REALTIME_UPSTREAM", "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"))
    # server_vad, semantic_vad, semantic_vad_ec (qwen3.8 only, better barge-in) or none (the phone commits turns).
    realtime_turn_detection: str = field(default_factory=lambda: _env("SUPERLINE_REALTIME_TURN_DETECTION", "server_vad"))
    realtime_silence_ms: int = field(default_factory=lambda: int(_env("SUPERLINE_REALTIME_SILENCE_MS", "500")))
    # Empty: the model's default voice (it needs no voice field). Cherry is refused by qwen3.5; Ethan and Tina work.
    realtime_voice: str = field(default_factory=lambda: _env("SUPERLINE_REALTIME_VOICE", ""))
    realtime_asr_model: str = field(default_factory=lambda: _env("SUPERLINE_REALTIME_ASR_MODEL", "qwen3-asr-flash-realtime"))
    realtime_max_s: int = field(default_factory=lambda: int(_env("SUPERLINE_REALTIME_MAX_S", "1800")))
    realtime_idle_s: float = field(default_factory=lambda: float(_env("SUPERLINE_REALTIME_IDLE_S", "60")))
    realtime_max_sessions: int = field(default_factory=lambda: int(_env("SUPERLINE_REALTIME_MAX_SESSIONS", "50")))
    realtime_tool_timeout_s: float = field(default_factory=lambda: float(_env("SUPERLINE_REALTIME_TOOL_TIMEOUT_S", "25")))
    realtime_cancel_on_speech: bool = field(default_factory=lambda: _env("SUPERLINE_REALTIME_CANCEL_ON_SPEECH", "1") == "1")

    @property
    def backups_dir(self) -> Path:
        return Path(_env("SUPERLINE_BACKUPS_DIR", str(self.home.parent / "backups")))

    def __post_init__(self) -> None:
        if not 0 <= self.model_cached_weight <= 1:
            raise ValueError("SUPERLINE_MODEL_CACHED_WEIGHT must be between 0 and 1")
        if self.trial_daily_limit < 0:
            raise ValueError("SUPERLINE_TRIAL_DAILY_LIMIT must be nonnegative")
        if self.realtime_turn_detection not in {"server_vad", "semantic_vad", "semantic_vad_ec", "none"}:
            raise ValueError("SUPERLINE_REALTIME_TURN_DETECTION must be server_vad, semantic_vad, semantic_vad_ec or none")
        if not (self.realtime_max_s > 0 and self.realtime_idle_s > 0 and self.realtime_max_sessions > 0
                and self.realtime_tool_timeout_s > 0 and 100 <= self.realtime_silence_ms <= 5000):
            raise ValueError("SUPERLINE_REALTIME_* limits must be positive (silence between 100 and 5000 ms)")
        if not self.pop_snapshot_hours >= 0:
            raise ValueError("SUPERLINE_POP_SNAPSHOT_HOURS must be nonnegative")
        if not 60 <= self.errand_step_limit_s <= 3600:
            raise ValueError("SUPERLINE_ERRAND_STEP_LIMIT_S must be between 60 and 3600")
        bases = _env("SUPERLINE_PUBLIC_BASES", self.public_base)
        self.public_bases = tuple(base.strip().rstrip("/") for base in bases.split(",") if base.strip())

    def public_base_for(self, request: Request) -> str:
        resolved = request.scope.get("superline.public_base")
        if resolved is not None:
            return resolved
        headers = request.headers
        schemes = [request.scope["scheme"]]
        hosts = headers.getlist("host")
        if request.client and request.client.host in {"127.0.0.1", "::1"}:
            forwarded_schemes = headers.getlist("x-forwarded-proto")
            forwarded_hosts = headers.getlist("x-forwarded-host")
            if forwarded_schemes and forwarded_hosts:
                schemes, hosts = forwarded_schemes, forwarded_hosts
        if len(schemes) == len(hosts) == 1 and schemes[0] in {"http", "https"}:
            candidate = f"{schemes[0]}://{hosts[0]}"
            if candidate in self.public_bases:
                return candidate
        return self.public_base.rstrip("/")

    @property
    def db_path(self) -> Path:
        return self.home / "superline.db"

    def secret(self, name: str) -> str | None:
        """Read a secret file; returns None when absent. Never log the value."""
        p = self.secrets_dir / name
        try:
            return p.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None


CONFIG = Config()


def reload() -> Config:
    global CONFIG
    CONFIG = Config()
    return CONFIG

"""Text-message senders for sign-in codes: Tencent Cloud SMS, Alibaba Cloud SMS, or none (the default).

`SUPERLINE_SMS_PROVIDER` picks the provider; its credentials are a JSON file in the secrets directory
(`sms-tencent.json` or `sms-aliyun.json`). Nothing here logs or returns a phone number, a code, a credential or a
provider's message text (which may quote the number): a failure carries only the provider's error code.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from datetime import UTC, datetime
from urllib.parse import quote

import httpx

from .config import CONFIG

SECRET_FILES = {"tencent": "sms-tencent.json", "aliyun": "sms-aliyun.json"}
SECRET_FIELDS = {"tencent": ("secret_id", "secret_key"), "aliyun": ("access_key_id", "access_key_secret")}
# What a template may be filled with: the code, and how many minutes it stays valid.
TEMPLATE_VALUES = ("code", "minutes")
ERROR_CODE = re.compile(r"[A-Za-z0-9._-]{1,100}")
TIMEOUT_S = 8.0

TENCENT_HOST = "sms.tencentcloudapi.com"
TENCENT_SERVICE = "sms"
TENCENT_VERSION = "2021-01-11"
TENCENT_REGION = "ap-guangzhou"
TENCENT_CONTENT_TYPE = "application/json; charset=utf-8"
ALIYUN_HOST = "dysmsapi.aliyuncs.com"
ALIYUN_VERSION = "2017-05-25"


class SendFailed(Exception):
    """The provider did not take the message. `code` is its error code or a transport class, never message text."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code if isinstance(code, str) and ERROR_CODE.fullmatch(code) else "unrecognised"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode(), hashlib.sha256).digest()


def tc3_authorization(secret_id: str, secret_key: str, *, host: str, service: str, action: str, payload: bytes,
                      timestamp: int, content_type: str = TENCENT_CONTENT_TYPE) -> str:
    """Tencent Cloud API 3.0 signature (TC3-HMAC-SHA256) of a POST to `/` that signs content-type, host and x-tc-action.

    https://cloud.tencent.com/document/api/382/52072; the documented example is a unit test.
    """
    date = datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%d")
    signed = "content-type;host;x-tc-action"
    headers = f"content-type:{content_type}\nhost:{host}\nx-tc-action:{action.lower()}\n"
    canonical = "\n".join(("POST", "/", "", headers, signed, _sha256(payload)))
    scope = f"{date}/{service}/tc3_request"
    to_sign = "\n".join(("TC3-HMAC-SHA256", str(timestamp), scope, _sha256(canonical.encode())))
    key = _hmac(_hmac(_hmac(("TC3" + secret_key).encode(), date), service), "tc3_request")
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    return f"TC3-HMAC-SHA256 Credential={secret_id}/{scope}, SignedHeaders={signed}, Signature={signature}"


def _percent(value: str) -> str:
    # RFC 3986 unreserved characters stay; everything else is %XX of its UTF-8 bytes (space %20, '*' %2A).
    return quote(value, safe="-_.~")


def acs3_request(access_key_id: str, access_key_secret: str, *, host: str, action: str, version: str,
                 query: dict[str, str], date: str, nonce: str) -> tuple[str, dict[str, str]]:
    """Alibaba Cloud V3 signature (ACS3-HMAC-SHA256) of an RPC-style POST to `/` with its parameters in the query and
    an empty body. Returns the canonical query string (sent as is) and the headers including Authorization.

    https://help.aliyun.com/zh/sdk/product-overview/v3-request-structure-and-signature; its example is a unit test.
    """
    pairs = sorted((_percent(key), _percent(value)) for key, value in query.items())
    canonical_query = "&".join(f"{key}={value}" for key, value in pairs)
    empty = _sha256(b"")
    headers = {"host": host, "x-acs-action": action, "x-acs-content-sha256": empty, "x-acs-date": date,
               "x-acs-signature-nonce": nonce, "x-acs-version": version}
    signed = ";".join(sorted(headers))
    canonical = "\n".join(("POST", "/", canonical_query, "".join(f"{key}:{headers[key]}\n" for key in sorted(headers)),
                           signed, empty))
    to_sign = "ACS3-HMAC-SHA256\n" + _sha256(canonical.encode())
    signature = hmac.new(access_key_secret.encode(), to_sign.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = f"ACS3-HMAC-SHA256 Credential={access_key_id},SignedHeaders={signed},Signature={signature}"
    return canonical_query, headers


def _template_values(names: tuple[str, ...], code: str, minutes: int) -> list[tuple[str, str]]:
    return [(name, code if name == "code" else str(minutes)) for name in names]


async def _post(transport, url: str, headers: dict[str, str], body: bytes) -> httpx.Response:
    try:
        async with httpx.AsyncClient(transport=transport, timeout=TIMEOUT_S) as client:
            return await client.post(url, headers=headers, content=body)
    except httpx.TimeoutException:
        raise SendFailed("timeout") from None
    except httpx.HTTPError:
        raise SendFailed("network") from None


def _json(response: httpx.Response) -> dict:
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise SendFailed(f"http_{response.status_code}")
    return data


class TencentSender:
    name = "tencent"

    def __init__(self, secret_id: str, secret_key: str, *, app_id: str, sign_name: str, template: str,
                 params: tuple[str, ...], region: str = TENCENT_REGION, transport: httpx.AsyncBaseTransport | None = None):
        self._id, self._key = secret_id, secret_key
        self.app_id, self.sign_name, self.template, self.params = app_id, sign_name, template, params
        self.region = region or TENCENT_REGION
        self._transport = transport

    def request(self, number: str, code: str, minutes: int, *, timestamp: int) -> tuple[str, dict[str, str], bytes]:
        """The SendSms request for a mainland number (11 digits): URL, headers, body."""
        body = json.dumps({
            "PhoneNumberSet": ["+86" + number], "SmsSdkAppId": self.app_id, "SignName": self.sign_name,
            "TemplateId": self.template, "TemplateParamSet": [value for _, value in _template_values(self.params, code, minutes)],
        }, ensure_ascii=False, separators=(",", ":")).encode()
        authorization = tc3_authorization(self._id, self._key, host=TENCENT_HOST, service=TENCENT_SERVICE,
                                          action="SendSms", payload=body, timestamp=timestamp)
        headers = {"Authorization": authorization, "Content-Type": TENCENT_CONTENT_TYPE, "Host": TENCENT_HOST,
                   "X-TC-Action": "SendSms", "X-TC-Timestamp": str(timestamp), "X-TC-Version": TENCENT_VERSION,
                   "X-TC-Region": self.region}
        return f"https://{TENCENT_HOST}/", headers, body

    async def send(self, number: str, code: str, minutes: int) -> None:
        url, headers, body = self.request(number, code, minutes, timestamp=int(time.time()))
        reply = _json(await _post(self._transport, url, headers, body)).get("Response")
        if not isinstance(reply, dict):
            raise SendFailed("no_response")
        if isinstance(reply.get("Error"), dict):
            raise SendFailed(str(reply["Error"].get("Code") or "error"))
        statuses = reply.get("SendStatusSet")
        status = statuses[0] if isinstance(statuses, list) and statuses and isinstance(statuses[0], dict) else {}
        if status.get("Code") != "Ok":
            raise SendFailed(str(status.get("Code") or "no_status"))


class AliyunSender:
    name = "aliyun"

    def __init__(self, access_key_id: str, access_key_secret: str, *, sign_name: str, template: str,
                 params: tuple[str, ...], transport: httpx.AsyncBaseTransport | None = None):
        self._id, self._secret = access_key_id, access_key_secret
        self.sign_name, self.template, self.params = sign_name, template, params
        self._transport = transport

    def request(self, number: str, code: str, minutes: int, *, date: str, nonce: str) -> tuple[str, dict[str, str], bytes]:
        """The Dysmsapi SendSms request for a mainland number (11 digits): URL, headers, body (empty)."""
        query = {"PhoneNumbers": number, "SignName": self.sign_name, "TemplateCode": self.template,
                 "TemplateParam": json.dumps(dict(_template_values(self.params, code, minutes)), ensure_ascii=False,
                                             separators=(",", ":"))}
        canonical_query, headers = acs3_request(self._id, self._secret, host=ALIYUN_HOST, action="SendSms",
                                                version=ALIYUN_VERSION, query=query, date=date, nonce=nonce)
        return f"https://{ALIYUN_HOST}/?{canonical_query}", headers, b""

    async def send(self, number: str, code: str, minutes: int) -> None:
        date = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        url, headers, body = self.request(number, code, minutes, date=date, nonce=secrets.token_hex(16))
        response = await _post(self._transport, url, headers, body)
        result = _json(response).get("Code")
        if result != "OK":
            raise SendFailed(str(result) if result else f"http_{response.status_code}")


def _configured(transport=None):
    """(sender, None) when the configured provider has every setting and a well-formed credential file, else
    (None, problem). The problem is an operator-facing sentence naming the setting or file, never a value."""
    provider = CONFIG.sms_provider
    if provider == "disabled":
        return None, "disabled"
    required = [("SUPERLINE_SMS_SIGN_NAME", CONFIG.sms_sign_name), ("SUPERLINE_SMS_TEMPLATE", CONFIG.sms_template)]
    if provider == "tencent":
        required.append(("SUPERLINE_SMS_APP_ID", CONFIG.sms_app_id))
    if missing := [name for name, value in required if not value]:
        return None, f"{', '.join(missing)} not set"
    params = tuple(part.strip() for part in CONFIG.sms_template_params.split(",") if part.strip())
    if "code" not in params or len(set(params)) != len(params) or any(part not in TEMPLATE_VALUES for part in params):
        return None, "SUPERLINE_SMS_TEMPLATE_PARAMS must name code, optionally followed or preceded by minutes"
    name, fields = SECRET_FILES[provider], SECRET_FIELDS[provider]
    try:
        raw = CONFIG.secret(name)
    except (OSError, UnicodeError):
        return None, f"{name} is unreadable"
    if raw is None:
        return None, f"{name} is missing"
    try:
        values = json.loads(raw)
    except ValueError:
        values = None
    if not isinstance(values, dict) or not all(
            isinstance(values.get(field), str) and values[field].strip() and values[field].strip().isascii()
            and not any(char.isspace() for char in values[field].strip()) for field in fields):
        return None, f"{name} must be a JSON object with {' and '.join(fields)}"
    first, second = (values[field].strip() for field in fields)
    if provider == "tencent":
        return TencentSender(first, second, app_id=CONFIG.sms_app_id, sign_name=CONFIG.sms_sign_name,
                             template=CONFIG.sms_template, params=params, region=CONFIG.sms_region,
                             transport=transport), None
    return AliyunSender(first, second, sign_name=CONFIG.sms_sign_name, template=CONFIG.sms_template, params=params,
                        transport=transport), None


def sender():
    """The configured sender, or None when sign-in by text message is off or incompletely configured."""
    return _configured()[0]


def status() -> dict:
    """For the operator health view: which provider, whether it is usable, and what is missing."""
    found, problem = _configured()
    return {"provider": CONFIG.sms_provider, "ready": found is not None, "problem": problem}

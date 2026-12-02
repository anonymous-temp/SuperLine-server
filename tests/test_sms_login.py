"""Sign-in and binding by mobile number with a texted code, and the two providers' request signing.

Numbers in these tests are in the 154 segment, which no mainland operator issues.
"""
import json
import secrets
from types import SimpleNamespace

import httpx
import pytest

from superline import auth, db, installations, phone_login, purge, sms
from superline.config import CONFIG
from tests.s1_support import OPERATOR, client, s1_home  # noqa: F401

METHODS = "/app/v1/auth/methods"
SEND = "/app/v1/auth/sms/send"
VERIFY = "/app/v1/auth/sms/verify"
PHONE = "/app/v1/account/phone"
ENROLL = "/app/v1/enroll"
BOOTSTRAP = "/app/v1/bootstrap"
DELETE = "/app/v1/account/delete"
NUMBER = "15400000001"
OTHER_NUMBER = "15400000002"
T0 = 2_000_000_000 - 2_000_000_000 % 86400 + 3600  # one hour into a UTC day


def device():
    return {"Authorization": f"Bearer sl2.{secrets.token_hex(32)}"}


def body(response):
    return {key: value for key, value in response.json().items() if key not in {"server_time", "today"}}


class FakeSender:
    name = "fake"

    def __init__(self):
        self.sent = []
        self.fail = None

    async def send(self, number, code, minutes):
        if self.fail:
            raise self.fail
        self.sent.append((number, code, minutes))

    def last(self, number=NUMBER):
        return next(code for sent, code, _ in reversed(self.sent) if sent == number)


@pytest.fixture
def now(monkeypatch):
    clock = SimpleNamespace(value=T0)
    monkeypatch.setattr(phone_login, "time", SimpleNamespace(time=lambda: clock.value))
    return clock


@pytest.fixture
def texts(monkeypatch, now):
    fake = FakeSender()
    monkeypatch.setattr(sms, "sender", lambda: fake)
    return fake


def sign_in(client, texts, headers, number=NUMBER):
    assert client.post(SEND, headers=headers, json={"phone": number}).status_code == 200
    return client.post(VERIFY, headers=headers, json={"phone": number, "code": texts.last(number)})


def test_off_by_default_changes_nothing(client):
    headers = device()
    assert body(client.get(METHODS)) == {"login": {"sms": False, "recovery_code": True}}
    assert client.post(SEND, json={"phone": NUMBER}).status_code == 401
    assert client.post(VERIFY, json={"phone": NUMBER, "code": "123456"}).status_code == 401
    for path, payload in ((SEND, {"phone": NUMBER}), (VERIFY, {"phone": NUMBER, "code": "123456"})):
        refused = client.post(path, headers=headers, json=payload)
        assert refused.status_code == 503 and refused.json()["reason"] == "sms_unavailable"
    assert client.post(ENROLL, headers=headers).status_code == 201
    assert client.get(BOOTSTRAP, headers=headers).json()["login"] == {"sms": False, "recovery_code": True}
    assert body(client.get(PHONE, headers=headers)) == {"phone": None}
    privacy = client.get("/legal/privacy").text
    assert "<strong>手机号。</strong>" not in privacy and "验证码短信由" not in privacy and "<!--" not in privacy
    assert not (CONFIG.secrets_dir / phone_login.KEY_FILE).exists()
    assert client.get("/api/v1/health", headers=OPERATOR).json()["sms"] == {
        "provider": "disabled", "ready": False, "problem": "disabled"}


def test_sign_in_creates_an_account_and_keeps_no_number_or_code(client, texts, monkeypatch):
    monkeypatch.setattr(CONFIG, "sms_provider", "tencent")
    headers = device()
    assert body(client.get(METHODS))["login"]["sms"] is True
    sent = client.post(SEND, headers=headers, json={"phone": "+86 154-0000-0001"})
    assert sent.status_code == 200 and body(sent) == {"sent": True, "resend_after": 60, "expires_in": 300}
    (number, code, minutes), = texts.sent
    assert number == NUMBER and len(code) == 6 and code.isdigit() and minutes == 5
    wrong = f"{(int(code) + 1) % 10 ** 6:06d}"
    assert client.post(VERIFY, headers=headers, json={"phone": NUMBER, "code": wrong}).json()["reason"] == "invalid_sms_code"
    created = client.post(VERIFY, headers=headers, json={"phone": NUMBER, "code": code})
    assert created.status_code == 201
    patient = created.json()["patient_id"]
    assert created.json()["phone"] == "154****0001"
    assert client.get(BOOTSTRAP, headers=headers).json()["patient"]["id"] == patient
    assert client.get(BOOTSTRAP, headers=headers).json()["login"]["sms"] is True
    assert body(client.get(PHONE, headers=headers)) == {"phone": "154****0001"}
    assert client.get("/app/v1/account/recovery-code", headers=headers).status_code == 200

    conn = db.connect()
    rows = [tuple(row) for table in ("account_phones", "sms_codes") for row in conn.execute(f"SELECT * FROM {table}")]
    assert rows and not any(NUMBER in str(value) or str(value) == code for row in rows for value in row)
    assert (CONFIG.secrets_dir / phone_login.KEY_FILE).stat().st_mode & 0o777 == 0o600
    log = (CONFIG.home / "logs" / "superline.log").read_text(encoding="utf-8")
    assert NUMBER not in log and "0000-0001" not in log
    outcomes = [(entry["kind"], entry["outcome"]) for entry in map(json.loads, log.splitlines())
                if entry["kind"] in {"sms_send", "sms_verify"}]
    assert outcomes == [("sms_send", "sent"), ("sms_verify", "invalid_sms_code"), ("sms_verify", "created")]
    privacy = client.get("/legal/privacy").text
    assert "<strong>手机号。</strong>" in privacy and "验证码短信由腾讯云短信服务发送" in privacy


def test_codes_expire_die_after_five_misses_and_wait_a_minute(client, texts, now):
    headers = device()
    assert client.post(SEND, headers=headers, json={"phone": NUMBER}).status_code == 200
    again = client.post(SEND, headers=headers, json={"phone": NUMBER})
    assert again.status_code == 429 and again.json()["reason"] == "sms_resend_wait"
    assert again.headers["Retry-After"] == "60"
    now.value += 59
    assert client.post(SEND, headers=device(), json={"phone": NUMBER}).headers["Retry-After"] == "1"
    now.value += 1
    assert client.post(SEND, headers=headers, json={"phone": NUMBER}).status_code == 200
    code = texts.last()
    wrong = f"{(int(code) + 1) % 10 ** 6:06d}"
    for _ in range(5):
        assert client.post(VERIFY, headers=headers, json={"phone": NUMBER, "code": wrong}).status_code == 401
    # The fifth miss voided the code: the right one no longer works.
    assert client.post(VERIFY, headers=headers, json={"phone": NUMBER, "code": code}).status_code == 401
    assert client.post(VERIFY, headers=headers, json={"phone": NUMBER, "code": "12345"}).status_code == 401

    now.value += 60
    assert client.post(SEND, headers=headers, json={"phone": NUMBER}).status_code == 200
    now.value += 300
    assert client.post(VERIFY, headers=headers, json={"phone": NUMBER, "code": texts.last()}).status_code == 401
    # A code is only good on the installation that asked for it.
    now.value += 60
    assert client.post(SEND, headers=headers, json={"phone": NUMBER}).status_code == 200
    assert client.post(VERIFY, headers=device(), json={"phone": NUMBER, "code": texts.last()}).status_code == 401
    assert client.post(VERIFY, headers=headers, json={"phone": NUMBER, "code": texts.last()}).status_code == 201


def test_send_limits_per_number_device_ip_and_day_are_counted(client, texts, now, monkeypatch):
    monkeypatch.setattr(CONFIG, "sms_per_number_hour", 2)
    headers = device()
    for _ in range(2):
        assert client.post(SEND, headers=device(), json={"phone": NUMBER}).status_code == 200
        now.value += 60
    refused = client.post(SEND, headers=headers, json={"phone": NUMBER})
    assert refused.status_code == 429 and refused.json()["reason"] == "sms_number_hour"
    assert int(refused.headers["Retry-After"]) == 3600 - now.value % 3600

    monkeypatch.setattr(CONFIG, "sms_per_device_hour", 1)
    assert client.post(SEND, headers=headers, json={"phone": OTHER_NUMBER}).status_code == 200
    refused = client.post(SEND, headers=headers, json={"phone": "15400000003"})
    assert refused.status_code == 429 and refused.json()["reason"] == "sms_device_hour"

    monkeypatch.setattr(CONFIG, "sms_per_ip_hour", 3)
    refused = client.post(SEND, headers=device(), json={"phone": "15400000004"})
    assert refused.status_code == 429 and refused.json()["reason"] == "sms_ip_hour"
    monkeypatch.setattr(CONFIG, "sms_per_ip_hour", 100)
    monkeypatch.setattr(CONFIG, "sms_per_day", 3)
    refused = client.post(SEND, headers=device(), json={"phone": "15400000004"})
    assert refused.status_code == 429 and refused.json()["reason"] == "sms_day"

    monkeypatch.setattr(CONFIG, "sms_verify_per_ip_hour", 2)
    for _ in range(2):
        assert client.post(VERIFY, headers=headers, json={"phone": OTHER_NUMBER, "code": "000000"}).status_code == 401
    refused = client.post(VERIFY, headers=headers, json={"phone": OTHER_NUMBER, "code": texts.last(OTHER_NUMBER)})
    assert refused.status_code == 429 and refused.json()["reason"] == "sms_verify_ip_hour"
    denied = dict(db.connect().execute("SELECT key,count FROM account_limits WHERE kind='denied' AND key LIKE 'sms_%'"))
    assert denied == {"sms_number_hour": 1, "sms_device_hour": 1, "sms_ip_hour": 1, "sms_day": 1, "sms_verify_ip_hour": 1}
    assert len(texts.sent) == 3


def test_replies_do_not_tell_whether_a_number_has_an_account(client, texts, now):
    assert sign_in(client, texts, device()).status_code == 201
    now.value += 60
    replies = [client.post(SEND, headers=device(), json={"phone": number}) for number in (NUMBER, OTHER_NUMBER)]
    assert [reply.status_code for reply in replies] == [200, 200] and body(replies[0]) == body(replies[1])
    misses = [client.post(VERIFY, headers=device(), json={"phone": number, "code": "000000"})
              for number in (NUMBER, OTHER_NUMBER)]
    assert [miss.status_code for miss in misses] == [401, 401] and body(misses[0]) == body(misses[1])
    invalid = client.post(SEND, headers=device(), json={"phone": "1540000000"})
    assert invalid.status_code == 400 and invalid.json()["reason"] == "invalid_phone"


def test_an_enrolled_account_binds_one_number_and_conflicts_are_refused(client, texts, now):
    anonymous, other = device(), device()
    patient = client.post(ENROLL, headers=anonymous).json()["patient_id"]
    neighbour = client.post(ENROLL, headers=other).json()["patient_id"]
    bound = sign_in(client, texts, anonymous)
    assert bound.status_code == 200 and bound.json() == {**bound.json(), "patient_id": patient, "phone": "154****0001"}
    assert body(client.get(PHONE, headers=anonymous)) == {"phone": "154****0001"}

    now.value += 60
    taken = sign_in(client, texts, other)
    assert taken.status_code == 409 and taken.json()["reason"] == "phone_bound_elsewhere"
    assert body(client.get(PHONE, headers=other)) == {"phone": None}
    assert client.get(BOOTSTRAP, headers=other).json()["patient"]["id"] == neighbour

    second = sign_in(client, texts, anonymous, OTHER_NUMBER)
    assert second.status_code == 409 and second.json()["reason"] == "phone_already_set"
    assert body(client.get(PHONE, headers=anonymous)) == {"phone": "154****0001"}


def test_signing_in_on_a_new_phone_moves_the_account_and_signs_the_old_one_out(client, texts, now):
    first, second = device(), device()
    patient = sign_in(client, texts, first).json()["patient_id"]
    page = client.get("/app/v1/page-link?page=memory", headers=first).json()["url"].split("?t=")[1]
    assert auth.check_page_token(page) == patient

    now.value += 60
    assert client.post(SEND, headers=second, json={"phone": NUMBER}).status_code == 200
    code = texts.last()
    moved = client.post(VERIFY, headers=second, json={"phone": NUMBER, "code": code})
    assert moved.status_code == 200 and moved.json()["patient_id"] == patient
    assert client.get(BOOTSTRAP, headers=first).status_code == 401
    assert client.post(SEND, headers=first, json={"phone": NUMBER}).status_code == 401
    assert client.post(ENROLL, headers=first).status_code == 401
    assert auth.check_page_token(page) is None
    assert client.get(BOOTSTRAP, headers=second).json()["patient"]["id"] == patient
    assert db.connect().execute("SELECT reason FROM retired_installations WHERE digest=?",
                                (installations.digest(first["Authorization"][7:]),)).fetchone()[0] == "phone"

    # A client that lost the reply repeats the same request and gets the same answer, for a few minutes.
    assert client.post(VERIFY, headers=second, json={"phone": NUMBER, "code": code}).json()["patient_id"] == patient
    now.value += phone_login.RECEIPT_S
    assert client.post(VERIFY, headers=second, json={"phone": NUMBER, "code": code}).status_code == 401
    # The recovery code still opens the account.
    recovery = client.get("/app/v1/account/recovery-code", headers=second).json()["recovery_code"]
    third = device()
    assert client.post("/app/v1/recover", headers=third, json={"recovery_code": recovery}).json()["patient_id"] == patient
    assert body(client.get(PHONE, headers=third)) == {"phone": "154****0001"}


def test_deletion_removes_the_binding(client, texts, now):
    headers = device()
    patient = sign_in(client, texts, headers).json()["patient_id"]
    assert client.post(DELETE, headers=headers, json={"confirm": True}).status_code in (200, 202)
    assert client.post(DELETE, headers=headers, json={"confirm": True}).json()["status"] == "deleted"
    conn = db.connect()
    assert not any(purge.plan(conn, patient)["tables"].values())
    assert conn.execute("SELECT count(*) FROM account_phones").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM sms_codes WHERE device=?",
                        (installations.digest(headers["Authorization"][7:]),)).fetchone()[0] == 0
    assert client.post(SEND, headers=headers, json={"phone": NUMBER}).status_code == 401
    now.value += 60
    fresh = sign_in(client, texts, device())
    assert fresh.status_code == 201 and fresh.json()["patient_id"] != patient


def test_an_account_being_deleted_is_not_moved(client, texts, now):
    headers = device()
    sign_in(client, texts, headers)
    db.connect().execute("INSERT INTO account_deletions VALUES (?)", (installations.digest(headers["Authorization"][7:]),))
    now.value += 60
    refused = sign_in(client, texts, device())
    assert refused.status_code == 409 and refused.json()["reason"] == "account_deleting"


def test_a_failed_send_frees_the_number_and_reports_only_the_error_code(client, texts):
    texts.fail = sms.SendFailed("LimitExceeded.PhoneNumberDailyLimit")
    failed = client.post(SEND, headers=device(), json={"phone": NUMBER})
    assert failed.status_code == 503 and failed.json()["reason"] == "sms_send_failed"
    assert db.connect().execute("SELECT count(*) FROM sms_codes").fetchone()[0] == 0
    texts.fail = RuntimeError(f"https://example.invalid/?PhoneNumbers={NUMBER}")
    assert client.post(SEND, headers=device(), json={"phone": NUMBER}).status_code == 503
    texts.fail = None
    assert client.post(SEND, headers=device(), json={"phone": NUMBER}).status_code == 200
    log = (CONFIG.home / "logs" / "superline.log").read_text(encoding="utf-8")
    assert NUMBER not in log and '"code": "LimitExceeded.PhoneNumberDailyLimit"' in log and '"code": "internal"' in log
    assert sms.SendFailed(f"bad {NUMBER}").code == "unrecognised"


def test_a_lost_phone_key_turns_sign_in_off_instead_of_orphaning_numbers(client, texts, now):
    sign_in(client, texts, device())
    (CONFIG.secrets_dir / phone_login.KEY_FILE).unlink()
    assert body(client.get(METHODS))["login"]["sms"] is False
    now.value += 60
    refused = client.post(SEND, headers=device(), json={"phone": NUMBER})
    assert refused.status_code == 503 and refused.json()["reason"] == "sms_unavailable"
    assert not (CONFIG.secrets_dir / phone_login.KEY_FILE).exists()


def test_number_format():
    for raw in ("15400000001", "154 0000 0001", "+86 154-0000-0001", "0086 15400000001", "86 (154) 0000-0001"):
        assert phone_login.normalize(raw) == NUMBER, raw
    for raw in ("1540000000", "154000000012", "12400000001", "+1 15400000001", "１５４00000001", 15400000001, None):
        assert phone_login.normalize(raw) is None, raw
    assert phone_login.masked(NUMBER) == "154****0001"


# --- Provider settings and request signing ---------------------------------------------------------------------------

def test_provider_settings_report_what_is_missing(s1_home, monkeypatch):
    assert sms.status() == {"provider": "disabled", "ready": False, "problem": "disabled"}
    monkeypatch.setattr(CONFIG, "sms_provider", "tencent")
    assert "SUPERLINE_SMS_APP_ID" in sms.status()["problem"]
    monkeypatch.setattr(CONFIG, "sms_sign_name", "测试签名")
    monkeypatch.setattr(CONFIG, "sms_template", "100001")
    monkeypatch.setattr(CONFIG, "sms_app_id", "1400000000")
    assert sms.status()["problem"] == "sms-tencent.json is missing"
    secret = CONFIG.secrets_dir / "sms-tencent.json"
    secret.write_text('{"secret_id": "AKIDtest", "access_key_secret": "x"}')
    assert sms.status()["problem"] == "sms-tencent.json must be a JSON object with secret_id and secret_key"
    secret.write_text('{"secret_id": "AKIDtest", "secret_key": "test-key"}')
    monkeypatch.setattr(CONFIG, "sms_template_params", "minutes")
    assert "SUPERLINE_SMS_TEMPLATE_PARAMS" in sms.status()["problem"]
    monkeypatch.setattr(CONFIG, "sms_template_params", "code,minutes")
    assert sms.status() == {"provider": "tencent", "ready": True, "problem": None}
    assert isinstance(sms.sender(), sms.TencentSender) and phone_login.available()
    monkeypatch.setattr(CONFIG, "sms_provider", "aliyun")
    assert sms.status()["problem"] == "sms-aliyun.json is missing"
    (CONFIG.secrets_dir / "sms-aliyun.json").write_text('{"access_key_id": "LTAItest", "access_key_secret": "test"}')
    assert isinstance(sms.sender(), sms.AliyunSender)
    monkeypatch.setenv("SUPERLINE_SMS_PROVIDER", "other")
    with pytest.raises(ValueError):
        type(CONFIG)()


def test_tencent_signature_matches_the_documented_example():
    # https://cloud.tencent.com/document/api/382/52072 (the keys are the documentation's masked strings, used verbatim).
    payload = '{"Limit": 1, "Filters": [{"Values": ["\\u672a\\u547d\\u540d"], "Name": "instance-name"}]}'.encode()
    authorization = sms.tc3_authorization("AKID" + "*" * 32, "*" * 32, host="cvm.tencentcloudapi.com", service="cvm",
                                          action="DescribeInstances", payload=payload, timestamp=1551113065)
    assert authorization == (
        "TC3-HMAC-SHA256 Credential=AKID" + "*" * 32 + "/2019-02-25/cvm/tc3_request, "
        "SignedHeaders=content-type;host;x-tc-action, "
        "Signature=10b1a37a7301a02ca19a647ad722d5e43b4b3cff309d421d85b46093f6ab6c4f")


def test_aliyun_signature_matches_the_documented_example():
    # https://help.aliyun.com/zh/sdk/product-overview/v3-request-structure-and-signature, fixed-parameter example.
    query, headers = sms.acs3_request(
        "YourAccessKeyId", "YourAccessKeySecret", host="ecs.cn-shanghai.aliyuncs.com", action="RunInstances",
        version="2014-05-26", query={"RegionId": "cn-shanghai", "ImageId": "win2019_1809_x64_dtc_zh-cn_40G_alibase_20230811.vhd"},
        date="2023-10-26T10:22:32Z", nonce="3156853299f313e23d1673dc12e1703d")
    assert query == "ImageId=win2019_1809_x64_dtc_zh-cn_40G_alibase_20230811.vhd&RegionId=cn-shanghai"
    assert headers["x-acs-content-sha256"] == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    assert headers["authorization"] == (
        "ACS3-HMAC-SHA256 Credential=YourAccessKeyId,"
        "SignedHeaders=host;x-acs-action;x-acs-content-sha256;x-acs-date;x-acs-signature-nonce;x-acs-version,"
        "Signature=06563a9e1b43f5dfe96b81484da74bceab24a1d853912eee15083a6f0f3283c0")


async def test_tencent_send_sms_request_and_replies():
    seen = []

    def reply(request):
        seen.append(request)
        code = "Ok" if len(seen) == 1 else "LimitExceeded.PhoneNumberDailyLimit"
        return httpx.Response(200, json={"Response": {"SendStatusSet": [{"Code": code, "Message": f"+86{NUMBER} msg"}],
                                                      "RequestId": "r"}})

    sender = sms.TencentSender("AKIDtest", "test-key", app_id="1400000000", sign_name="测试签名", template="100001",
                               params=("code", "minutes"), transport=httpx.MockTransport(reply))
    url, headers, payload = sender.request(NUMBER, "123456", 5, timestamp=1764633600)
    assert url == "https://sms.tencentcloudapi.com/"
    assert json.loads(payload) == {"PhoneNumberSet": ["+86" + NUMBER], "SmsSdkAppId": "1400000000", "SignName": "测试签名",
                                   "TemplateId": "100001", "TemplateParamSet": ["123456", "5"]}
    assert {key: headers[key] for key in ("X-TC-Action", "X-TC-Version", "X-TC-Region", "X-TC-Timestamp", "Host")} == {
        "X-TC-Action": "SendSms", "X-TC-Version": "2021-01-11", "X-TC-Region": "ap-guangzhou",
        "X-TC-Timestamp": "1764633600", "Host": "sms.tencentcloudapi.com"}
    assert headers["Authorization"] == sms.tc3_authorization(
        "AKIDtest", "test-key", host="sms.tencentcloudapi.com", service="sms", action="SendSms", payload=payload,
        timestamp=1764633600)
    assert headers["Authorization"].startswith("TC3-HMAC-SHA256 Credential=AKIDtest/2025-12-02/sms/tc3_request, ")
    await sender.send(NUMBER, "123456", 5)
    sent = seen[0]
    assert sent.method == "POST" and str(sent.url) == url and sent.headers["host"] == "sms.tencentcloudapi.com"
    assert sent.headers["content-type"] == "application/json; charset=utf-8" and sent.headers["x-tc-action"] == "SendSms"
    with pytest.raises(sms.SendFailed) as failed:
        await sender.send(NUMBER, "123456", 5)
    assert failed.value.code == "LimitExceeded.PhoneNumberDailyLimit" and NUMBER not in str(failed.value)
    error = sms.TencentSender("AKIDtest", "test-key", app_id="1", sign_name="s", template="t", params=("code",),
                              transport=httpx.MockTransport(lambda request: httpx.Response(200, json={
                                  "Response": {"Error": {"Code": "AuthFailure.SignatureFailure", "Message": "x"}}})))
    with pytest.raises(sms.SendFailed) as failed:
        await error.send(NUMBER, "123456", 5)
    assert failed.value.code == "AuthFailure.SignatureFailure"


async def test_aliyun_send_sms_request_and_replies():
    seen = []

    def reply(request):
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(200, json={"Code": "OK", "Message": "OK", "BizId": "b", "RequestId": "r"})
        return httpx.Response(400, json={"Code": "isv.BUSINESS_LIMIT_CONTROL", "Message": f"{NUMBER} limited"})

    sender = sms.AliyunSender("LTAItest", "test-secret", sign_name="测试签名", template="SMS_100001", params=("code",),
                              transport=httpx.MockTransport(reply))
    url, headers, payload = sender.request(NUMBER, "123456", 5, date="2025-12-02T00:00:00Z", nonce="0" * 32)
    query, expected = sms.acs3_request(
        "LTAItest", "test-secret", host="dysmsapi.aliyuncs.com", action="SendSms", version="2017-05-25",
        query={"PhoneNumbers": NUMBER, "SignName": "测试签名", "TemplateCode": "SMS_100001",
               "TemplateParam": '{"code":"123456"}'}, date="2025-12-02T00:00:00Z", nonce="0" * 32)
    assert url == f"https://dysmsapi.aliyuncs.com/?{query}" and headers == expected and payload == b""
    assert query == ("PhoneNumbers=15400000001&SignName=%E6%B5%8B%E8%AF%95%E7%AD%BE%E5%90%8D&TemplateCode=SMS_100001"
                     "&TemplateParam=%7B%22code%22%3A%22123456%22%7D")
    await sender.send(NUMBER, "123456", 5)
    sent = seen[0]
    # httpx must send the signed query byte for byte, or the provider computes another signature.
    assert sent.method == "POST" and sent.url.query.decode() == query and sent.content == b""
    assert sent.headers["x-acs-action"] == "SendSms" and sent.headers["x-acs-version"] == "2017-05-25"
    assert sent.headers["authorization"].startswith("ACS3-HMAC-SHA256 Credential=LTAItest,SignedHeaders=host;")
    with pytest.raises(sms.SendFailed) as failed:
        await sender.send(NUMBER, "123456", 5)
    assert failed.value.code == "isv.BUSINESS_LIMIT_CONTROL"

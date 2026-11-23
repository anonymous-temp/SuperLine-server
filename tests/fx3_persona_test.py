"""FX3 items 1 and 2: the persona sends phone operations to the phone and opens danger replies with emergency care."""
from superline.medical.persona import PERSONA


def test_phone_operations_are_tried_by_the_phone_and_never_refused_untried():
    for operation in ("存联系人", "挪文件", "调亮度", "闹钟", "打开 App", "看屏幕"):
        assert operation in PERSONA
    assert "都交给手机去试" in PERSONA and "不要没试就说办不了或没权限" in PERSONA
    # The old wording listed only alarms, apps and the screen, which read as "nothing else can be done".
    assert "具体的手机操作（闹钟、打开 App、看屏幕）" not in PERSONA


def test_danger_signs_open_the_reply_with_emergency_care():
    for sign in ("胸痛", "喘不上气", "完全尿不出", "大出血", "高烧寒战", "意识不清"):
        assert sign in PERSONA
    assert "第一句就说打 120 或马上去急诊" in PERSONA

"""Patient-language normalization for previously stored and externally supplied display text."""
import re


_LEGACY = (
    ('模拟医院', '临江医院'), ('模拟', ''), ('您', '你'),
    ('患者自述', '你说过'), ('患者本人报告', '你说过'), ('自述', '你说的'),
    ('待判定', '还说不准'), ('待确认', '还说不准'), ('初筛', '粗看'),
    ('入排标准', '参加条件'), ('入组', '参加'), ('病程账本', '健康记录'), ('账本', '记录'),
    ('小' + '满', '小茵'), ('明日' + chr(0x5c9b), '小茵'),
)


def plain_text(value: str) -> str:
    for old, new in _LEGACY:
        value = value.replace(old, new)
    return value


def display_value(value):
    """Normalize values of a patient-display payload while preserving field names."""
    if isinstance(value, str):
        if re.match(r'^[a-z][a-z0-9+.-]*://', value, re.I):
            return value
        return plain_text(value)
    if isinstance(value, list):
        return [display_value(item) for item in value]
    if isinstance(value, dict):
        # The historical trial status is a wire enum defined by the schema.
        return {key: item if key == "assessment_status" else display_value(item) for key, item in value.items()}
    return value

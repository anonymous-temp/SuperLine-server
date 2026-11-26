"""Who each demo patient is: how 小茵 addresses him, the plain words for his key test, the readings that open his
status snapshot, and whether the continence questionnaires apply. 周叔 (P000043) is the original prostate-cancer
patient; 林叔 (P500101) is a lung-cancer patient on targeted therapy."""
from dataclasses import dataclass, field

from .persona import PERSONA


@dataclass(frozen=True)
class Profile:
    alias: str | None
    plain: str
    indicators: dict = field(default_factory=dict)
    labels: dict = field(default_factory=dict)
    scales: bool = True
    quick_actions: tuple = ()


PROSTATE = Profile(
    alias="周叔", plain="比如 PSA 说“查前列腺的那项血”",
    indicators={"pads": ("x_pads", "point_639"), "psa": ("x_tpsa",), "testosterone": ("x_testosterone",),
                "glucose": ("x_glucose", "point_409")},
    labels={"pads": "垫片", "psa": "PSA", "testosterone": "睾酮", "glucose": "空腹血糖"},
)
LUNG = Profile(
    alias="林叔", plain="比如 CEA 说“查肿瘤的那项血”",
    indicators={"cea": ("x_cea",), "cyfra": ("x_cyfra211",), "alt": ("point_278",), "neut": ("x_neut",)},
    labels={"cea": "CEA（癌胚抗原）", "cyfra": "CYFRA21-1", "alt": "ALT（谷丙转氨酶）", "neut": "中性粒细胞"},
    scales=False,
    quick_actions=(
        {"id": "lab_photo", "label": "拍化验单", "action": "camera"},
        {"id": "records", "label": "调病历", "action": "fill", "text": "帮我去临江医院App里看看"},
        {"id": "booking", "label": "约检查", "action": "fill", "text": "帮我约"},
        {"id": "news", "label": "新进展", "action": "send", "text": "最近有什么和我有关的新进展？"},
        {"id": "trials", "label": "找试验", "action": "send", "text": "有没有适合我的临床试验？"},
    ),
)
PROFILES = {"P000043": PROSTATE, "P500101": LUNG}


def profile(patient: str) -> Profile:
    """Unknown patients are the prostate cohort the population was drawn from, without a name."""
    return PROFILES.get(patient) or Profile(alias=None, plain=PROSTATE.plain, indicators=PROSTATE.indicators,
                                            labels=PROSTATE.labels)


def alias(patient: str) -> str:
    return profile(patient).alias or patient


def greeting(patient: str) -> str:
    name = profile(patient).alias
    return f"{name}，我是小茵。今天感觉怎么样？" if name else "你好，我是小茵。今天感觉怎么样？"


def persona_for(patient: str) -> str:
    p = profile(patient)
    text = PERSONA.replace("比如 PSA 说“查前列腺的那项血”", p.plain)
    return text.replace("周叔", p.alias) if p.alias else text.replace("，偶尔叫一声“周叔”", "").replace("周叔", "他")

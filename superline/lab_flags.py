"""Interpret numeric laboratory reference intervals and explicit report markers."""
import re
import unicodedata
from decimal import Decimal

NUMBER = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?"
INTERVAL = re.compile(rf"({NUMBER})\s*[-–—~～至到]\s*({NUMBER})")
LIMIT = re.compile(rf"(<=|>=|[<>≤≥])\s*({NUMBER})")
REPORT_MARKS = {"↑": "↑", "↓": "↓", "H": "↑", "L": "↓", "高": "↑", "低": "↓", "偏高": "↑", "偏低": "↓"}


def _literal(text):
    return unicodedata.normalize("NFKC", str(text)).strip().replace("−", "-").replace("≦", "≤").replace("≧", "≥")


def bounds(reference):
    """Return (lower, upper), each bound a (number, inclusive) pair or None."""
    text = _literal(reference)
    if match := INTERVAL.fullmatch(text):
        lower, upper = map(Decimal, match.groups())
        return ((lower, True), (upper, True)) if lower <= upper else None
    if match := LIMIT.fullmatch(text):
        operator, number = match.groups()
        bound = (Decimal(number), operator in {"<=", ">=", "≤", "≥"})
        return (None, bound) if operator.startswith(("<", "≤")) else (bound, None)
    return None


def flag(value, reference=None, *, qualifier=None, report_flag=None):
    interval = bounds(reference)
    if interval is None:
        arrow = REPORT_MARKS.get(str(report_flag).strip(), "")
        return {"flag": arrow, "flag_source": "report", "flag_label": f"{arrow}（报告标注）"} if arrow else {"flag": ""}
    text = _literal(value)
    if match := LIMIT.fullmatch(text):
        qualifier, text = match.groups()
    if not re.fullmatch(NUMBER, text):
        return {"flag": ""}
    measured = Decimal(text)
    lower, upper = interval
    arrow = ""
    if lower and qualifier not in {">", ">=", "≥"}:
        edge, inclusive = lower
        if measured < edge or (measured == edge and (qualifier == "<" or not inclusive)):
            arrow = "↓"
    if upper and qualifier not in {"<", "<=", "≤"}:
        edge, inclusive = upper
        if measured > edge or (measured == edge and (qualifier == ">" or not inclusive)):
            arrow = "↑"
    return {"flag": arrow, "flag_source": "reference_range"}

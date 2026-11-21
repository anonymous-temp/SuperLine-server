"""Calendar labels for patient-facing context and receipts."""
from datetime import date, timedelta

WEEKDAYS = "一二三四五六日"


def weekday(day: date) -> str:
    return f"周{WEEKDAYS[day.weekday()]}"


def date_table(today: date) -> list[str]:
    relative_days = ("今天", "明天", "后天")
    weeks = ("本", "下", "下下")
    lines = []
    for offset in range(14):
        day = today + timedelta(days=offset)
        name = weekday(day)
        labels = [relative_days[offset]] if offset < len(relative_days) else []
        labels.append(weeks[(today.weekday() + offset) // 7] + name)
        lines.append(f"{day:%m-%d} {name}（{'、'.join(labels)}）")
    return lines

"""Disease specs (data/diseases/*.json): states, outcomes, goals, actions and model parameters.

The engine holds no disease constant. A spec's `model.kind` names the model family that reads it."""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cached_property, lru_cache
from pathlib import Path

DIR = Path(__file__).resolve().parents[2] / "data" / "diseases"


class SpecError(ValueError):
    """A disease spec is malformed."""


@dataclass(frozen=True, eq=False)
class Spec:
    raw: dict

    @property
    def id(self) -> str:
        return self.raw["id"]

    @property
    def code(self) -> int:
        return codes()[self.id]

    @property
    def kind(self) -> str:
        return self.raw["model"]["kind"]

    @property
    def model(self) -> dict:
        return self.raw["model"]

    @property
    def states(self) -> list[dict]:
        return self.raw["states"]

    @property
    def goal(self) -> dict:
        return self.raw["goal"]

    @property
    def outcome(self) -> dict:
        return self.raw["outcome"]

    @property
    def horizon(self) -> dict:
        return self.raw["horizon"]

    @property
    def population(self) -> dict:
        return self.raw["population"]

    @property
    def state_field(self) -> str:
        return self.population["state_field"]

    @cached_property
    def actions(self) -> dict[str, dict]:
        return {action["id"]: action for action in self.raw.get("actions", ())}

    def state_index(self, state_id: str) -> int:
        return next(i for i, state in enumerate(self.states) if state["id"] == state_id)

    def option(self, action_id: str, value) -> dict | None:
        action = self.actions[action_id]
        return next((row for row in action.get("options", ()) if row["value"] == value), None)

    def forks(self) -> list[dict]:
        """2-3 alternative scenarios shown as branches from the same centre."""
        if "forks" in self.raw:
            return [dict(row) for row in self.raw["forks"]]
        return [{"zh": fork["zh"], "scenario": {action["id"]: fork["value"]}}
                for action in self.raw.get("actions", ()) for fork in action.get("forks", ())]

    def scenario_label(self, scenario: dict | None) -> str | None:
        if not scenario:
            return None
        for fork in self.forks():
            if fork["scenario"] == scenario:
                return fork["zh"]
        words = []
        for key, value in scenario.items():
            option = self.option(key, value) if self.actions.get(key, {}).get("kind") == "choice" else None
            words.append(option["zh"] if option else f"{self.actions[key]['zh']} {value}")
        return "、".join(words)

    @property
    def public(self) -> dict:
        """What a page needs to label this disease: words only, no parameters."""
        return {
            "id": self.id, "name": self.raw["name"], "short": self.raw["short"],
            "states": [{"id": s["id"], "zh": s["zh"]} for s in self.states],
            "outcome": {key: self.outcome[key] for key in ("id", "zh", "unit", "display") if key in self.outcome}
            | ({"upper_normal": self.outcome["upper_normal"]} if "upper_normal" in self.outcome else {}),
            "goal": {key: self.goal[key] for key in ("id", "kind", "zh", "achieved", "pending", "headline", "threshold")
                     if key in self.goal},
            "time_on": {"zh": self.raw["time_on"]["zh"]},
            "horizon": self.horizon,
            "forks": self.forks(),
            "regimen": self.raw.get("regimen", []),
        }


def course_items(raw: dict):
    """(section, item) for every object of a spec's `course` block that states something: each must cite a source."""
    course = raw.get("course") or {}
    for section in ("follow_up", "early_signals", "branches"):
        for item in course.get(section, ()):
            yield section, item
            for part in ("checks", "ask_doctor"):
                for entry in item.get(part, ()):
                    yield f"{section}.{part}", entry


def _validate(raw: dict, path: Path) -> dict:
    required = ("id", "order", "name", "short", "identify", "states", "outcome", "goal", "time_on",
                "horizon", "model", "population")
    missing = [key for key in required if key not in raw]
    if missing:
        raise SpecError(f"{path.name}: missing {', '.join(missing)}")
    if raw["id"] != path.stem:
        raise SpecError(f"{path.name}: id must equal the file name")
    if raw["goal"]["kind"] not in ("reach", "keep"):
        raise SpecError(f"{path.name}: goal.kind must be reach or keep")
    sources = {row["id"] for row in raw.get("sources", ())}
    for action in raw.get("actions", ()):
        if action.get("source") and action["source"] not in sources:
            raise SpecError(f"{path.name}: action {action['id']} cites an unknown source")
    for section, item in course_items(raw):
        if item.get("source") not in sources:
            raise SpecError(f"{path.name}: course {section} item cites no known source")
    return raw


@lru_cache(maxsize=1)
def specs() -> tuple[Spec, ...]:
    rows = [_validate(json.loads(path.read_text(encoding="utf-8")), path) for path in sorted(DIR.glob("*.json"))]
    rows.sort(key=lambda raw: (raw["order"], raw["id"]))
    if not rows:
        raise SpecError("no disease specs")
    return tuple(Spec(raw) for raw in rows)


@lru_cache(maxsize=1)
def codes() -> dict[str, int]:
    return {spec.raw["id"]: code for code, spec in enumerate(specs())}


def get(disease_id: str) -> Spec:
    for spec in specs():
        if spec.id == disease_id:
            return spec
    raise KeyError(disease_id)


def by_code(code: int) -> Spec | None:
    all_specs = specs()
    return all_specs[code] if 0 <= code < len(all_specs) else None


def identify(point_keys, cohort_disease: str | None = None) -> Spec | None:
    """The disease named by recorded point keys (exact ids, weighted by each spec), else the cohort profile's.

    None when nothing on record names a disease: callers answer "not enough data", never a default."""
    keys = set(point_keys)
    best, best_score = None, 0
    for spec in specs():
        rule = spec.raw["identify"]
        score = sum(weight for point, weight in rule["points"].items() if point in keys)
        if score >= rule["min_score"] and score > best_score:
            best, best_score = spec, score
    if best is not None:
        return best
    if cohort_disease is not None:
        try:
            return get(cohort_disease)
        except KeyError:
            return None
    return None

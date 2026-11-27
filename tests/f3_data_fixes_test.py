from copy import deepcopy
from types import SimpleNamespace

import numpy as np
import pytest

from superline import clock, population
from superline.integrations import frontier, trials_catalogue
from superline.population.prescreen import prescreen


@pytest.mark.parametrize("criteria", [{}, {"age_min": 18}, {"condition": ""}])
def test_prescreen_needs_a_disease_condition(criteria):
    result = prescreen(SimpleNamespace(n=3, arrays={}), criteria)
    assert (result["eligible"], result["uncertain"]) == (0, 3)
    assert result["patients_sample"] == []
    assert result["unknown_fields"] == {"condition": 3}


@pytest.mark.parametrize(("trial_id", "criteria", "field"), [
    ("NCT06511141", {}, "condition"),
    ("ChiCTR2500102249", {"condition": "prostate_cancer", "age_max": 0}, "criteria"),
])
def test_catalogue_counts_incomplete_trial_criteria_as_uncertain(monkeypatch, trial_id, criteria, field):
    catalogue = deepcopy(trials_catalogue.load())
    trial = next(trial for trial in catalogue["trials"] if trial["trial_id"] == trial_id)
    trial["criteria"] = criteria
    assert trials_catalogue.validate(catalogue) == []
    monkeypatch.setattr(trials_catalogue, "load", lambda: catalogue)
    state = SimpleNamespace(n=3, arrays={"age": np.array([50, 60, 70])})
    monkeypatch.setattr(population, "prescreen", lambda criteria: prescreen(state, criteria))
    result = trials_catalogue.prescreen_population(trial_id, publish=False)
    assert (result["eligible"], result["uncertain"]) == (0, 3)
    assert result["unknown_fields"] == {field: 3}
    assert result["patients_sample"] == []


def test_only_definite_adt_matches_count_at_population_scale(monkeypatch):
    # The only arrays needed for a disease-and-ADT query fit comfortably in memory.
    status = np.repeat(np.array([1, 0, -1], dtype=np.int8), [176_000, 200_000, 24_000])
    state = SimpleNamespace(n=len(status), arrays={"on_adt": status})
    monkeypatch.setattr(population, "prescreen", lambda criteria: prescreen(state, criteria))
    item = {"title": "前列腺癌 ADT 与心血管结局",
            "population_criteria": {"condition": "prostate_cancer", "on_adt": True}}
    assert frontier.population_relevance(item) == {"relevant": 176_000, "basis": "population"}


def test_frontier_population_scope_reads_metadata_and_leaves_untagged_text_unassessed(monkeypatch):
    seen = []

    def count(criteria):
        seen.append(criteria)
        return 14

    monkeypatch.setattr(population, "count_relevant", count)
    assert frontier.population_relevance({"title": "一则研究报道", "tags": ["prostatic-neoplasms"]})["relevant"] == 14
    assert seen == [{"condition": "prostate_cancer"}]
    assert frontier.population_relevance({"title": "术后盆底训练与尿控恢复"})["relevant"] == 0
    for title in ("膀胱癌术后尿失禁", "女性术后盆底训练", "eLife：激素信号延长寿命", "广告监管与居家睾酮检测"):
        assert frontier.population_relevance({"title": title})["relevant"] == 0
    assert len(seen) == 1

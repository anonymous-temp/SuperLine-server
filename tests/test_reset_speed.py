"""A patient reset must not scan the facts table once per deleted row (self-referencing child key)."""


def test_facts_supersedes_has_child_key_index(tmp_db):
    indexes = [[c[2] for c in tmp_db.execute(f"PRAGMA index_info({row[1]})")]
               for row in tmp_db.execute("PRAGMA index_list(facts)")]
    assert ["supersedes"] in indexes
    plan = " ".join(str(tuple(r)) for r in tmp_db.execute("EXPLAIN QUERY PLAN SELECT 1 FROM facts WHERE supersedes=?", (1,)))
    assert "facts_supersedes" in plan

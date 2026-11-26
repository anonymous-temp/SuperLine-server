"""林叔 (P388801), the lung-cancer demo patient: reset his local rows and seed his earlier 临江医院 results before the
11-24 report, his age and a one-line history. Runs inside the server (operator route), so the ledger write
path, the clock and the event bus are the server's own."""
from .. import db, ledger

PATIENT = "P388801"
HISTORY = {
    "2026-04-02": {"x_cea": 48.6, "x_cyfra211": 8.9, "x_nse": 14.2, "x_age": 64},
    "2026-06-15": {"x_cea": 6.2, "x_cyfra211": 3.5},
    "2026-09-12": {"x_cea": 3.1, "x_cyfra211": 2.6, "point_278": 35, "point_277": 28},
    "2026-10-27": {"x_cea": 4.6, "x_cyfra211": 3.0, "x_wbc": 4.1, "x_neut": 2.30, "x_hgb": 126, "x_plt": 168,
                   "point_278": 41, "point_277": 33},
}
NOTE = ("2026-04-17", "右肺下叶浸润性腺癌 IVA 期（cT1cN2M1b，L3 骨转移），EGFR 19 外显子缺失；"
                      "2026-04-20 起口服奥希替尼 80 mg 每日 1 次，唑来膦酸 4 mg 每 4 周 1 次。临江医院肿瘤内科沈慧敏主任随访。")


def reset_and_seed():
    with db.tx() as conn:
        removed = 0
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            table = row["name"]
            if "patient" in {col["name"] for col in conn.execute(f"PRAGMA table_info({table})")}:
                removed += conn.execute(f"DELETE FROM {table} WHERE patient=?", (PATIENT,)).rowcount
        for day, values in HISTORY.items():
            ledger.store_batch(conn, [], PATIENT, values, day, "seed", source_text="临江医院既往检验")
        ledger.store_batch(conn, [], PATIENT, {"x_note": NOTE[1]}, NOTE[0], "seed", source_text="临江医院出院小结")
    return {"patient": PATIENT, "removed": removed, "seeded": sum(len(v) for v in HISTORY.values()) + 1}

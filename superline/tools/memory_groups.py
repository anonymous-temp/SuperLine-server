"""Which shelf of 我的记忆 a remembered line belongs on: one model call per batch of new lines, cached by text."""
import json
import logging
from hashlib import sha256

from .. import db
from ..integrations import frontier
from ..integrations.base import Unavailable

log = logging.getLogger("superline.memory_groups")
GROUPS = ("health", "medication", "habit", "family", "other")
SYSTEM = (
    "把关于一位患者的每条短记录分到一个组：health（身体情况、病史、症状、检查结果）、medication（用药、打针、"
    "药的反应）、habit（日常习惯、偏好、作息、饮食、运动、称呼）、family（家人、朋友、联系人）、other（其他）。"
    "只输出一个 JSON 数组，按输入顺序给每条一个组名，不要别的文字。")


def _table(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS memory_groups (patient TEXT NOT NULL, text_hash TEXT NOT NULL, "
                 "grp TEXT NOT NULL, PRIMARY KEY (patient, text_hash))")
    return conn


def _key(text):
    return sha256(text.encode()).hexdigest()[:24]


async def assign(patient, items):
    """Set item["group"] on each; lines the model could not place stay `other` and are asked again next time."""
    conn = _table(db.connect())
    known = {row[0]: row[1] for row in conn.execute("SELECT text_hash, grp FROM memory_groups WHERE patient=?", (patient,))}
    fresh = [item for item in items if _key(item["text"]) not in known][:40]
    if fresh:
        try:
            out = await frontier.llm_chat([{"role": "system", "content": SYSTEM},
                                           {"role": "user", "content": "\n".join(f"{n + 1}. {item['text']}" for n, item in enumerate(fresh))}], 400)
            parsed = frontier._json_obj(out)
            if isinstance(parsed, list) and len(parsed) == len(fresh):
                with db.tx() as tx:
                    _table(tx)
                    for item, group in zip(fresh, parsed):
                        if group in GROUPS:
                            known[_key(item["text"])] = group
                            tx.execute("INSERT OR REPLACE INTO memory_groups VALUES (?,?,?)", (patient, _key(item["text"]), group))
        except Unavailable as exc:
            log.info("memory groups deferred: %s", exc)
    for item in items:
        item["group"] = known.get(_key(item["text"]), "other")
    return items

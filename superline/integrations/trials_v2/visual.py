"""What the patient pages and chat cards draw for a trial: chips, the match bar, the criteria list, the sites."""
from . import screening

NOT_WRITTEN = "登记里没写"
CITY_ZH = {
    "Beijing": "北京", "Shanghai": "上海", "Tianjin": "天津", "Chongqing": "重庆", "Guangzhou": "广州", "Shenzhen": "深圳",
    "Hangzhou": "杭州", "Nanjing": "南京", "Wuhan": "武汉", "Chengdu": "成都", "Xi'an": "西安", "Xian": "西安",
    "Zhengzhou": "郑州", "Changsha": "长沙", "Jinan": "济南", "Qingdao": "青岛", "Shenyang": "沈阳", "Harbin": "哈尔滨",
    "Changchun": "长春", "Dalian": "大连", "Hefei": "合肥", "Fuzhou": "福州", "Xiamen": "厦门", "Nanchang": "南昌",
    "Kunming": "昆明", "Lanzhou": "兰州", "Taiyuan": "太原", "Shijiazhuang": "石家庄", "Urumqi": "乌鲁木齐",
    "Guiyang": "贵阳", "Nanning": "南宁", "Hohhot": "呼和浩特", "Yinchuan": "银川", "Xining": "西宁", "Haikou": "海口",
    "Suzhou": "苏州", "Wuxi": "无锡", "Ningbo": "宁波", "Wenzhou": "温州", "Jinhua": "金华", "Dongyang": "东阳",
    "Hong Kong": "香港", "Taipei": "台北", "Macau": "澳门", "Tianjin Municipality": "天津",
}
SITE_STATUS_RANK = {"RECRUITING": 0, "ENROLLING_BY_INVITATION": 1, "NOT_YET_RECRUITING": 2}
SITE_STATUS_ZH = {"RECRUITING": "招募中", "NOT_YET_RECRUITING": "还没开始", "ENROLLING_BY_INVITATION": "仅受邀"}
DESIGN_MASKING = {"开放标签": "开放", "单盲": "单盲", "双盲": "双盲", "三盲": "三盲", "四盲": "四盲"}


def city_zh(city):
    return CITY_ZH.get(city, city) if city else None


def design_chips(design):
    chips = []
    if not isinstance(design, dict):
        return chips
    if isinstance(design.get("randomized"), bool):
        chips.append("随机对照" if design["randomized"] else "非随机")
    if design.get("study_type") == "OBSERVATIONAL":
        chips.append("观察性")
    if design.get("masking") and design["masking"] in DESIGN_MASKING:
        chips.append(DESIGN_MASKING[design["masking"]])
    if isinstance(design.get("multicenter"), bool):
        chips.append("多中心" if design["multicenter"] else "单中心")
    return chips


def sites_view(sites):
    """Sites as the registry gave them, recruiting ones first; no distance is claimed because the patient's place is not on file."""
    rows = [{"name": site.get("name"), "city": city_zh(site.get("city")), "status": SITE_STATUS_ZH.get(site.get("status"))}
            for site in sorted(sites or [], key=lambda s: SITE_STATUS_RANK.get(s.get("status"), 3))]
    return rows


def criteria_view(card):
    """Each criterion with his status and the record fact it rests on; {effect: none} when it has not been checked yet."""
    match = card.get("match") or {}
    rows = None
    if match.get("status") == "done" and not match.get("historical") and match.get("criteria"):
        rows = match["criteria"]
    elif card.get("assessment"):
        rows = card["assessment"]
    out = []
    if rows is not None:
        for row in rows:
            kind = "inclusion" if row.get("kind") in ("inclusion", "入选") else "exclusion"
            effect = row.get("effect") or "unknown"
            out.append({"kind": kind, "text": row.get("text"), "effect": effect, "reason": row.get("reason") or None,
                        "needs": row.get("needs") or None})
        return out
    return [{"kind": c["kind"], "text": c["text"], "effect": "none", "reason": None, "needs": None}
            for c in screening.criteria_for(card)]


def counts_of(criteria):
    counts = {"pass": 0, "unknown": 0, "blocks": 0}
    for row in criteria:
        counts[row["effect"] if row["effect"] in counts else "unknown"] += 1
    return counts


def visual(card):
    criteria = criteria_view(card)
    sites = sites_view(card.get("sites"))
    recruiting_sites = [s for s in sites if s["status"] == "招募中" and s["city"]]
    cities = list(dict.fromkeys(s["city"] for s in sites if s["city"]))
    lead_city = (recruiting_sites[0]["city"] if recruiting_sites else cities[0] if cities else None)
    match = card.get("match") or {}
    needs = list(card.get("open_questions") or [])
    if match.get("status") == "done" and not match.get("historical"):
        needs = list(match.get("open_questions") or needs)
    checked = any(row["effect"] != "none" for row in criteria)
    return {
        "chips": design_chips(card.get("design")),
        "lead_city": lead_city, "site_count": len(sites), "city_count": len(cities),
        "counts": counts_of(criteria) if criteria else None,
        "checked": checked,
        "criteria": criteria, "missing": needs if checked else [], "sites": sites,
    }

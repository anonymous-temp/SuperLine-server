"""Lab live check against the running Super-Line server (reads tokens from the secrets dir; prints no secrets)."""
import json, sys, time, urllib.request
CHECK_PATIENT = __import__("os").environ["SUPERLINE_CHECK_PATIENT"]  # any patient id; none is built in
S = "/root/superline/secrets"; B = "http://127.0.0.1:8791"
dev = next(key for key, owner in json.load(open(f"{S}/devices.json")).items() if owner == CHECK_PATIENT); op = open(f"{S}/operator.token").read().strip()
def req(method, path, body=None, auth=None, raw=False):
    r = urllib.request.Request(B + path, method=method, data=json.dumps(body).encode() if body is not None else None, headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    if auth == "dev": r.add_header("Authorization", "Bearer " + dev)
    try:
        with urllib.request.urlopen(r, timeout=120) as resp:
            data = resp.read(); return resp.status, (data if raw else json.loads(data or b"{}"))
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:300]
def mcp(name, args):
    st, d = req("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}, "dev")
    if st != 200: return st, d
    sc = d.get("result", {}).get("structuredContent") or json.loads(d["result"]["content"][0]["text"]); return st, sc
t = time.time()
st, d = req("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "check", "version": "1"}}}, "dev"); print("initialize", st)
st, d = req("POST", "/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, "dev"); print("tools/list", st, len(d["result"]["tools"]))
for name, args in [("today", {}), ("status_read", {}), ("mem_open", {}), ("mem_list", {}), ("news_for_me", {}), ("trial_prescreen", {"limit": 3}), ("forecast", {"weeks": 16, "pfmt_sets_per_day": 3}), ("kb_label", {"drug": "瑞维鲁胺", "section": "adverse"})]:
    t0 = time.time(); st, sc = mcp(name, args)
    ok = isinstance(sc, dict) and sc.get("ok")
    summ = (json.dumps(sc.get("data") if ok else sc.get("error") if isinstance(sc, dict) else sc, ensure_ascii=False) or "")[:220]
    print(f"{name:16s} {st} ok={ok} {time.time()-t0:.1f}s {summ}")
st, snap = req("GET", f"/api/v1/snapshot?k={op}"); print("snapshot", st, snap.get("totals") if isinstance(snap, dict) else snap, snap.get("levels") if isinstance(snap, dict) else "")
st, card = req("GET", f"/api/v1/patients/{CHECK_PATIENT}?k={op}"); print("patient card", st, list(card.keys())[:14] if isinstance(card, dict) else card)
print("total", round(time.time() - t, 1), "s")

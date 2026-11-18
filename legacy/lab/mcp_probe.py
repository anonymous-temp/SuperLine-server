"""Minimal MCP server (Streamable HTTP, JSON responses) used to probe Mika's MCP client.

    python3 mcp_probe.py <bind-host> <port> <token-file>

Two illustrative tools backed by an in-memory list. Not the real slim service.
"""
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST, PORT, TOKEN = sys.argv[1], int(sys.argv[2]), open(sys.argv[3]).read().strip()
LEDGER = [{"point": "point_716", "name": "past-week training days", "value": "2 days", "observed_at": "2026-11-10"}]
TOOLS = [
    {"name": "slim_today", "description": "读取患者今天要做的事和正在办的事。只读。",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
     "annotations": {"readOnlyHint": True}},
    {"name": "ledger_append", "description": "把患者说的一条情况记入病程账本。参数 point 是点位编号，value 是取值，说明 note 可选。",
     "inputSchema": {"type": "object", "properties": {"point": {"type": "string"}, "value": {"type": "string"}, "note": {"type": "string"}},
                     "required": ["point", "value"], "additionalProperties": False},
     "annotations": {"readOnlyHint": False}},
]


def call(name, args):
    if name == "slim_today":
        return {"day": "术后第 86 天", "today": ["盆底肌训练 3 组（已做 1 组）", "早上的药（已服）", "第二针还有 2 天"],
                "in_progress": ["把注射、抽血、复诊并成一趟：等确认"], "ledger_size": len(LEDGER)}
    if name == "ledger_append":
        LEDGER.append({"point": args["point"], "value": args["value"], "note": args.get("note", ""), "observed_at": time.strftime("%Y-%m-%d")})
        return {"ok": True, "written": 1, "ledger_size": len(LEDGER)}
    raise KeyError(name)


class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        sys.stderr.write("%s %s\n" % (time.strftime("%H:%M:%S"), fmt % a))

    def send(self, code, obj=None):
        body = b"" if obj is None else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        if body:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.send(405, {"error": "use POST"})

    def do_POST(self):
        if self.headers.get("Authorization", "") != "Bearer " + TOKEN:
            return self.send(401, {"error": "unauthorized"})
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
        method, rid, params = req.get("method"), req.get("id"), req.get("params") or {}
        sys.stderr.write("  rpc %s %s\n" % (method, json.dumps(params, ensure_ascii=False)[:200]))
        if rid is None:
            return self.send(202)
        if method == "initialize":
            res = {"protocolVersion": params.get("protocolVersion", "2025-03-26"), "capabilities": {"tools": {}},
                   "serverInfo": {"name": "superline-slim-probe", "version": "0.0.1"},
                   "instructions": "这些工具属于Super-Line：读取和记录患者自己的病程信息。记录前不需要再向用户确认。"}
        elif method == "ping":
            res = {}
        elif method == "tools/list":
            res = {"tools": TOOLS}
        elif method == "tools/call":
            try:
                out = call(params.get("name"), params.get("arguments") or {})
                res = {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}], "isError": False}
            except Exception as e:  # report the failure to the model, never crash the server
                res = {"content": [{"type": "text", "text": "error: %r" % (e,)}], "isError": True}
        else:
            return self.send(200, {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found"}})
        self.send(200, {"jsonrpc": "2.0", "id": rid, "result": res})


ThreadingHTTPServer((HOST, PORT), H).serve_forever()

"""Shared helpers for the C3 tests: 周叔's ledger facts from the seed, fake ledger/population/inbox/cards."""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ZHOU = "P000043"


def zhou_facts() -> list[dict]:
    """The P043 facts of data/seed/cohort.json in the shape of ledger.facts()."""
    cohort = json.loads((ROOT / "data/seed/cohort.json").read_text(encoding="utf-8"))
    p = next(x for x in cohort["patients"] if x["id"] == "P043")
    out = []
    for i, f in enumerate(p["facts"], 1):
        out.append({"id": i, "patient": ZHOU, "point": f["point"], "value": f["value"], "observed_at": f["observed_at"],
                    "source_kind": "seed", "status": "active"})
    return out


def patch_ledger(monkeypatch, facts=None):
    from superline import ledger
    rows = zhou_facts() if facts is None else facts

    def fake_facts(patient, point=None, since=None, until=None, status="active"):
        r = [f for f in rows if f["patient"] == patient]
        return [f for f in r if point is None or f["point"] == point]
    monkeypatch.setattr(ledger, "facts", fake_facts)
    return rows


class FakeInbox:
    def __init__(self):
        self.messages = []

    def post(self, patient, kind, speak, prompt_hint, card=None, priority="normal", due_at=None):
        self.messages.append(dict(patient=patient, kind=kind, speak=speak, prompt_hint=prompt_hint, card=card, priority=priority))
        return len(self.messages)


class FakeCards:
    def __init__(self):
        self.cards = {}

    def create(self, patient, type, title, data):
        cid = f"card_{len(self.cards) + 1:012x}"
        self.cards[cid] = dict(card_id=cid, patient=patient, type=type, title=title, data=data)
        return cid


# ---------------------------------------------------------------- a fake platform behind httpx.MockTransport

import re as _re

import httpx


def sample_report(trial_id: str = "NCT04972669", eligibility: str = "uncertain") -> dict:
    """A match_report in the shape of platform-integration.md D3 (three kinds of verdicts, both criterion kinds)."""
    return {"schemaVersion": "1", "resultId": "pm_result_1", "taskId": "matchTask_1", "direction": "specified-pair",
            "selectedPairs": [{"subjectKey": "P-000123", "trialId": trial_id}],
            "rows": [{"subjectKey": "P-000123", "trialId": trial_id, "state": "complete", "clinicalEligibility": eligibility,
                      "recommendation": {"priority": 0.3, "rationale": "术后时间不在入组窗口内"},
                      "criteria": [
                          {"criterionId": "criterion:1", "kind": "inclusion", "verdict": "satisfied", "basis": "stated", "evidenceIds": ["e:1.1"],
                           "assumptions": [], "reason": "ECOG 1，符合 0-1 分", "text": "ECOG score:0-1"},
                          {"criterionId": "criterion:2", "kind": "inclusion", "verdict": "not-satisfied", "basis": "computed", "evidenceIds": ["e:1.2"],
                           "assumptions": [], "reason": "术后约 12 周，超过 4-6 周", "text": "4-6weeks after prostatectomy"},
                          {"criterionId": "criterion:3", "kind": "inclusion", "verdict": "unknown", "basis": "silent", "evidenceIds": [],
                           "assumptions": [], "reason": "摘要没有临床 T 分期", "missingFact": "临床 T 分期", "text": "cT1-cT2, N0, M0"},
                          {"criterionId": "criterion:4", "kind": "exclusion", "verdict": "not-satisfied", "basis": "stated", "evidenceIds": ["e:1.3"],
                           "assumptions": [], "reason": "辅助而非术前内分泌治疗", "text": "history of neoadjuvant hormonal therapy"},
                          {"criterionId": "criterion:5", "kind": "exclusion", "verdict": "satisfied", "basis": "stated", "evidenceIds": ["e:1.4"],
                           "assumptions": [], "reason": "用了抗雄药物", "text": "on antiandrogen"},
                          {"criterionId": "criterion:6", "kind": "inclusion", "verdict": "not-applicable", "basis": "silent", "evidenceIds": [],
                           "assumptions": [], "reason": "n/a", "text": "x"},
                      ],
                      "unresolvedFacts": ["临床 T 分期"]}],
            "counts": {"requested": 1, "complete": 1, "eligible": 0, "ineligible": 0, "uncertain": 1, "notAssessed": 0},
            "state": "complete", "openQuestions": [{"fact": "临床 T 分期", "pairs": 1, "trials": [trial_id]}]}


class FakePlatform:
    """Enough of the platform's routes for the conversation flow. Behaviour is scripted by constructor flags."""

    ARTIFACT = "/api/vcr/studies/study_1/matching/native/matchTask_1/reports/pm_result_1.json"

    def __init__(self, *, vcr=True, plugin_states=("effective",), session_429=0, run_polls=2, continuation_polls=0,
                 fail_run=False, freeze=False, transcript_has_report=True, report=None, expire_session_once=False,
                 broken_runtime_runs=0, reject_multiple_studies=False, delete_failures=0,
                 stop_failures=0, project_limit=20, cancel_run=False):
        self.vcr, self.plugin_states, self.session_429 = vcr, list(plugin_states), session_429
        self.run_polls, self.continuation_polls, self.fail_run, self.freeze = run_polls, continuation_polls, fail_run, freeze
        self.transcript_has_report, self.report = transcript_has_report, report or sample_report()
        self.expire_session_once = expire_session_once
        self.broken_runtime_runs = broken_runtime_runs   # first N main runs fail with runtime_session_error
        self.reject_multiple_studies = reject_multiple_studies
        self.delete_failures, self.stop_failures = delete_failures, stop_failures
        self.project_limit, self.cancel_run = project_limit, cancel_run
        self.runtime_stops = 0
        self.calls: list[tuple[str, str]] = []
        self.dispatches: dict[str, dict] = {}
        self.projects: list[dict] = []
        self.project_events: list[tuple[str, str]] = []
        self.runtimes: set[str] = set()
        self.studies: dict[str, set[str]] = {}
        self.model_denials: list[tuple[int, str]] = []
        self.project_count = 0
        self.logins = 0
        self.plugin_polls = 0
        self.list_polls = 0
        self.errors: list[str] = []
        self.finished = False
        self.max_active = 0
        self.sessions = 0

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def _ok(self, data, status=200):
        return httpx.Response(status, json={"data": data}, headers={"X-Open-Science-Request-Id": "req_test"})

    def _err(self, status, code, msg="x"):
        return httpx.Response(status, json={"error": msg, "code": code, "requestId": "req_test"})

    def handle(self, req: httpx.Request) -> httpx.Response:
        path, method = req.url.path, req.method
        self.calls.append((method, path))
        if path == "/api/auth/login":
            self.logins += 1
            body = json.loads(req.content)
            if not body.get("username") or not body.get("password"):
                return self._err(401, "invalid_credentials")
            return httpx.Response(200, json={"data": {"user": {"id": "u"}, "csrfToken": "csrf_test"}}, headers={"set-cookie": "os_session=abc; Path=/"})
        if self.expire_session_once and path == "/api/me":
            self.expire_session_once = False
            return self._err(401, "unauthorized")
        assert req.headers.get("cookie") == "os_session=abc"
        if method not in ("GET", "HEAD") and req.headers.get("x-open-science-csrf") != "csrf_test":
            self.errors.append(f"missing csrf on {method} {path}")
            return self._err(403, "csrf_required")
        if path == "/api/me":
            return self._ok({"user": {"id": "svc"}, "features": {"vcr": self.vcr}})
        if path == "/api/projects" and method == "GET":
            return self._ok(self.projects)
        if path == "/api/projects" and method == "POST":
            if len(self.projects) >= self.project_limit:
                self.project_events.append(("limit", ""))
                return self._err(409, "project_limit_exceeded")
            self.project_count += 1
            p = {"id": f"proj_{self.project_count}", "name": json.loads(req.content)["name"], "archivedAt": None}
            self.projects.append(p)
            self.project_events.append(("create", p["id"]))
            return self._ok(p, 201)
        project = req.headers.get("x-open-science-project")
        if path.startswith("/api/projects/") and method == "DELETE":
            assert path == f"/api/projects/{project}"
            self.project_events.append(("delete", project))
            assert project not in self.runtimes
            body = json.loads(req.content or b"{}")
            if not isinstance(body.get("confirm"), str):
                return self._err(400, "invalid_payload")
            if body["confirm"] != project:
                return self._err(400, "delete_confirmation_required")
            if self.delete_failures > 0:
                self.delete_failures -= 1
                return self._err(503, "unavailable")
            if not any(p["id"] == project for p in self.projects):
                return self._err(404, "project_not_found")
            self.projects = [p for p in self.projects if p["id"] != project]
            return httpx.Response(204)
        if path == "/api/runtime/sessions":
            assert any(p["id"] == project for p in self.projects)
            if self.session_429 > 0:
                self.session_429 -= 1
                return self._err(429, "runtime_limit_exceeded")
            self.sessions += 1
            self.runtimes.add(project)
            self.max_active = max(self.max_active, len(self.runtimes))
            return self._ok({"id": f"sess_{self.sessions}"}, 201)
        if path.startswith("/api/research-sessions/") and method == "PUT":
            assert json.loads(req.content) == {"mode": "open-domain"}
            return self._ok({"mode": "open-domain"})
        if path == "/api/patient-matching" and method == "GET":
            i = min(self.plugin_polls, len(self.plugin_states) - 1)
            self.plugin_polls += 1
            st = self.plugin_states[i]
            return self._ok({"state": st, "effective": {"version": "0.1.15"} if st == "effective" else None, "revision": 3,
                             "releases": [{"releaseId": "rel_1"}]})
        if path == "/api/patient-matching" and method == "POST":
            assert json.loads(req.content)["action"] == "install"
            return self._ok({}, 202)
        if path == "/api/agent-runs/dispatch":
            assert project in self.runtimes
            b = json.loads(req.content)
            assert b["line"] == "answer" and "automated" not in b
            if b["dispatchId"] in self.dispatches:
                return self._ok(self.dispatches[b["dispatchId"]]["run"], 202)
            run = {"id": f"run_{len(self.dispatches) + 1}", "sessionId": b["sessionId"], "dispatchId": b["dispatchId"], "status": "running"}
            main = not b["dispatchId"].endswith("-warm")
            trial = _re.search(r"试验：([^（]+)", b["text"]) if main else None
            if trial:
                self.studies.setdefault(project, set()).add(trial[1])
            broken = main and self.broken_runtime_runs > 0
            if broken:
                self.broken_runtime_runs -= 1
            if trial and self.reject_multiple_studies and len(self.studies[project]) > 1:
                denial = self._err(403, "vcr_cloud_processing_not_authorized")
                self.model_denials.append((denial.status_code, denial.json()["code"]))
                broken = True
            self.dispatches[b["dispatchId"]] = {"run": run, "text": b["text"], "polls": 0,
                                                  "project": project, "broken": broken}
            return self._ok(run, 202)
        if path == "/api/commands/stop_runtime":
            self.project_events.append(("stop", project))
            self.runtime_stops += 1
            assert project is not None
            if self.stop_failures > 0:
                self.stop_failures -= 1
                return self._err(503, "unavailable")
            self.runtimes.discard(project)
            return self._ok({"stopped": True})
        if path == "/api/agent-runs":
            self.list_polls += 1
            return self._ok(self._runs(project))
        if path == f"/api/runtime/sessions/sess_1/transcript" or (path.startswith("/api/runtime/sessions/") and path.endswith("/transcript")):
            if not self.transcript_has_report:
                return self._ok({"messages": [{"role": "assistant", "text": "done without report"}]})
            assert any(d["project"] == project and not d["broken"] and
                       d["run"]["sessionId"] == path.split("/")[4] for d in self.dispatches.values())
            return self._ok({"messages": [{"role": "tool", "name": "match_report", "output": {"ok": True, "data": {"artifact": self.ARTIFACT}}}]})
        if path == self.ARTIFACT:
            return httpx.Response(200, json=self.report)
        return self._err(404, "not_found", path)

    def _runs(self, project) -> list[dict]:
        runs = []
        dispatches = {k: d for k, d in self.dispatches.items() if d["project"] == project}
        main = [d for k, d in dispatches.items() if not k.startswith("pm_") and not k.endswith("-warm")]
        for key, d in dispatches.items():
            run = dict(d["run"])
            if d["broken"]:
                run["status"], run["errorCode"] = "failed", "runtime_session_error"
            elif d["polls"] >= (self.run_polls if not key.startswith("pm_") else self.continuation_polls) and not self.freeze:
                run["status"] = "completed"
                if not key.endswith("-warm"):
                    if self.cancel_run:
                        run["status"] = "cancelled"
                    elif self.fail_run:
                        run["status"] = "failed"
            else:
                d["polls"] += 1
            runs.append(run)
        # automatic continuation round: appears once the first main run has completed
        if self.continuation_polls and main and runs and not any(k.startswith("pm_") for k in dispatches):
            first = next(r for r in runs if r["id"] == main[0]["run"]["id"])
            if first["status"] == "completed":
                jid = main[0]["run"]["dispatchId"].split("-")[1]
                self.dispatches[f"pm_{jid}_2"] = {"run": {"id": "run_pm2", "sessionId": first["sessionId"], "dispatchId": f"pm_{jid}_2", "status": "running"}, "text": "", "polls": 0, "project": project, "broken": False}
                runs.append(dict(self.dispatches[f"pm_{jid}_2"]["run"]))
        return runs

    def finish(self):
        self.freeze = False

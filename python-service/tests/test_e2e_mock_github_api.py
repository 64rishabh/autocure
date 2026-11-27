"""
P6 (offline) E2E: preflight → healing run → PR creation against a MOCK GitHub
API reachable via GITHUB_API_URL. Push is stubbed (no network git); PR creation
hits a real local HTTP server. Asserts the PAT never leaks into results.json,
jobs.json, or the result dict.

Run from python-service/:  .venv/bin/pytest tests/test_e2e_mock_github_api.py -v
"""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.agents import orchestrator as orch
from src.agents import bug_hunter as bh
from src.agents.bug_hunter import BugHunterAgent
from src.agents.orchestrator import OrchestratorAgent
from src.agents.shared_state import FixRecord

PAT = "ghp_e2e_mock_token_11223344556677"

# ─────────────────────────── mock GitHub API ───────────────────────────

class MockGH(BaseHTTPRequestHandler):
    seen_auth = []

    def log_message(self, *a):  # silence
        pass

    def _json(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        auth = self.headers.get("Authorization", "")
        MockGH.seen_auth.append(auth)
        if self.path == "/user":
            if auth != f"Bearer {PAT}":
                return self._json(401, {"message": "Bad credentials"})
            return self._json(200, {"login": "mock-user"})
        if self.path.startswith("/repos/mock-user/mock-repo"):
            return self._json(200, {
                "default_branch": "trunk", "private": True,
                "permissions": {"push": True},
            })
        if self.path.startswith("/repos/local/fixture"):
            # fixture mode + mock API: validated with placeholder identity
            return self._json(200, {
                "default_branch": "trunk", "private": True,
                "permissions": {"push": True},
            })
        return self._json(404, {"message": "not found"})

    def do_POST(self):
        if self.path in ("/repos/mock-user/mock-repo/pulls", "/repos/local/fixture/pulls"):
            length = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(length) or b"{}")
            MockGH.last_pr = data
            return self._json(201, {
                "number": 42,
                "html_url": "https://github.com/mock-user/mock-repo/pull/42",
                "state": "open",
                "title": data.get("title"),
            })
        return self._json(404, {"message": "not found"})


@pytest.fixture(scope="module")
def gh_server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), MockGH)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield port
    srv.shutdown()


@pytest.fixture
def seeded_repo(tmp_path):
    """Git repo with buggy code exercising the REAL BugHunterAgent selection path."""
    src = tmp_path / "seed"
    src.mkdir()
    (src / "src").mkdir()
    (src / "src" / "app.py").write_text("def add(a, b):\n    return a - b  # wrong\n")
    os.system(f"cd '{src}' && git init -q && git add -A && git -c user.email=a@b -c user.name=A commit -qm init")
    return src


class AlwaysReadyFakeLLM:
    """Queued JSON responses per generate_json call (bug then fix)."""

    def __init__(self, responses):
        self.responses = list(responses)

    def is_ready(self):
        return True

    def generate_json(self, prompt, default_value=None):
        return self.responses.pop(0) if self.responses else default_value

    def generate_content(self, prompt):
        assert False, "should not be used"


def test_full_e2e_with_mock_api(monkeypatch, gh_server, seeded_repo, tmp_path):
    monkeypatch.setenv("GITHUB_API_URL", f"http://127.0.0.1:{gh_server}")

    # two batches → first: bug, second: no more bugs
    monkeypatch.setattr(bh.LLMClient, "is_ready", lambda self: True)
    monkeypatch.setattr(bh.LLMClient, "generate_json",
                        lambda self, prompt, default_value=None:
                        [{"file": "src/app.py", "bug_type": "LOGIC", "line": 2,
                          "description": "subtracting instead of adding", "raw_error": ""}
                         ] if "You are" in prompt or "code review" in prompt.lower() else [])

    # fixer stub applies a fix file edit
    class FakeFixer:
        def run(self, state):
            pth = os.path.join(state.repo_path, "src", "app.py")
            with open(pth) as f:
                content = f.read().replace("return a - b", "return a + b")
            with open(pth, "w") as f:
                f.write(content)
            rec = FixRecord(file="src/app.py", bug_type="LOGIC", line=2,
                            commit_message="fix add", explanation="wrong operator",
                            status="applied", iteration=1)
            state.fixes_applied.append(rec)
            state.all_fixes_applied.append(rec)
            state.cumulative_fixes = len(state.all_fixes_applied)
            state.classified_failures = []
            state.total_failures = 0
            state.record_iteration()
            return state

    monkeypatch.setattr(orch, "FixGeneratorAgent", lambda: FakeFixer())
    monkeypatch.setattr(OrchestratorAgent, "_git_push",
                        lambda self, st: setattr(st, "git_push_status", "Success (Squashed & Pushed)"))

    agent = OrchestratorAgent()
    result = agent.run(str(seeded_repo), "E2E Team", "Mock Leader", pat_token=PAT)

    # ── assertions: metadata came from the MOCK api (default_branch = trunk) ──
    assert result["repo_owner"] == "local"      # fixture identity
    assert result["repo_name"] == "fixture"
    assert result["default_branch"] == "trunk"
    assert result["repo_private"] is True
    assert result["pr_status"] == "created"
    assert result["pr_url"] == "https://github.com/mock-user/mock-repo/pull/42"
    assert result["pr_number"] == 42
    assert result["status"] == "PARTIAL"

    # branch name preview format
    assert "_AI_Fix_" in result["branch"]

    # ── redaction sweep (P6) ──
    for path in ("results.json", "jobs.json"):
        if os.path.exists(path):
            assert PAT not in open(path).read(), f"token leaked in {path}"
    assert PAT not in json.dumps(result)

    # the bearer token WAS used against the mock API
    assert f"Bearer {PAT}" in MockGH.seen_auth


def test_pat_rejected_by_mock_api(monkeypatch, gh_server, seeded_repo):
    monkeypatch.setenv("GITHUB_API_URL", f"http://127.0.0.1:{gh_server}")
    agent = OrchestratorAgent()
    result = agent.run(str(seeded_repo), "E2E Team", "Mock Leader", pat_token="ghp_wrong_token")
    assert result["status"] == "FAILED"
    assert "clone" not in (result.get("error") or "")  # fail-fast preflight, not clone error
    assert "ghp_wrong_token" not in json.dumps(result)

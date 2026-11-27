"""
P4 verification: _finalize push+PR contract, unique branch suffix (D5),
AUTO_DEPLOY gate (D7), result contract (D9). No network / no real git push —
GitHubClient and _git_push are stubbed.
Run from python-service/:  .venv/bin/pytest tests/test_orchestrator_finalize.py -v
"""
import re

import pytest

from src.agents import orchestrator as orch
from src.agents.orchestrator import OrchestratorAgent
from src.agents.shared_state import SharedState, FixRecord
from src.github_client import GitHubAuthError

TOKEN = "ghp_supersecrettoken1234567890"


def make_state(repo_url="https://github.com/acme/widgets"):
    st = SharedState(
        team_name="ACME Team",
        leader_name="Rishabh",
        repo_url=repo_url,
        repo_path="/tmp/fake-repo",
        language="python",
        test_framework="pytest",
        module_system="",
        retry_limit=2,
        start_time=1.0,
        end_time=11.0,
        pat_token=TOKEN,
        repo_owner="acme",
        repo_name="widgets",
        repo_private=False,
        default_branch="main",
        pat_validated=True,
    )
    st.branch_name = "ACME_TEAM_RISHABH_AI_FIX_TEST"
    return st


def add_fix(st, i=1):
    rec = FixRecord(
        file="src/calc.py", bug_type="LOGIC", line=2,
        commit_message="fix", explanation="added missing return",
        status="applied", iteration=i,
    )
    st.fixes_applied.append(rec)
    st.all_fixes_applied.append(rec)
    st.cumulative_fixes = len(st.all_fixes_applied)


class FakeGH:
    created = []

    def __init__(self, pr=None, exc=None):
        self._pr = pr or {"number": 7, "url": "https://github.com/acme/widgets/pull/7",
                          "state": "open", "title": "PR", "existing": False}
        self._exc = exc

    def create_pr(self, owner, repo, head, base, title, body):
        if self._exc:
            raise self._exc
        FakeGH.created.append({"head": head, "base": base, "title": title, "body": body})
        return dict(self._pr)

    def close(self):
        pass


def patch_gh(monkeypatch, fake):
    monkeypatch.setattr(orch, "GitHubClient", lambda token: fake)
    # make _git_push a no-op success
    monkeypatch.setattr(OrchestratorAgent, "_git_push", lambda self, st: setattr(st, "git_push_status", "Success (Squashed & Pushed)"))


# ─────────────────── pr_status decision table ───────────────────

def test_no_fixes_skips_pr():
    agent = OrchestratorAgent()
    st = make_state()
    agent._finalize(st)
    assert st.pr_status == "not_attempted: no fixes applied"
    assert getattr(st, "git_push_status", None) is None


def test_no_pat_stays_local():
    agent = OrchestratorAgent()
    st = make_state()
    st.pat_token = None
    add_fix(st)
    agent._finalize(st)
    assert st.pr_status == "not_attempted: no PAT provided"
    assert st.pr_url is None


def test_created_pr_fields(monkeypatch):
    patch_gh(monkeypatch, FakeGH())
    agent = OrchestratorAgent()
    st = make_state()
    add_fix(st)
    agent._finalize(st)
    assert st.pr_status == "created"
    assert st.pr_number == 7
    assert st.pr_state == "open"
    assert FakeGH.created[0]["base"] == "main"
    assert "ACME Team" in FakeGH.created[0]["title"]
    # PR body contains key sections and no token
    body = FakeGH.created[0]["body"]
    assert "## 🤖 [AI-AGENT]" in body
    assert "Fixes applied" in body
    assert "src/calc.py" in body
    assert TOKEN not in body


def test_existing_pr_flagged(monkeypatch):
    fake = FakeGH(pr={"number": 3, "url": "u", "state": "open", "title": "old", "existing": True})
    patch_gh(monkeypatch, fake)
    st = make_state()
    add_fix(st)
    OrchestratorAgent()._finalize(st)
    assert st.pr_status == "existing"
    assert st.pr_number == 3


def test_push_failure_blocks_pr(monkeypatch):
    monkeypatch.setattr(orch, "GitHubClient", lambda token: FakeGH())
    monkeypatch.setattr(OrchestratorAgent, "_git_push", lambda self, st: setattr(st, "git_push_status", "Failed (PAT Push): something"))
    st = make_state()
    add_fix(st)
    OrchestratorAgent()._finalize(st)
    assert st.pr_status.startswith("failed: push did not succeed")
    assert st.pr_url is None


def test_pr_api_error_redacted(monkeypatch):
    patch_gh(monkeypatch, FakeGH(exc=GitHubAuthError("Bad credentials for https://ghp_supersecrettoken1234567890@github.com")))
    st = make_state()
    add_fix(st)
    OrchestratorAgent()._finalize(st)
    assert st.pr_status.startswith("failed:")
    assert TOKEN not in st.pr_status
    assert TOKEN not in json_dumps_safe(st)


def json_dumps_safe(st):
    import json
    blob = json.dumps({k: getattr(st, k) for k in [
        "pr_status", "pr_url", "pr_title", "pr_state", "git_push_status", "error_message"] if getattr(st, k, None)})
    return blob


def test_default_branch_fallback(monkeypatch):
    patch_gh(monkeypatch, FakeGH())
    st = make_state()
    st.default_branch = None
    add_fix(st)
    OrchestratorAgent()._finalize(st)
    assert FakeGH.created[0]["base"] == "main"


# ─────────────────── branch suffix (D5) ───────────────────

def test_branch_name_has_suffix():
    agent = OrchestratorAgent()
    b1 = agent._make_branch_name("ACME Team", "Rishabh")
    b2 = agent._make_branch_name("ACME Team", "Rishabh")
    # format: <TEAM>_<LEADER>_AI_Fix_<7-char base36 suffix> (lowercase allowed)
    assert re.fullmatch(r"ACME_TEAM_RISHABH_AI_Fix_[0-9a-z0-9]{7}", b1), b1
    assert b1.split("_AI_Fix_")[1] != b2.split("_AI_Fix_")[1]


# ─────────────────── AUTO_DEPLOY gate (D7) ───────────────────

def test_deploy_disabled_by_default(monkeypatch):
    monkeypatch.delenv("AUTO_DEPLOY", raising=False)
    patch_gh(monkeypatch, FakeGH())
    called = []
    monkeypatch.setattr(OrchestratorAgent, "_deploy_container", lambda self, st: called.append(1))
    st = make_state()
    add_fix(st)
    st.final_status = "PASSED"
    OrchestratorAgent()._finalize(st)
    assert not called


def test_deploy_when_enabled_and_passed(monkeypatch):
    monkeypatch.setenv("AUTO_DEPLOY", "true")
    patch_gh(monkeypatch, FakeGH())
    called = []
    monkeypatch.setattr(OrchestratorAgent, "_deploy_container", lambda self, st: called.append(1))
    st = make_state()
    add_fix(st)
    st.final_status = "PASSED"
    OrchestratorAgent()._finalize(st)
    assert called


def test_deploy_not_called_when_partial(monkeypatch):
    monkeypatch.setenv("AUTO_DEPLOY", "true")
    patch_gh(monkeypatch, FakeGH())
    called = []
    monkeypatch.setattr(OrchestratorAgent, "_deploy_container", lambda self, st: called.append(1))
    st = make_state()
    add_fix(st)
    st.final_status = "PARTIAL"
    OrchestratorAgent()._finalize(st)
    assert not called


# ─────────────────── result contract ───────────────────

def test_pat_push_builds_url_from_owner_repo(monkeypatch):
    """Regression: _git_push crashed with auth_github_com_url() missing 'token'."""
    import subprocess
    from src.agents.orchestrator import auth_github_com_url

    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        class R:
            returncode = 0
            stderr = ""
            stdout = ""
        return R()

    monkeypatch.setattr(subprocess, "run", fake_run)
    st = make_state()
    st.pat_token = TOKEN
    st.base_commit = "abc123"
    OrchestratorAgent()._git_push(st)
    push_cmd = [c for c in calls if c[0] == "git" and "push" in c][0]
    assert push_cmd[2] == "-f"
    assert push_cmd[3] == f"https://x-access-token:{TOKEN}@github.com/acme/widgets.git"
    assert push_cmd[4] == st.branch_name
    assert st.git_push_status == "Success (Squashed & Pushed)"


def test_build_result_contract():
    agent = OrchestratorAgent()
    st = make_state()
    add_fix(st)
    st.pr_url = "https://github.com/acme/widgets/pull/7"
    st.pr_status = "created"
    st.final_status = "PASSED"
    st.current_iteration = 1
    res = agent._build_result(st)
    for k in ("repo_owner", "repo_name", "repo_private", "default_branch",
              "pr_url", "pr_number", "pr_state", "pr_title", "pr_status",
              "branch", "status", "git_push_status", "deployment_url"):
        assert k in res, k
    assert res["repo_owner"] == "acme"
    assert res["pr_status"] == "created"
    assert res["git_push_status"] not in (None, "") or res["git_push_status"] is None
    if res["git_push_status"]:
        assert TOKEN not in res["git_push_status"]

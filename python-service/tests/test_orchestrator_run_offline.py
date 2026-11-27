"""
P3+P4 integration: full run() offline on a local fixture repo (review-driven,
no tests). LLM/hunter/fixer/GitHubClient are all stubbed — no network.
Run from python-service/:  .venv/bin/pytest tests/test_orchestrator_run_offline.py -v
"""
import json
import os

import pytest

from src.agents import orchestrator as orch
from src.agents.orchestrator import OrchestratorAgent
from src.agents.shared_state import SharedState, FixRecord

TOKEN = "ghp_localrun_secret_0987654321"


@pytest.fixture
def fixture_repo(tmp_path):
    """Python repo, no tests → review-driven path (D1/D3)."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "app.py").write_text(
        "def greet(name):\n"
        "    empty = list()        # REVIEW bug: shadowing misuse placeholder\n"
        "    return 'hello ' + name\n"
    )
    (tmp_path / ".gitignore").write_text("")
    return tmp_path


class FakeHunter:
    """Stands in for BugHunterAgent — reports one review bug."""

    def run(self, state):
        state.review_complete = True
        state.review_bugs = [{
            "file": "src/app.py", "bug_type": "LOGIC", "line": 2,
            "description": "placeholder review bug", "raw_error": "",
        }]
        return state


class FakeFixer:
    """Stands in for FixGeneratorAgent — applies one fix to the fixture file."""

    def __init__(self, fail=False):
        self.fail = fail

    def run(self, state):
        if self.fail:
            return state
        target = os.path.join(state.repo_path, "src", "app.py")
        with open(target, "a") as f:
            f.write("\n# fixed by agent\n")
        rec = FixRecord(
            file="src/app.py", bug_type="LOGIC", line=2,
            commit_message="[AI] fix", explanation="mitigated",
            status="applied", iteration=1,
        )
        state.fixes_applied.append(rec)
        state.all_fixes_applied.append(rec)
        state.cumulative_fixes = len(state.all_fixes_applied)
        state.classified_failures = []
        state.total_failures = 0
        state.record_iteration()
        return state


class FakeRunner:
    def run(self, state):
        state.test_exit_code = 1
        return state


class FakeGH:
    def __init__(self):
        self.last = None

    def create_pr(self, owner, repo, head, base, title, body):
        self.last = {"owner": owner, "repo": repo, "head": head, "base": base,
                     "title": title, "body": body}
        return {"number": 1, "url": "https://github.com/o/r/pull/1", "state": "open",
                "title": title, "existing": False}

    def close(self):
        pass


def bootstrap(monkeypatch, fixture_repo, gh=None):
    """Patch module-level seams for an offline run."""
    from src.agents import bug_hunter as bh
    monkeypatch.setattr(bh, "BugHunterAgent", lambda: FakeHunter())
    monkeypatch.setattr(orch, "FixGeneratorAgent", lambda: FakeFixer())
    if gh is not None:
        monkeypatch.setattr(orch, "GitHubClient", lambda token: gh)
    # never attempt a real network push
    monkeypatch.setattr(OrchestratorAgent, "_git_push",
                        lambda self, st: setattr(st, "git_push_status", "Success (Squashed & Pushed)"))


def test_run_review_path_local_no_pat(monkeypatch, fixture_repo):
    bootstrap(monkeypatch, fixture_repo)
    agent = OrchestratorAgent()
    result = agent.run(str(fixture_repo), "ACME Team", "Rishabh")
    assert result["status"] == "PARTIAL"
    assert result["total_fixes"] == 1
    assert result["pr_status"] == "not_attempted: no PAT provided"
    assert result["language"] == "python"
    assert result["fixes"][0]["file"] == "src/app.py"


def test_run_review_path_pr_created(monkeypatch, fixture_repo):
    gh = FakeGH()
    bootstrap(monkeypatch, fixture_repo, gh=gh)
    agent = OrchestratorAgent()
    result = agent.run(str(fixture_repo), "ACME Team", "Rishabh", pat_token=TOKEN)
    assert result["pr_status"] == "created"
    assert result["pr_url"] == "https://github.com/o/r/pull/1"
    # branch from local repo has no owner/repo metadata → fallback owner/repo values
    assert gh.last["head"].endswith("_AI_Fix_") is False
    assert "_AI_Fix" in gh.last["head"]
    assert gh.last["base"] in ("main", "master")
    assert TOKEN not in gh.last["body"]
    assert "src/app.py" in gh.last["body"]


def test_run_no_bugs_clean(monkeypatch, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "clean.py").write_text("x = 1\n")

    class Empty:
        def run(self, state):
            state.review_complete = True
            state.review_bugs = []
            return state

    bootstrap(monkeypatch, tmp_path)
    from src.agents import bug_hunter as bh
    monkeypatch.setattr(bh, "BugHunterAgent", lambda: Empty())
    agent = OrchestratorAgent()
    result = agent.run(str(tmp_path), "ACME Team", "Rishabh")
    assert result["status"] == "PASSED"
    assert result["total_fixes"] == 0
    assert result["pr_status"] == "not_attempted: no fixes applied"


def test_jobs_and_results_have_no_token(monkeypatch, fixture_repo):
    bootstrap(monkeypatch, fixture_repo)
    agent = OrchestratorAgent()
    result = agent.run(str(fixture_repo), "ACME Team", "Rishabh", pat_token=TOKEN)
    for path in ("jobs.json", "results.json"):
        if os.path.exists(path):
            with open(path) as f:
                content = f.read()
            assert TOKEN not in content, f"token leaked in {path}"
    blob = json.dumps(result)
    assert TOKEN not in blob

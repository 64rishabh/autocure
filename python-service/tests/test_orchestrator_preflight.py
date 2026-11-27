"""
P2 verification: orchestrator GitHub pre-flight + authenticated clone + redaction.
Run from python-service/:  .venv/bin/pytest tests/test_orchestrator_preflight.py -v
No real network/GitHub usage — GitHubClient is stubbed.
"""
import os
import subprocess
import tempfile

import pytest

from src.agents import orchestrator as orch
from src.agents.orchestrator import OrchestratorAgent
from src.github_client import GitHubAuthError


class FakeGitHub:
    """Stand-in for GitHubClient with always-valid token."""

    def __init__(self, token, client=None):
        self.token = token

    def validate(self):
        return {"login": "octouser"}

    def get_repo(self, owner, repo):
        return {
            "full_name": f"{owner}/{repo}",
            "default_branch": "develop",
            "private": True,
            "html_url": f"https://github.com/{owner}/{repo}",
            "permissions": {"push": True},
        }

    def close(self):
        pass


class BadTokenGitHub(FakeGitHub):
    def validate(self):
        raise GitHubAuthError("GitHub token is invalid or expired (401).")


def fresh_agent(logs):
    agent = OrchestratorAgent(retry_limit=1)
    agent._log = lambda msg, level="info": logs.append((level, msg))
    return agent


def test_preflight_parse_error_fails_fast(caplog):
    logs = []
    agent = fresh_agent(logs)
    rc = agent.run("https://gitlab.com/nope/nope", "T", "L")
    assert rc["status"] == "FAILED"
    assert "Could not parse" in (rc["error"] or "")


def test_preflight_bad_token_fails_fast(monkeypatch):
    monkeypatch.setattr(orch, "GitHubClient", BadTokenGitHub)
    logs = []
    agent = fresh_agent(logs)
    rc = agent.run("https://github.com/owner/repo", "T", "L", pat_token="ghp_bad_token")
    assert rc["status"] == "FAILED"
    assert "invalid or expired" in (rc["error"] or "")
    # and failure happened fast — no clones attempted: log should not contain clone msg
    assert not any("Cloning" in msg for _, msg in logs)


def test_preflight_bad_token_never_leaks(monkeypatch, caplog):
    monkeypatch.setattr(orch, "GitHubClient", BadTokenGitHub)
    logs = []
    agent = fresh_agent(logs)
    rc = agent.run("https://github.com/owner/repo", "T", "L", pat_token="ghp_SUPERSECRET")
    assert "ghp_SUPERSECRET" not in (rc["error"] or "")
    for record in caplog.records:
        assert "ghp_SUPERSECRET" not in record.getMessage()


def test_preflight_success_sets_metadata(monkeypatch):
    monkeypatch.setattr(orch, "GitHubClient", FakeGitHub)
    monkeypatch.setattr(
        OrchestratorAgent, "_clone_repo", lambda self, url, dest, pat_token=None: False
    )
    logs = []
    agent = fresh_agent(logs)
    rc = agent.run("https://github.com/owner/repo", "Cosmo", "Leader", pat_token="ghp_ok")
    # preflight enriched state before (stubbed) clone failure:
    assert rc["status"] == "FAILED"
    assert any("default branch: develop" in msg for _, msg in logs)
    assert any("private" in msg for _, msg in logs)


def test_preflight_without_pat_notes_limitation(monkeypatch):
    monkeypatch.setattr(
        OrchestratorAgent, "_clone_repo", lambda self, url, dest, pat_token=None: False
    )
    logs = []
    agent = fresh_agent(logs)
    agent.run("https://github.com/o/r", "T", "L", pat_token=None)
    assert any("no pat supplied" in msg.lower() for _, msg in logs)


def test_make_branch_name_format():
    name = OrchestratorAgent(retry_limit=1)._make_branch_name("CosmoNibblers", "Saiyam Kumar")
    assert name.startswith("COSMONIBBLERS_SAIYAM_KUMAR_AI_Fix")


def test_local_fixture_mode_detected(tmp_path):
    assert OrchestratorAgent._is_local_repo_path(str(tmp_path)) is True
    assert OrchestratorAgent._is_local_repo_path("https://github.com/o/r") is False


def test_clone_local_fixture_works():
    src = tempfile.mkdtemp(prefix="fixture_src_")
    subprocess.run(["git", "init", "-q", src], check=True)
    with open(os.path.join(src, "README.md"), "w") as f:
        f.write("# fixture\n")
    subprocess.run(["git", "-C", src, "add", "."], check=True)
    subprocess.run(
        ["git", "-C", src, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
        check=True,
    )

    dest = os.path.join(tempfile.mkdtemp(prefix="fixture_dst_"), "repo")
    ok = OrchestratorAgent()._clone_repo(src, dest)
    assert ok is True
    assert os.path.exists(os.path.join(dest, "README.md"))


def test_clone_unreachable_never_leaks_token(caplog):
    agent = OrchestratorAgent(retry_limit=1)
    ok = agent._clone_repo(
        "https://invalid.invalid/owner/repo", "/tmp/never_EXISTS_DIR_x", pat_token="ghp_SUPERSECRET"
    )
    assert ok is False
    for record in caplog.records:
        assert "ghp_SUPERSECRET" not in record.getMessage()

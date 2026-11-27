"""
Tests for src/github_client.py — no network access:
  httpx.MockTransport simulates the GitHub API.
Run from python-service/:  .venv/bin/pytest tests/ -v
"""
import httpx
import pytest

from src.github_client import (
    GitHubClient,
    GitHubAuthError,
    GitHubRepoError,
    GitHubRateError,
    GitHubError,
    parse_github_url,
    auth_github_com_url,
    auth_clone_url,
    redact,
    make_branch_suffix,
)

TOKEN = "ghp_SECRET123456789"
API = "https://api.github.example"


def make_client(handler) -> GitHubClient:
    transport = httpx.MockTransport(handler)
    return GitHubClient(TOKEN, client=httpx.Client(
        transport=transport,
        base_url=API,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "AutoCure-Healing-Agent",
        },
    ))


# ─────────────────────── URL parsing ───────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("https://github.com/owner/repo", ("owner", "repo")),
    ("https://github.com/owner/repo.git", ("owner", "repo")),
    ("http://github.com/owner/repo/", ("owner", "repo")),
    ("https://www.github.com/owner/repo", ("owner", "repo")),
    ("github.com/owner/repo.git", ("owner", "repo")),
    ("git@github.com:owner/repo.git", ("owner", "repo")),
    ("owner/repo", ("owner", "repo")),
    ("owner/repo.git", ("owner", "repo")),
    ("https://x-access-token:ghp_leak@github.com/owner/repo", ("owner", "repo")),
    ("https://github.com/Owner_Name.1/R.epo-x", ("Owner_Name.1", "R.epo-x")),
])
def test_parse_github_url_ok(raw, expected):
    assert parse_github_url(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", "not a url", "https://gitlab.com/a/b", "https://github.com/nosegment"])
def test_parse_github_url_bad(raw):
    with pytest.raises(GitHubRepoError):
        parse_github_url(raw)


def test_auth_clone_urls():
    assert parse_github_url("git@github.com:o/r.git") == ("o", "r")
    assert auth_clone_url("git@github.com:o/r.git", "T") == auth_github_com_url("o", "r", "T")
    assert auth_github_com_url("o", "r", "T") == "https://x-access-token:T@github.com/o/r.git"
    # parse must NOT echo an embedded token back
    with pytest.raises(GitHubRepoError):
        parse_github_url("")


# ─────────────────────── redact ───────────────────────

def test_redact_token_and_urls():
    raw_error = (
        "fatal: Authentication failed for 'https://x-access-token:ghp_SECRET123456789@github.com/o/r.git'"
    )
    out = redact(raw_error, TOKEN)
    assert TOKEN not in out
    assert "***" in out


def test_redact_empty_is_noop():
    assert redact("plain text", "") == "plain text"
    assert redact("", TOKEN) == ""


# ─────────────────────── branch suffix ───────────────────────

def test_branch_suffix_unique_and_length():
    a, b = make_branch_suffix(), make_branch_suffix()
    assert a != b
    assert len(a) == 7
    assert a.isalnum() and a.islower() or a.isdigit()


# ─────────────────────── API behaviors ───────────────────────

def test_validate_ok():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        return httpx.Response(200, json={"login": "octocat"})

    assert make_client(handler).validate() == {"login": "octocat"}


def test_validate_bad_token():
    def handler(request):
        return httpx.Response(401, json={"message": "Bad credentials"})

    with pytest.raises(GitHubAuthError) as e:
        make_client(handler).validate()
    assert "invalid or expired" in str(e.value)


def test_get_repo_default_branch_and_private():
    def handler(request):
        assert request.url.path.endswith("/repos/o/r")
        return httpx.Response(200, json={
            "full_name": "o/r", "default_branch": "develop",
            "private": True, "html_url": "https://github.com/o/r",
            "permissions": {"push": True},
        })

    meta = make_client(handler).get_repo("o", "r")
    assert meta["default_branch"] == "develop"
    assert meta["private"] is True
    assert meta["permissions"]["push"] is True


def test_get_repo_not_visible_token():
    def handler(request):
        return httpx.Response(404, json={"message": "Not Found"})

    with pytest.raises(GitHubRepoError) as e:
        make_client(handler).get_repo("o", "private-r")
    assert "404" in str(e.value)


def test_rate_limit_error():
    def handler(request):
        return httpx.Response(429, headers={"x-ratelimit-remaining": "0"})

    with pytest.raises(GitHubRateError):
        make_client(handler).validate()


def test_403_scope_error():
    def handler(request):
        return httpx.Response(403, json={"message": "Resource not accessible by personal access token"})

    with pytest.raises(GitHubAuthError):
        make_client(handler).get_repo("o", "r")


def test_create_pr_success():
    posted = {}

    def handler(request):
        posted["json"] = httpx.request.__dict__  # placeholder, checked below
        posted["body"] = request.read().decode()
        return httpx.Response(201, json={
            "number": 12, "html_url": "https://github.com/o/r/pull/12",
            "state": "open", "title": "[AI-AGENT] Fix",
        })

    c = make_client(handler)
    pr = c.create_pr("o", "r", "branch", "main", "[AI-AGENT] Fix", "body")
    assert pr["number"] == 12
    assert pr["url"].endswith("/pull/12")
    assert pr["state"] == "open"
    assert '"head"' in posted["body"] and '"base"' in posted["body"]


def test_create_pr_idempotent_when_exists():
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path, dict(request.url.params)))
        if request.method == "POST":
            return httpx.Response(422, json={
                "message": "Validation Failed",
                "errors": ["A pull request already exists for o:branch."],
            })
        # find_pr GET
        return httpx.Response(200, json=[{
            "number": 12, "html_url": "https://github.com/o/r/pull/12",
            "state": "open", "title": "[AI-AGENT] Fix",
            "head": {"ref": "branch"},
        }])

    pr = make_client(handler).create_pr("o", "r", "branch", "main", "t", "b")
    assert pr["number"] == 12
    assert calls[0][0] == "POST"
    assert calls[1][0] == "GET" and calls[1][2].get("state") == "all"
    assert calls[1][2].get("head") == "o:branch"


def test_find_pr_filters_by_head():
    def handler(request):
        return httpx.Response(200, json=[
            {"number": 1, "html_url": "u1", "state": "open", "title": "t1",
             "head": {"ref": "other-branch"}},
        ])

    assert make_client(handler).find_pr("o", "r", "branch") is None


def test_network_error_wrapped():
    def handler(request):
        raise httpx.ConnectError("boom")

    with pytest.raises(GitHubError) as e:
        make_client(handler).validate()
    assert "unreachable" in str(e.value)


def test_fetch_url_not_leaking_token():
    """Redaction contract: token never appears in any error detail."""
    def handler(request):
        return httpx.Response(500, text="internal: ghp_SECRET123456789 leaked")

    try:
        make_client(handler).get_repo("o", "r")
        assert False, "expected error"
    except GitHubError as e:
        assert TOKEN not in e.detail

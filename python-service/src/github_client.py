"""
github_client.py
────────────────
Thin GitHub REST v3 wrapper used by the healing pipeline to:

  - validate a user-supplied Personal Access Token (PAT) before cloning (fail fast)
  - read repo metadata (default_branch, private flag)
  - create / find Pull Requests idempotently

Uses httpx (already a dependency — no new requirements). All token-bearing text
that could reach logs or the result payload MUST go through `redact()`.

Key design points for tests:
  - `GitHubClient` accepts an optional pre-built httpx client or transport so
    tests can mock the GitHub API without network access.
  - `GITHUB_API_URL` env var defaults to https://api.github.com (tests point at
    an in-process fake).
"""
import os
import re
import secrets
import logging
from string import ascii_lowercase, digits

import httpx

logger = logging.getLogger(__name__)

DEFAULT_API_URL = os.getenv("GITHUB_API_URL", "https://api.github.com")


class GitHubError(Exception):
    """Base GitHub API error with a human-readable `detail`."""

    def __init__(self, detail: str):
        self.detail = detail
        super().__init__(detail)


class GitHubAuthError(GitHubError):
    """Token invalid, expired, or lacks required scope."""


class GitHubRepoError(GitHubError):
    """Token cannot see the repo (404) or URL malformed."""


class GitHubRateError(GitHubError):
    """Rate limited by GitHub."""


# ─────────────────────────── URL / helpers ───────────────────────────

_GIT_HTTPS_RE = re.compile(
    r"(?:https?://)?(?:www\.)?github\.com[/:]([A-Za-z0-9_.\-]+)/([A-Za-z0-9_.\-]+?)(?:\.git)?/?$"
)
_GIT_SSH_RE = re.compile(r"git@github\.com:([A-Za-z0-9_.\-]+)/([A-Za-z0-9_.\-]+?)(?:\.git)?$")
_GIT_SHORT_RE = re.compile(r"^([A-Za-z0-9_.\-]+)/([A-Za-z0-9_.\-]+?)(?:\.git)?$")

_SCOPE_HINT = (
    "Provide a PAT with access to this repo: "
    "classic token → 'repo' scope; fine-grained token → "
    "Contents: Read & write + Pull requests: Read & write."
)


def parse_github_url(url: str):
    """Extract (owner, repo) from the many ways users paste a GitHub URL.

    Accepts:
      https://github.com/owner/repo(.git)(/…)
      git@github.com:owner/repo(.git)
      github.com/owner/repo(.git)
      owner/repo(.git)

    Raises GitHubRepoError for garbage input so the orchestrator can fail fast.
    """
    if not url or not isinstance(url, str):
        raise GitHubRepoError("Repository URL is missing.")

    cleaned = url.strip()

    # Drop any embedded credentials (https://token@github.com/...)
    if "@" in cleaned and "://" in cleaned:
        cleaned = re.sub(r"(https?://)[^/@]+@", r"\1", cleaned)

    # Remove protocol for uniform matching
    cleaned = re.sub(r"^https?://", "", cleaned)

    for pattern in (_GIT_HTTPS_RE, _GIT_SSH_RE, _GIT_SHORT_RE):
        m = pattern.search(cleaned)
        if m:
            owner, repo = m.group(1), m.group(2)
            # Strip accidental subtree paths or artifacts from URL paste
            if owner.lower() == "github.com":
                continue
            return owner, repo

    raise GitHubRepoError(
        f"Could not parse GitHub repository URL: '{cleaned}' — "
        "expected e.g. https://github.com/owner/repo"
    )


def auth_github_com_url(repo_owner: str, repo_name: str, token: str) -> str:
    """Build an authenticated HTTPS clone/push URL (git and GitHub API accept this form)."""
    return f"https://x-access-token:{token}@github.com/{repo_owner}/{repo_name}.git"


def auth_clone_url(repo_url: str, token: str) -> str:
    """Same as auth_github_com_url but from a user-supplied URL (normalizes ssh/https forms)."""
    owner, repo = parse_github_url(repo_url)
    return auth_github_com_url(owner, repo, token)


def redact(text: str, token: str) -> str:
    """Replace the PAT (anywhere, including URLs) with '***'."""
    if not token or not text:
        return text
    return text.replace(token, "***")


def make_branch_suffix(length: int = 7) -> str:
    """Short random base36-ish suffix for unique-per-run branch names."""
    alphabet = ascii_lowercase + digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


# ─────────────────────────── API client ───────────────────────────

class GitHubClient:
    """Small sync GitHub REST client. Raises typed GitHub*/ errors with redacted details."""

    def __init__(self, token: str, client: httpx.Client | None = None):
        self.token = (token or "").strip()
        # read at construction (not import) so GITHUB_API_URL can be set
        # dynamically, e.g. by tests pointing at a local mock API server
        self.api_url = os.getenv("GITHUB_API_URL", DEFAULT_API_URL).rstrip("/")
        self._external_client = client
        self._client: httpx.Client | None = client

    def _http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(
                timeout=30.0,
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                    "User-Agent": "AutoCure-Healing-Agent",
                },
            )
        return self._client

    def close(self):
        if self._client is not None and self._external_client is None:
            self._client.close()
            self._client = None

    # ── low-level request ──

    def _request(self, method: str, path: str, json_body: dict | None = None,
                 allow_status: tuple = ()) -> httpx.Response:
        try:
            resp = self._http().request(method, f"{self.api_url}{path}", json=json_body)
        except httpx.RequestError as e:  # network / DNS / timeout
            raise GitHubError(f"GitHub API unreachable: {redact(str(e), self.token)}") from e

        if resp.status_code in allow_status:
            return resp

        if resp.status_code == 401:
            raise GitHubAuthError(
                "GitHub token is invalid or expired (401). Check the PAT and try again."
            )
        if resp.status_code == 404:
            raise GitHubRepoError(
                f"GitHub resource not found (404): {path.split('?')[0]}. "
                f"Either the repo URL is wrong or {_SCOPE_HINT}"
            )
        if resp.status_code in (403, 429):
            remaining = resp.headers.get("x-ratelimit-remaining", "")
            reset = resp.headers.get("x-ratelimit-reset", "")
            if resp.status_code == 429 or remaining == "0":
                raise GitHubRateError(
                    "GitHub API rate limit reached."
                    + (f" Resets at epoch {reset}." if reset else "")
                    + " Try again shortly or use a token without low limits."
                )
            raise GitHubAuthError(
                f"GitHub rejected the request (403). The token likely lacks required scope. {_SCOPE_HINT}"
            )
        if resp.status_code >= 400:
            body = resp.text[:200]
            raise GitHubError(f"GitHub API error {resp.status_code}: {redact(body, self.token)}")
        return resp

    # ── high-level operations ──

    def validate(self) -> dict:
        """GET /user — proves the token works. Returns {login}. Raises GitHubAuthError."""
        resp = self._request("GET", "/user")
        data = resp.json()
        return {"login": data.get("login", "")}

    def get_repo(self, owner: str, repo: str) -> dict:
        """GET /repos/{owner}/{repo} — needed for default_branch + private flag."""
        resp = self._request("GET", f"/repos/{owner}/{repo}")
        data = resp.json()
        return {
            "full_name": data.get("full_name"),
            "default_branch": data.get("default_branch") or "main",
            "private": bool(data.get("private")),
            "html_url": data.get("html_url"),
            "permissions": data.get("permissions") or {},
        }

    def find_pr(self, owner: str, repo: str, head_branch: str) -> dict | None:
        """Return the open PR whose head branch matches, else None."""
        resp = self._request(
            "GET", f"/repos/{owner}/{repo}/pulls?head={owner}:{head_branch}&state=all&per_page=10"
        )
        for pr in resp.json() or []:
            head = pr.get("head") or {}
            if head.get("ref") == head_branch:
                return {
                    "number": pr.get("number"),
                    "url": pr.get("html_url"),
                    "state": pr.get("state"),
                    "title": pr.get("title"),
                }
        return None

    def create_pr(self, owner: str, repo: str, head: str, base: str, title: str, body: str) -> dict:
        """POST /repos/{o}/{r}/pulls.

        Idempotent: if GitHub responds 422 'pull request already exists', return the
        existing PR instead of raising (D9: one PR per branch).
        """
        resp = self._request(
            "POST",
            f"/repos/{owner}/{repo}/pulls",
            json_body={"title": title, "head": head, "base": base, "body": body},
            allow_status=(422,),
        )
        if resp.status_code == 422:
            existing = self.find_pr(owner, repo, head)
            if existing:
                logger.info("[GitHubClient] PR already exists for %s — reusing #%s", head, existing["number"])
                return {**existing, "existing": True}
            raise GitHubError(
                "GitHub refused PR creation (422): " + redact(resp.text[:300], self.token)
            )
        pr = resp.json()
        return {
            "number": pr.get("number"),
            "url": pr.get("html_url"),
            "state": pr.get("state"),
            "title": pr.get("title"),
            "existing": False,
        }

    # (422 branch above reuses find_pr which returns the "existing" shape)

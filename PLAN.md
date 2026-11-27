# PLAN.md — "Repo URL + PAT → LLM Bug Find → Auto-Heal → Pull Request"

> Companion to `bible.md`. Scope: make **"give me a GitHub repo URL and a PAT, and the system will find the bugs in it, fix them, and open a PR on your repo with your PAT"** work completely.
> Status: READY TO BUILD — decisions locked (see §7).

---

## 0. Locked Decisions

| # | Decision | Choice |
|---|---|---|
| D1 | Bug discovery | **Merged**: run repo's own tests when they exist (real failures) **+** LLM reviews the source code and reports bugs it sees. Both feed the same fixer. |
| D2 | Bug review depth | **Whole source tree, capped** (~25–30 source files / ~200KB, prioritize small files in `src/`, skip vendored/build dirs). |
| D3 | Fix → PR shape | **One review pass → apply all found fixes → optional re-test loop → a single PR per run.** No iterative re-review of diffs. |
| D4 | Commit strategy | **Squash** all `[AI-AGENT]` fix commits into one "AI Fix: ..." commit before pushing (details preserved in PR body). |
| D5 | Branch naming | **Unique branch per run**: `<TEAM>_<LEADER>_AI_Fix_<RRUN7>` (suffix = 7-char base36 random), so every run gets its own PR, no collisions. Hackathon prefix intact. |
| D6 | Validation before PR | **Syntax gate (already built) + optional re-test** if the repo has tests. PR happens **even if tests are absent or still failing** (PR body states remaining failures honestly). |
| D7 | Deploy step | **Auto-deploy disabled by default** (`AUTO_DEPLOY=false` env option to re-enable). PR flow is the goal. |
| D8 | LLM provider | **OpenRouter** (free models) as configured provider in `python-service/.env`. User will supply `OPENROUTER_API_KEY`. |
| D9 | PR on partial | PR always when ≥1 fix was applied, regardless of final test status. |

---

## 1. Target Workflow

```
User (frontend HealingAgentPage)
  ├─ inputs: GitHub repo URL, Team Name, Leader Name, PAT token (required for PR), retry limit
  └─ POST /run-agent ────────────────────────────────────►  python-service :8000
                                                             │
 0. PAT VALIDATION (fail fast, ≤ ~10s)                       │
     GET /user  → token valid?                               │
     GET /repos/{owner}/{repo} → repo visible to token?      │
         learn default_branch, private flag                   │
     Bad token/scope/repo → job FAILED with precise error    │
 1. CLONE with PAT: git clone https://x-access-token:<PAT>@github.com/owner/repo.git
 2. BRANCH: checkout -b <TEAM>_<LEADER>_AI_Fix_<run suffix>
 3. ANALYZE  RepoAnalyzerAgent (unchanged): language, framework, module system, test files
 4. DISCOVER BUGS  (bug list assembly = the new part)
     ┌─ (a) TEST FAILURES (if repo has tests):
     │      TestRunnerAgent runs suite (Docker sandbox / local)
     │      FailureClassifierAgent → classified_failures[]
     └─ (b) LLM BUG REVIEW (always):
            BugHunterAgent walks source tree (capped per D2),
            skips tests?  → NO: reviews source, excludes vendored dirs
            LLM returns structured bugs: {file, bug_type, line, description, raw_error}
            →  same shape as classified_failures → MERGE + dedup (file, bug_type, line)
 5. FIX LOOP (FixGeneratorAgent, existing engine)
     deterministic DEPENDENCY/STRUCTURAL handlers first, LLM fixes after,
     syntax gate, [AI-AGENT] commit per fix
     (if repo had tests: iterate — re-run tests between rounds up to retry_limit,
      purely to VERIFY/improve fixes; review is NOT repeated per D3)
 6. FINALIZE (whenever cumulative_fixes > 0)  ← NOT gated on tests passing
     a. squash: reset --soft <base_commit> → 1 commit "AI Fix: Automated fixes for Team/Leader"
     b. push: git push https://x-access-token:<PAT>@github.com/owner/repo.git <branch>
     c. CREATE PR (REST): POST /repos/{o}/{r}/pulls
         title: "[AI-AGENT] Fix bugs for <Team> / <Leader>"
         head: <branch>   base: <default_branch>
         body: generated markdown (§5.4)
 7. RESULT -> /agent-status/{job_id} gains: pr_url, pr_number, default_branch,
    pr_status, git_push_status
 ◄─ Frontend: live terminal logs + PR card with clickable link
```

**Acceptance criteria (definition of done):**
1. Public repo with seeded bugs + valid PAT → bugs found (test-failures and/or LLM review), fixes applied, PR opened, dashboard shows PR card.
2. Private repo + valid PAT → same (token-authenticated clone works).
3. Invalid PAT → fail-fast FAILED with clear message, no healing work wasted.
4. Same repo healed twice → two distinct branches, two distinct PRs, neither run breaks the other.
5. Repo with no tests at all → LLM review still finds bugs → fixes → PR (this is the demo showcase).
6. Repo with green tests but latent bugs → review finds them → fixes → PR.
7. Token never appears in logs, jobs.json, results.json, or streamed messages.
8. PAT without PR/contents scope → precise error naming the missing scope.

---

## 2. Current-State Audit

### 2.1 Already works — reuse as-is

| Capability | Location (file:line) |
|---|---|
| Async job runner, status/log polling | `python-service/src/main.py:168-239` |
| Public clone + dir flattening | `orchestrator.py:490 _clone_repo` |
| Branch creation + base commit capture | `orchestrator.py:511 _create_branch` |
| Language/framework/module detection | `repo_analyzer.py` |
| Docker-sandbox (or local) test execution | `test_runner.py` (`USE_DOCKER` switch) |
| Failure classification LLM + regex fallback | `failure_classifier.py` |
| **Fix engine**: deterministic DEPENDENCY/STRUCTURAL + LLM fixes + syntax gate + per-fix commit | `fix_generator.py` |
| Stop conditions | `ci_monitor.py` |
| **Squash + authenticated push** (needs hardening only) | `orchestrator.py:345 _git_push` — soft reset to base commit, 1 commit, `push -f https://<PAT>@...` |
| Unified LLM client w/ rate limiting + retries | `src/llm/client.py` (set to OpenRouter via env) |
| Frontend form incl. PAT input + polling dashboards | `HealingAgentPage.jsx`, `healingService.js` |

### 2.2 Missing — must build

1. **`BugHunterAgent`** — LLM code-review pass over the source tree producing structured bugs. *(Entirely new; the pipeline's only discovery mechanism today is executed tests — `orchestrator.py:129-226` — which is exactly the gap you called out.)*
2. **`src/github_client.py`** — GitHub REST wrapper: token validation, repo metadata (default branch / private), PR creation, existing-PR lookup, URL parsing, token redaction. httpx-based (httpx already in requirements — zero new deps).
3. **PAT-authenticated clone** — `_clone_repo` clones anonymously today; private repos fail.
4. **Fail-fast PAT validation + repo metadata** before clone.
5. **PR creation + idempotency** (none exists).
6. **Always-finalize logic** — push+PR only happens on `status == PASSED` today (`orchestrator.py:154`); must fire for PARTIAL and for any run with ≥1 fix (D9).
7. **Unique branch suffix** per run (D5) — else second run force-pushes the same branch.
8. **New result fields** `pr_url, pr_number, pr_state, pr_status, default_branch, repo_owner, repo_name` in `_build_result` (`orchestrator.py:579`).
9. **Frontend PR card** in `RunSummaryCard` + "PR created" terminal logs.
10. **Token redaction utility** — `git_push_status`/exceptions can echo auth-bearing URLs today.

### 2.3 Broken/risky — fix as drive-bys

| Issue | Location | Fix |
|---|---|---|
| **OpenRouter key missing/expired → zero LLM fixes → empty PR** | `python-service/.env` | P0: add `GET /health/llm` reporting `{provider, model, ready}`; user supplies real key |
| Default branch hardcoded assumptions (`Deploy: inner_port 3000/8000`, push target) | `orchestrator.py:441`, `_git_push` | use `default_branch` from API for PR base |
| `GITHUB_TOKEN` env declared but unused; confusing vs per-request PAT | `.env` wiring | remove from config docs (per-request PAT is the only channel) |
| Push URL built only for `https://` scheme; SSH URLs break | `orchestrator.py:381` | central `parse_github_url`/`auth_clone_url` |
| `MAX_RETRIES` env unused (request `retry_limit` wins) | `run-agent` models | drop from env docs |
| Deploy step runs by default, can dominate run time | `orchestrator.py:159-164` | gate behind `AUTO_DEPLOY` (false) |
| Duplicate `repeated_failures` key; frontend hardcoded `/5`; no `timestamps` in result despite UI reading it | `orchestrator.py:625-626`, `HealingAgentPage.jsx:200,876` | fix while touching those spots |

---

## 3. New Component Spec: `python-service/src/github_client.py`

```python
class GitHubError(Exception):      detail: str
class GitHubAuthError(GitHubError)     # 401/403 — token invalid or scope missing
class GitHubRepoError(GitHubError)     # 404 — token can't see repo
class GitHubRateError(GitHubError)     # 429 / rate-limit headers

class GitHubClient:
    def __init__(token)                # httpx client: Bearer auth, Accept: application/vnd.github+json, 30s timeout
    def validate() -> {"login"}        # GET /user
    def get_repo(owner, repo) -> {"default_branch", "private", "full_name", "permissions"}   # GET /repos/{o}/{r}
    def find_pr(owner, repo, head)     # GET /repos/{o}/{r}/pulls?head={owner}:{branch}&state=all
    def create_pr(owner, repo, head, base, title, body)
        # 422 & "already exists" in message → return find_pr(...) (idempotent safety net)

def parse_github_url(url) -> (owner, repo)
    # accepts github.com/o/r | https://github.com/o/r(.git) | git@github.com:o/r(.git) | o/r
def auth_clone_url(repo_url, token) -> str   # https://x-access-token:<token>@github.com/o/r.git
def auth_push_url(repo_url, token)  -> str   # same URL family used by push
def redact(text, token) -> str              # token → "***"; also token-bearing URLs → "***@github.com/..."
def make_branch_suffix() -> str             # 7-char base36 random (cuid-ish), collision-safe for practical purposes
```

**PAT scope documentation** (embedded in errors + docs page):
- Classic PAT: `repo` scope.
- Fine-grained PAT: Contents `Read & write` + Pull requests `Read & write`.

---

## 4. New Component Spec: `python-service/src/agents/bug_hunter.py`

**BugHunterAgent** — LLM static review → same bug schema as `FailureClassifierAgent` output so
`FixGeneratorAgent` and all downstream machinery (prompts, priorities, FixRecord) work untouched.

```
run(state) -> state.candidate_bugs (merged into classified_failures if no test pass ran yet)
```

Mechanics:
1. File selection: walk `repo_path`; skip `.git, node_modules, .venv, venv, __pycache__, dist, build, .env*`,
   test-file globs (do NOT silently modify test expectations), binaries, files >8KB,
   images/docs/lockfiles. Prefer: files in `src/`, `app/`, `lib/`; then repo-root source files.
   Cap: 25 files / ~200KB total (selection prioritization built into the walker; log which files were reviewed).
2. BATCHED review: group 3–5 files per LLM call (context economy) with shared prompt:
   *“You are a static bug hunter. For each file, report ONLY real defects — crash bugs,
   logic errors, wrong API usage, type errors, off-by-one, missing return, bad import path.
   Do NOT report style/lint. Never report changes to test expectations.”*
   Output: strict JSON array `{file, bug_type ∈ same 8 types, line, description, raw_snippet}`.
3. Config-aware awareness: pass `language/module_system/framework` into the prompt so ESM/CJS and
   framework-usage issues are flagged as STRUCTURAL.
4. Output validation: verify each reported `file` exists on disk (drop hallucinated paths), cap 10 bugs,
   dedup against test-derived failures by `(file, bug_type, line)`.
5. Per-call pacing: reuse `LLMClient.generate_json` (rate-limit/backoff already handled).

**Orchestrator integration:**
```
gen bugs = []
if has_test_files:
    bugs += run tests + classify            # real failures win
    # → if tests produced failures, the fix loop handles them; after fix rounds converge or
    #   exit-0, do ONE review pass for anything tests didn't catch (cheap second opinion)
else:
    bugs += BugHunter(review)               # primary discovery
    # → feed into the same fix loop (FixGeneratorAgent) with test exit_code treated as
    #   "unknown" (single fix round, syntax gate only per D6/D3)
```
Implementation detail: reuse the retry loop; a "review-only" run sets `retry_limit` for the fix loop
to min(retry_limit, 2) since there's no test signal to iterate on.

---

## 5. Orchestrator Rewiring Spec (`orchestrator.py`)

### 5.1 Run start (new, before clone)
```python
if pat_token:
    state.gh_owner, state.gh_repo = parse_github_url(repo_url)   # bad URL → FAILED early
    gh = GitHubClient(pat_token)
    ghu = gh.validate()                    # → "GitHub token invalid" if 401
    rmeta = gh.get_repo(owner, repo)       # → "token cannot access repo X" if 404
    state.default_branch = rmeta["default_branch"]
    state.repo_private = rmeta["private"]
    _log(f"✅ PAT valid ({ghu['login']}), repo private={rmeta['private']}, default branch={rmeta['default_branch']}")
else:
    state.default_branch = None            # detected opportunistically from clone ref output
```

### 5.2 Clone + branch
- `_clone_repo(repo_url, tmp_dir, auth=True)` → authenticated URL via `auth_clone_url`; stderr through `redact()`.
- `_make_branch_name` gains suffix: `f"{t}_{l}_AI_Fix_{make_branch_suffix()}"` (D5). Frontend preview updated accordingly.

### 5.3 Finalize → push → PR (replaces "post-success actions only on PASSED")
```python
def _finalize(state):
    if state.cumulative_fixes == 0:
        _log("No fixes needed — nothing to PR"); return
    if not state.pat_token: pr_status = "not_attempted: no PAT provided"; return
    _git_push(state)                       # existing squash logic; harden URL via auth_push_url; redact stderr
    pr = create_pr(owner, repo,
                   head=state.branch_name, base=state.default_branch or detected,
                   title=f"[AI-AGENT] Fix bugs for {team} / {leader}",
                   body=_pr_body(state))   # auth-error → pr_status="failed: <redacted detail>"
    state.pr_url / pr_number / pr_state / pr_status = ...
    _log("PR #{n} created: {url}")
```
Called **after the loop** whenever `cumulative_fixes > 0` (PASSED **or** PARTIAL — D9).
Deploy moved behind `AUTO_DEPLOY` (default false, D7).

### 5.4 PR body template (auto-generated, from §8 of earlier draft — kept)

```markdown
## 🤖 [AI-AGENT] Automated Bug Fixes — <Team> / <Leader>

Generated by AutoCure. Fixes verified via syntax checks + (when tests exist) re-running
the suite in an isolated Docker sandbox.

### Summary
- Run status: <PASSED|PARTIAL> · Iterations: N · Fixes: <cumulative> · Time: <t>s

### Bugs found
| Source | File | Type | Line | Detail |
|---|---|---|---|---|
| tests | src/a.js | LOGIC | 12 | expected 3, got undefined — missing return |
| LLM review | src/b.py | SYNTAX | 8 | missing colon |

### Fixes applied
| File | Commit | Explanation |
|---|---|---|
| src/a.js | [AI-AGENT] Fix LOGIC ... | added return statement |

### Test outcome
- Iteration 1: exit 1 → 3 failures → 3 fixes
- Iteration 2: exit 0 → green ✅          (or: still failing: <remaining> — noted honestly)

*Test files were never modified — fixes target implementations only.*
```

### 5.5 Result contract additions
`owner, repo_name, default_branch, repo_private, pr_url, pr_number, pr_state, pr_title, pr_status,
git_push_status` (extends §6.1 of bible.md). No token anywhere.

---

## 6. Implementation Phases

| Phase | Work | Files |
|---|---|---|
| **P0** Keys & health | `GET /health/llm` reporting `{provider, model, ready}`; set `LLM_PROVIDER=openrouter` + real `OPENROUTER_API_KEY` (user provides); smoke test a tiny repo end-to-end with `USE_DOCKER=false` | `src/main.py`, `.env` |
| **P1** GitHub client | `github_client.py` per §3 + `tests/test_github_client.py` (URL parsing matrix, redaction, PR-422 idempotency via mocked transport) | new file + tests |
| **P2** Token pipeline | validation & repo metadata pre-clone; authenticated clone; redaction on all subprocess stderr logging | `orchestrator.py`, `main.py` |
| **P3** BugHunterAgent | agent per §4 + wiring into orchestrator discovery step; merge/dedup with test failures | `agents/bug_hunter.py`, `orchestrator.py` |
| **P4** Finalize: push+PR | `_finalize` (always-on), `_pr_body`, result contract fields; branch suffix (D5); `AUTO_DEPLOY` gate (D7) | `orchestrator.py`, `main.py` |
| **P5** Frontend | PR card in RunSummaryCard (`pr_url` click-target + `pr_state` chip + `pr_status` when absent); branch preview w/ suffix; PAT field hint (scopes); "PR created" x4 expected in terminal window automatically | `HealingAgentPage.jsx`, `DocsPage.jsx` |
| **P6** E2E | see test matrix below; two scratch repos (one public, one private) owned by user | manual + `pytest` |

Status (as of Oct 22, 2026):
- P0 ✅ P1 ✅ (30/30 tests) P2 ✅ (39/39) P3 ✅ (bug_hunter + merged discovery, helpers `_merge_bugs`/`_apply_stop_reason`) P4 ✅ (`_finalize`/`_pr_body`/branch suffix/AUTO_DEPLOY/result contract; `_git_push` hardened via `auth_github_com_url` + redaction; dead `_generate_placeholder_tests`/`_commit_generated_tests` removed; `_copy_local_repo` fixture fallback for plain dirs; `_github_preflight` validates PAT against mock API when GITHUB_API_URL is set) — 74/74 tests pass (`pytest tests/ -q`), app boots, `/health/llm` ok.
- P3/P4 test files: `tests/test_bug_hunter.py`, `tests/test_orchestrator_finalize.py`, `tests/test_orchestrator_run_offline.py` (offline run→PR creation with FakeGH).
- P5 ✅ `RunSummaryCard` + new `PRCard` (pr_url link, pr_state chip, pr_status failure/not-attempted line, "existing PR reused" note); PAT scope hint (fine-grained: PRs read/write + Contents read/write; classic: repo); branch preview shows `<TEAM>_<LEADER>_AI_Fix_<suffix>`; DocsPage gets a dedicated GitHub-token section. `npx vite build` passes.
- P6 ✅ (offline): `tests/test_e2e_mock_github_api.py` — mock GitHub API via `GITHUB_API_URL`, preflight token validation + repo metadata (private/trunk), full run → real HTTP PR creation, PAT-rejection fail-fast, redaction sweep over results.json/jobs.json/result dict. `github_client` now reads `GITHUB_API_URL` at client construction so the env can be set per-process.
- Remaining: P6 real-key E2E with user-supplied OPENROUTER_API_KEY + real GitHub repo (needs user).

### P6 E2E test matrix
| # | Scenario | Expected |
|---|---|---|
| T1 | Public + valid PAT + buggy repo | PR opened, PR card shown |
| T2 | **Private** + valid PAT | clone works, PR opened |
| T3 | Invalid PAT | fail-fast ≤10s, clear error |
| T4 | PAT missing PR/contents scope | error names the scope |
| T5 | Repo with **no tests** | review finds bugs → fixes → PR (D1) ✅ showcase |
| T6 | Repo with green tests + latent bugs | review finds them → PR |
| T7 | Re-run on same repo | new branch + new PR, prior run untouched (D5) |
| T8 | LLM key blank/down | no fixes; PARTIAL/FAILED message; no PR |
| T9 | `USE_DOCKER=false` host run | works for non-Docker users |
| T10 | Redaction sweep | `grep` tokens in jobs.json / results.json / streamed logs → zero hits |

---

## 7. Security Rules (hard requirements)

1. All token-bearing text passes `redact()` before logging or persisting.
2. `jobs.json`, `results.json`, `/agent-status`, `/agent-logs` must contain zero token material — add a unit test asserting this on a sample run (T10).
3. Git URLs with embedded tokens never echo via subprocess stderr (pipe through redaction before logging).
4. Document: PAT transits over HTTPS in real deployments; local HTTP is dev-only.
5. Token lives only in process memory for the job's duration.

---

## 8. Effort Estimate

| Phase | Size |
|---|---|
| P0 | tiny (hours) |
| P1 | small (github_client ~180 lines + tests) |
| P2 | small |
| P3 | medium (new agent + prompts + selection walker) |
| P4 | medium (restructure finalize, PR body, contract) |
| P5 | small (UI card + hints) |
| P6 | medium (manual E2E matrix) |

Ordering matters: P0 → P1 → P2 → P3/P4 (parallelizable) → P5 → P6.

## 9. Out of scope (park)

- Fixing style/lint noise (reviewer prompt excludes them).
- Cross-repo concurrency beyond README notes; multi-tenant persistence; real DB.
- Node backend changes — the legacy Swagger-testing flow is untouched.
- PR review/comment automation, issue linkage, follow-up CI runs on the PR.

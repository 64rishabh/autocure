"""
OrchestratorAgent: The top-level controller that coordinates all sub-agents.
Manages the retry loop, maintains shared state, and produces the final results.

v2: Cumulative fix tracking, iteration snapshots, oscillation/no-progress
    early termination, improved result reporting with all_fixes.

LOOP ORDER:
  1. Clone repo & create branch
  2. RepoAnalyzerAgent → detect lang/framework + test files + module system
  3. If no test files → LLM generates basic test stubs
  4. (Loop up to retry_limit):
     a. TestRunnerAgent        → run tests in Docker
     b. FailureClassifierAgent → classify errors (STRUCTURAL first)
     c. FixGeneratorAgent      → apply patches (structural → LLM)
     d. CIMonitorAgent         → decide continue/stop (oscillation/progress-aware)
"""
import os
import re
import json
import time
import shutil
import logging
import subprocess
import tempfile
from typing import Optional

from .shared_state import SharedState, FixRecord
from .repo_analyzer import RepoAnalyzerAgent
from .test_runner import TestRunnerAgent
from .failure_classifier import FailureClassifierAgent
from .fix_generator import FixGeneratorAgent
from .ci_monitor import CIMonitorAgent

from src.github_client import (
    GitHubClient,
    GitHubError,
    GitHubAuthError,
    GitHubRepoError,
    GitHubRateError,
    parse_github_url,
    auth_github_com_url,
    auth_clone_url,
    redact,
    make_branch_suffix,
)

logger = logging.getLogger(__name__)


class OrchestratorAgent:
    """
    Top-level orchestrator that runs the full CI/CD healing pipeline.

    Flow:
      1. Clone repo & create branch
      2. RepoAnalyzerAgent  → detect lang/framework + scan for test files
      3. (If no tests found → generate stub tests or emit clear message)
      4. Loop up to retry_limit:
         a. TestRunnerAgent          → run tests in Docker
         b. FailureClassifierAgent   → classify errors from output
         c. FixGeneratorAgent        → generate + commit patches
         d. CIMonitorAgent           → decide continue / stop
      5. Write results & return
    """

    def __init__(self, retry_limit: int = 5, log_callback=None, progress_callback=None):
        self.retry_limit = retry_limit
        self._log = log_callback or (lambda msg, level="info": None)
        # progress_callback(current_iteration, effective_limit) — live iteration bar
        self._progress = progress_callback or (lambda it, mx: None)
        self.analyzer = RepoAnalyzerAgent()
        self.runner = TestRunnerAgent()
        self.classifier = FailureClassifierAgent()
        self.fixer = FixGeneratorAgent()
        self.monitor = CIMonitorAgent()
        from .bug_hunter import BugHunterAgent  # v3: LLM source-review discovery (D1)
        self.bug_hunter = BugHunterAgent()

    def run(self, repo_url: str, team_name: str, leader_name: str, pat_token: Optional[str] = None) -> dict:
        state = SharedState(
            repo_url=repo_url,
            team_name=team_name,
            leader_name=leader_name,
            pat_token=pat_token,
            retry_limit=self.retry_limit,
            start_time=time.time()
        )

        tmp_dir = tempfile.mkdtemp(prefix="cicd_repo_")
        try:
            state.repo_path = tmp_dir

            # ── Step 0: PAT pre-flight (fail fast before any heavy work) ────
            preflight_err = self._github_preflight(state, pat_token)
            if preflight_err:
                state.final_status = "FAILED"
                state.error_message = preflight_err
                return self._build_result(state)

            state.branch_name = self._make_branch_name(team_name, leader_name)

            # ── Step 1: Clone ──────────────────────────────────────────────
            self._log(f"Cloning repository: {repo_url}")
            logger.info(f"[OrchestratorAgent] Cloning {repo_url} into {tmp_dir}")
            clone_ok = self._clone_repo(repo_url, tmp_dir, pat_token=pat_token)
            if not clone_ok:
                state.final_status = "FAILED"
                state.error_message = f"Failed to clone repository: {repo_url}"
                self._log(f"❌ Clone failed for {repo_url}", "error")
                return self._build_result(state)

            self._log(f"✅ Repository cloned successfully")
            self._log(f"Creating branch: {state.branch_name}")
            logger.info(f"[OrchestratorAgent] Creating branch: {state.branch_name}")
            state.base_commit = self._create_branch(tmp_dir, state.branch_name)
            self._log(f"✅ Branch '{state.branch_name}' created")

            # ── Step 2: Analyze repo ───────────────────────────────────────
            self._log("Analyzing repository structure (language, framework, test files)...")
            state = self.analyzer.run(state)
            self._log(f"✅ Detected: language={state.language}, framework={state.test_framework}, module={state.module_system or 'N/A'}")

            # ── Step 3: Discover bugs — D1: test failures + LLM review merged ──
            self._log("Checking for existing test files...")
            has_tests = self._has_test_files(state)
            state.review_complete = False  # local tracker; harmless extra attr

            if has_tests:
                self._log("✅ Test files found")
                # (a) Real test signal first
                self._log("Running the repository's test suite (initial pass)...")
                state = self.runner.run(state)
                if state.test_exit_code != 0:
                    self._log(f"Tests failed (exit code {state.test_exit_code}). Classifying failures...")
                    state = self.classifier.run(state)
                    self._log(f"Found {len(state.classified_failures)} test failure(s).")
                else:
                    self._log("✅ Test suite is green — no execution failures.")
            else:
                self._log("⚠ No test files found — LLM code review will drive discovery...", "warn")

            # (b) LLM source review — always runs (merged discovery per D1)
            self._log("Reviewing source code for bugs (LLM static review)...")
            state = self.bug_hunter.run(state)
            state.review_complete = True
            if state.review_bugs:
                self._log(f"🔍 LLM review found {len(state.review_bugs)} suspected bug(s).")
            else:
                self._log("ℹ LLM review found no additional bugs.")

            # ── Step 4: Healing loop ───────────────────────────────────────
            # Round 1 fixes what discovery found; rounds 2+ re-run tests to verify
            # and fix anything still failing. Repos without tests get ONE round
            # (no test signal to iterate on) per D3.
            effective_limit = state.retry_limit if has_tests else 1

            # Seed the worklist once: test failures + review bugs (consumed once — D3)
            state.classified_failures = self._merge_bugs(state.classified_failures, state.review_bugs)
            state.review_bugs = []
            state.total_failures = len(state.classified_failures)
            if state.classified_failures:
                self._log(f"Worklist: {len(state.classified_failures)} bug(s) to fix.")

            while state.current_iteration < effective_limit:
                state.current_iteration += 1
                self._progress(state.current_iteration, effective_limit)
                self._log(f"━━━ Iteration {state.current_iteration}/{effective_limit} ━━━")
                logger.info(f"\n{'='*60}")
                logger.info(f"[OrchestratorAgent] >>> ITERATION {state.current_iteration}/{effective_limit}")
                logger.info(f"{'='*60}")

                # a) Verification re-run (rounds ≥ 2, test repos only)
                if has_tests and state.current_iteration > 1:
                    self._log("Re-running tests to verify previous fixes...")
                    state = self.runner.run(state)
                    if state.test_exit_code == 0:
                        state.final_status = "PASSED"
                        self._log("✅ All tests passed!")
                        logger.info("[OrchestratorAgent] ✅ Tests passed!")
                        state.classified_failures = []
                        state.fixes_applied = []
                        state.total_failures = 0
                        state.total_fixes = 0
                        state.record_iteration()
                        break
                    self._log(f"Tests still failing (exit code {state.test_exit_code}). Classifying...")
                    state = self.classifier.run(state)

                # b) Nothing left to fix?
                if not state.classified_failures:
                    state.final_status = "PASSED"
                    self._log("✅ No outstanding bugs — pipeline clean.")
                    state.record_iteration()
                    break

                # c) Apply fixes (FixGeneratorAgent handles both test-derived
                #    and review-derived bugs through the same engine)
                self._log("Generating and applying fixes...")
                state = self.fixer.run(state)
                num_fixes = len(state.fixes_applied)
                self._log(f"Applied {num_fixes} fix(es) this iteration (cumulative: {state.cumulative_fixes})")

                # d) Snapshot / monitor
                if has_tests:
                    monitor_result = self.monitor.run(state)
                    logger.info(
                        f"[OrchestratorAgent] Monitor decision: {monitor_result['reason']} | "
                        f"Cumulative fixes: {state.cumulative_fixes}"
                    )
                    self._log(f"Monitor: {monitor_result['reason']}")
                    if monitor_result["should_stop"]:
                        self._apply_stop_reason(state, monitor_result["reason"])
                        break
                else:
                    # review-driven single round (D3)
                    state.record_iteration()

                if not has_tests:
                    break

            if state.final_status == "PENDING":
                if has_tests:
                    # loop exhausted without tests going green
                    state.final_status = "PARTIAL" if state.cumulative_fixes > 0 else "FAILED"
                    state.error_message = state.error_message or (
                        f"Retry limit ({effective_limit}) reached. "
                        f"Applied {state.cumulative_fixes} fix(es) but {state.total_failures} failure(s) remain."
                    )
                else:
                    state.final_status = "PARTIAL" if state.cumulative_fixes > 0 else "FAILED"

            # ── Step 5: Finalize — push + PR whenever ≥1 fix (PASSED or PARTIAL) ──
            self._finalize(state)

        except Exception as e:
            logger.exception(f"[OrchestratorAgent] Unhandled error: {e}")
            state.final_status = "FAILED"
            state.error_message = str(e)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        state.end_time = time.time()
        return self._build_result(state)

    # ─── Bug-list helpers (v3, D1/D3) ─────────────────────────────────────────

    @staticmethod
    def _merge_bugs(base_bugs: list, review_bugs: list) -> list:
        """Merge test-derived failures with LLM-review bugs; dedup (file, bug_type, line)."""
        merged, seen = [], set()
        for b in list(base_bugs) + list(review_bugs):
            if not isinstance(b, dict):
                continue
            key = (b.get("file", ""), b.get("bug_type", ""), b.get("line", 0))
            if key in seen:
                continue
            seen.add(key)
            merged.append(b)
        return merged

    def _apply_stop_reason(self, state: SharedState, reason: str):
        """Translate a CIMonitor stop reason into final status/error."""
        if reason == "TESTS_PASSED":
            state.final_status = "PASSED"
            return
        state.final_status = "PARTIAL" if state.cumulative_fixes > 0 else "FAILED"
        if reason == "OSCILLATING":
            repeated = state.get_repeated_failures()
            state.error_message = (
                f"Healing loop detected oscillation — same failures recurring: "
                f"{', '.join(repeated[:5])}. "
                f"Applied {state.cumulative_fixes} fix(es) before stopping."
            )
        elif reason == "NO_PROGRESS":
            state.error_message = (
                f"No progress for 2 consecutive iterations. "
                f"Applied {state.cumulative_fixes} fix(es) total but "
                f"{state.total_failures} failure(s) remain."
            )
        elif reason == "RETRY_LIMIT_REACHED":
            state.error_message = (
                f"Retry limit ({state.retry_limit}) reached. "
                f"Applied {state.cumulative_fixes} fix(es) but "
                f"{state.total_failures} failure(s) remain."
            )

    # ─── GitHub pre-flight (v3) ───────────────────────────────────────────────

    @staticmethod
    def _is_local_repo_path(url: str) -> bool:
        """Fixture/test mode: a local directory can be passed as the 'repository'."""
        if not url:
            return False
        if os.path.isdir(url):
            return True
        return url.rstrip("/").endswith(".git") and os.path.isdir(url[:-len(".git")])

    def _github_preflight(self, state: SharedState, pat_token: Optional[str]) -> Optional[str]:
        """
        Parse the repo URL and (when a PAT is given) validate the token and read
        repo metadata (default branch, private flag) BEFORE any heavy work.

        Returns None on success, or an error string (already redacted) on failure.
        """
        # Local fixture mode (tests / offline demos)
        if self._is_local_repo_path(state.repo_url):
            if not state.repo_owner:
                state.repo_owner = "local"
                state.repo_name = "fixture"
                state.default_branch = "main"
            self._log("Local repository path detected — running in fixture mode.")
            if pat_token and os.getenv("GITHUB_API_URL"):
                # Mock-API mode (GITHUB_API_URL override): safe to validate live,
                # unlike api.github.com which must never be hit by tests/demos.
                return self._validate_pat(state, pat_token, "local", "fixture")
            if pat_token:
                self._log("PAT present in fixture mode — skipped live GitHub validation.")
            return None

        try:
            owner, repo = parse_github_url(state.repo_url)
        except GitHubRepoError as e:
            return redact(e.detail, pat_token or "")

        state.repo_owner = owner
        state.repo_name = repo

        if not pat_token:
            self._log("ℹ No PAT supplied — discovery/fixing run only (no push/PR).")
            return None

        return self._validate_pat(state, pat_token, owner, repo)

    def _validate_pat(self, state: SharedState, pat_token: str, owner: str, repo: str) -> Optional[str]:
        """Validate PAT against the GitHub API and enrich state with repo metadata."""
        try:
            gh = GitHubClient(pat_token)
            user = gh.validate()
            meta = gh.get_repo(owner, repo)
            state.default_branch = meta["default_branch"]
            state.repo_private = meta["private"]
            state.pat_validated = True
            self._log(
                f"✅ GitHub token valid (user: {user.get('login', '?')}) — "
                f"repo {'private' if meta['private'] else 'public'}, "
                f"default branch: {meta['default_branch']}"
            )
            gh.close()
            return None
        except (GitHubAuthError, GitHubRepoError, GitHubRateError, GitHubError) as e:
            return redact(e.detail, pat_token or "")
        except Exception as e:  # never leak raw exceptions upward
            return redact(f"Unexpected GitHub pre-flight error: {e}", pat_token or "")

    # ─── Test file helpers ────────────────────────────────────────────────────

    TEST_FILE_PATTERNS = {
        "python": [
            r"test_.*\.py$", r".*_test\.py$", r"tests?[\\/].*\.py$",
        ],
        "node": [
            r".*\.(test|spec)\.(js|ts|jsx|tsx)$",
            r"__tests__[\\/].*\.(js|ts|jsx|tsx)$",
        ],
        "go": [r".*_test\.go$"],
        "ruby": [r"spec[\\/].*_spec\.rb$", r"test[\\/].*_test\.rb$"],
        "java": [r".*Test\.java$", r".*Tests\.java$"],
    }

    def _has_test_files(self, state: SharedState) -> bool:
        patterns = self.TEST_FILE_PATTERNS.get(state.language, [])
        if not patterns:
            return True

        for root, _, files in os.walk(state.repo_path):
            parts = root.replace("\\", "/").split("/")
            if any(p.startswith(".") or p in ("node_modules", ".venv", "venv", "__pycache__") for p in parts):
                continue
            for fname in files:
                rel = os.path.relpath(os.path.join(root, fname), state.repo_path).replace("\\", "/")
                for pat in patterns:
                    if re.search(pat, rel, re.IGNORECASE):
                        logger.info(f"[OrchestratorAgent] Found test file: {rel}")
                        return True

        logger.warning(f"[OrchestratorAgent] No test files found for language='{state.language}'")
        return False

    # ─── Helpers ─────────────────────────────────────────────────────────────

    def _make_branch_name(self, team_name: str, leader_name: str) -> str:
        def sanitize(s: str) -> str:
            # Replace spaces with underscores, remove non-alphanumeric (keep underscores), uppercase
            s = s.replace(" ", "_")
            s = re.sub(r"[^A-Za-z0-9_]", "", s)
            return s.upper()

        t = sanitize(team_name)
        l = sanitize(leader_name)
        # v3 (D5): unique per run so every run gets its own branch + PR without collisions
        return f"{t}_{l}_AI_Fix_{make_branch_suffix()}"

    # ─── Finalize: push + PR (v3) ─────────────────────────────────────────────

    def _finalize(self, state: SharedState):
        """
        Runs after the healing loop, regardless of PASSED/PARTIAL (D9).
        Pushes (squashed) fixes when present and opens a PR with the PAT.
        Sets state.pr_status to one of:
            created | existing | failed: <reason> | not_attempted: <reason>
        """
        if state.cumulative_fixes == 0:
            state.pr_status = "not_attempted: no fixes applied"
            self._log("No fixes needed — push/PR skipped.")
            return

        if not state.pat_token:
            state.pr_status = "not_attempted: no PAT provided"
            self._log("⚠ No PAT provided — fixes stay local (no push / no PR).", "warn")
            return

        # 1. Push the squashed fix branch
        self._log("Pushing fixes to GitHub...")
        self._git_push(state)
        push_note = redact(state.git_push_status or "", state.pat_token)
        self._log(f"Git push: {push_note}")
        if "Failed" in push_note and not self._is_local_repo_path(state.repo_url):
            state.pr_status = f"failed: push did not succeed ({push_note})"
            self._log("❌ Skipping PR creation because the push failed.", "error")
            return

        # 2. Create the PR
        self._log("Creating pull request on GitHub...")
        try:
            gh = GitHubClient(state.pat_token)
            owner = state.repo_owner or "local"
            repo = state.repo_name or "fixture"
            base = state.default_branch or "main"
            title = f"[AI-AGENT] Fix bugs for {state.team_name} / {state.leader_name}"
            pr = gh.create_pr(
                owner=owner, repo=repo, head=state.branch_name, base=base,
                title=title, body=self._pr_body(state),
            )
            state.pr_url = pr.get("url")
            state.pr_number = pr.get("number")
            state.pr_state = pr.get("state")
            state.pr_title = pr.get("title")
            state.pr_status = "existing" if pr.get("existing") else "created"
            self._log(
                f"✅ {'PR exists — ' if pr.get('existing') else ''}Pull request #{pr.get('number')}: {pr.get('url')}"
            )
            gh.close()
        except (GitHubAuthError, GitHubRepoError, GitHubRateError, GitHubError) as e:
            state.pr_status = f"failed: {redact(e.detail, state.pat_token)}"
            self._log(f"❌ Pull request creation failed: {state.pr_status}", "error")
        except Exception as e:
            state.pr_status = f"failed: {redact(str(e), state.pat_token)}"
            self._log(f"❌ Pull request creation crashed: {state.pr_status}", "error")

        # 3. Optional demo deployment (D7: off by default)
        if os.getenv("AUTO_DEPLOY", "false").lower() == "true" and state.final_status == "PASSED":
            self._log("AUTO_DEPLOY=true — deploying healed app to a container...")
            self._deploy_container(state)
            if getattr(state, "deployment_url", None) and not str(state.deployment_url).startswith("Failed"):
                self._log(f"✅ Deployed at {state.deployment_url}")
            else:
                self._log("⚠ Deployment skipped or failed", "warn")

    def _pr_body(self, state: SharedState) -> str:
        """Auto-generated markdown body for the pull request (PLAN.md §5.4)."""
        def _fix(f):
            if isinstance(f, FixRecord):
                return f.file, f.bug_type, f.line, (f.explanation or "")[:120]
            return f.get("file", "?"), f.get("bug_type", "?"), f.get("line", 0), (f.get("explanation", "") or "")[:120]

        fixes_rows = "\n".join(
            f"| {file} | {bug_type} | {line} | {explanation} |"
            for file, bug_type, line, explanation in (_fix(f) for f in state.all_fixes_applied)
        ) or "| — | — | — | — |"

        bugs_rows = "\n".join(
            f"| {b.get('file', '?')} | {b.get('bug_type', '?')} | {b.get('line', 0)} | "
            f"{(b.get('description', '') or '')[:120]} |"
            for b in (state.classified_failures or [])
        ) or "| — | — | — | — |"

        history_lines = []
        for snap in state.iteration_history:
            outcome = "green ✅" if snap.exit_code == 0 else f"{snap.failure_count} failure(s)"
            history_lines.append(
                f"- Iteration {snap.iteration}: exit {snap.exit_code} → {outcome} → {snap.fix_count} fix(es)"
            )
        history_md = "\n".join(history_lines) or "- (no iterations recorded)"

        return f"""## 🤖 [AI-AGENT] Automated Bug Fixes — {state.team_name} / {state.leader_name}

Generated by **AutoCure** (RIFT 2026). Fixes pass a syntax gate and, when the repo
has tests, the suite was re-run in an isolated Docker sandbox.

### Summary
- Run status: **{state.final_status}**
- Iterations used: {state.current_iteration}
- Fixes applied: {state.cumulative_fixes}
- Time taken: {round((state.end_time or time.time()) - (state.start_time or time.time()), 1)}s

### Bugs found
| File | Type | Line | Detail |
|---|---|---|---|
{bugs_rows}

### Fixes applied
| File | Type | Line | Explanation |
|---|---|---|---|
{fixes_rows}

### Verification
{history_md}

{state.error_message if state.error_message else ""}
*Test files were never modified — fixes target implementations only.*
"""

    def _git_push(self, state: SharedState):
        """Push the current branch to origin. If PAT is provided, squash and push to remote."""
        repo_path = state.repo_path
        branch = state.branch_name
        
        logger.info(f"[OrchestratorAgent] Pushing branch {branch} to origin...")

        # If we have a PAT, we want to squash all AI commits into one and push to the user's repo
        if state.pat_token and state.base_commit:
             try:
                self._log("Formatting single squash commit...")
                env = {**os.environ, 
                       "GIT_AUTHOR_NAME": "AI-Fix-Agent", "GIT_AUTHOR_EMAIL": "ai-fix@rift.local",
                       "GIT_COMMITTER_NAME": "AI-Fix-Agent", "GIT_COMMITTER_EMAIL": "ai-fix@rift.local"}

                # 1. Soft reset to base commit (staged changes remain)
                subprocess.run(
                    ["git", "reset", "--soft", state.base_commit],
                    cwd=repo_path, check=True, capture_output=True
                )
                
                # 2. Create the final commit
                commit_msg = (
                    f"AI Fix: Automated fixes for {state.team_name} / {state.leader_name}\n\n"
                    f"Fixes applied: {state.cumulative_fixes}\n"
                    "Agents: Cognitest AI Healing Pipeline"
                )
                subprocess.run(
                    ["git", "commit", "-m", commit_msg],
                    cwd=repo_path, check=True, env=env, capture_output=True
                )
                
                # 3. Construct authenticated URL via shared helper (P2) — host pinned
                #    to github.com and token never logged anywhere below
                owner = state.repo_owner or "owner"
                repo = state.repo_name or "repo"
                auth_url = auth_github_com_url(owner, repo, state.pat_token)

                self._log("Pushing cleanup commit to remote...")
                subprocess.run(
                    ["git", "push", "-f", auth_url, branch],
                    cwd=repo_path, check=True, capture_output=True, text=True
                )
                
                state.git_push_status = "Success (Squashed & Pushed)"
                logger.info("[OrchestratorAgent] ✅ Git push successful (with PAT).")
                return

             except Exception as e:
                # redact(): the exception text can embed the authenticated remote URL
                state.git_push_status = f"Failed (PAT Push): {redact(str(e), state.pat_token)}"
                logger.error("[OrchestratorAgent] PAT push failed: %s", redact(str(e), state.pat_token))
                # Fallthrough to normal push attempt if you want, but usually this is terminal for the push step.
                return

        # Fallback: System credentials push (no squash, just push what we have)
        try:
            # We assume credentials are in the URL or SSH agent is active
            subprocess.run(
                ["git", "push", "-u", "origin", branch],
                cwd=repo_path, check=True, capture_output=True, text=True
            )
            state.git_push_status = "Success"
            logger.info("[OrchestratorAgent] ✅ Git push successful.")
        except subprocess.CalledProcessError as e:
            safe_err = redact(e.stderr if isinstance(e.stderr, str) else str(e.stderr) or "", state.pat_token)
            state.git_push_status = f"Failed (No Auth): {safe_err.strip()[:100]}..."
            logger.warning("[OrchestratorAgent] ❌ Git push failed: %s", redact(str(e.stderr), state.pat_token))

    def _deploy_container(self, state: SharedState):
        """Deploy the fixed app to a random port using Docker."""
        import random, socket
        
        def is_port_in_use(port):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                return s.connect_ex(('localhost', port)) == 0

        # Find a free port
        port = random.randint(9000, 9999)
        while is_port_in_use(port):
            port = random.randint(9000, 9999)
            
        logger.info(f"[OrchestratorAgent] Deploying to port {port}...")
        
        # Build image name
        img_tag = f"cicd-deploy-{state.branch_name.lower()}"
        
        try:
            # Check if Dockerfile exists, if not create one
            dockerfile_path = os.path.join(state.repo_path, "Dockerfile")
            if not os.path.exists(dockerfile_path):
                logger.info(f"[OrchestratorAgent] No Dockerfile found, generating one...")
                self._generate_deployment_dockerfile(state)
            
            inner_port = 3000 # Default assumption
            if state.language == "python": inner_port = 8000
            
            # Build
            build_result = subprocess.run(
                ["docker", "build", "-t", img_tag, "."],
                cwd=state.repo_path, capture_output=True, text=True
            )
            if build_result.returncode != 0:
                error_msg = f"Docker build failed:\n{build_result.stderr}"
                logger.error(f"[OrchestratorAgent] {error_msg}")
                state.deployment_url = f"Failed: {error_msg}"
                return state
            
            # Run
            # Helper to find command
            cmd = []
            if state.language == "node":
                 cmd = ["npm", "start"]
            elif state.language == "python":
                 # Try to guess: uvicorn, flask, python main.py
                 if os.path.exists(os.path.join(state.repo_path, "main.py")):
                      cmd = ["python", "main.py"]
                 else:
                      cmd = ["python", "app.py"]
            
            container_name = f"deploy-{port}"
            docker_cmd = [
                "docker", "run", "-d",
                "-p", f"{port}:{inner_port}",
                "--name", container_name,
                img_tag
            ] + cmd
            
            run_result = subprocess.run(docker_cmd, capture_output=True, text=True)
            if run_result.returncode != 0:
                error_msg = f"Docker run failed:\n{run_result.stderr}"
                logger.error(f"[OrchestratorAgent] {error_msg}")
                state.deployment_url = f"Failed: {error_msg}"
                return state
            
            state.deployment_url = f"http://localhost:{port}"
            logger.info(f"[OrchestratorAgent] ✅ Deployed at {state.deployment_url}")
            
        except Exception as e:
            error_msg = f"Deployment exception: {str(e)}"
            logger.error(f"[OrchestratorAgent] {error_msg}")
            state.deployment_url = f"Failed: {error_msg}"

    def _clone_repo(self, repo_url: str, dest: str, pat_token: Optional[str] = None) -> bool:
        try:
            # ── Local fixture mode: copy the directory (with git init if needed) ──
            if self._is_local_repo_path(repo_url):
                return self._copy_local_repo(repo_url, dest)

            clone_url = repo_url
            if pat_token:
                clone_url = auth_clone_url(repo_url, pat_token)

            result = subprocess.run(
                ["git", "clone", clone_url, dest],
                capture_output=True, text=True, timeout=120,
                env={**os.environ}
            )
            if result.returncode != 0:
                stderr_safe = redact(result.stderr or "", pat_token or "")
                if pat_token:
                    # Fallback: try anonymous clone (repo may be public; token form may
                    # have failed on edge cases). Keeps public runs resilient.
                    logger.warning("[OrchestratorAgent] Authenticated clone failed, trying anonymous…")
                    result = subprocess.run(
                        ["git", "clone", repo_url, dest],
                        capture_output=True, text=True, timeout=120,
                        env={**os.environ}
                    )
                    if result.returncode != 0:
                        logger.error(f"[OrchestratorAgent] Clone failed:\n{redact(result.stderr or '', pat_token or '')}")
                        return False
                else:
                    logger.error(f"[OrchestratorAgent] Clone failed:\n{stderr_safe}")
                    return False
            items = [i for i in os.listdir(dest) if i != ".git"]
            if len(items) == 1 and os.path.isdir(os.path.join(dest, items[0])):
                inner = os.path.join(dest, items[0])
                for item in os.listdir(inner):
                    shutil.move(os.path.join(inner, item), os.path.join(dest, item))
                shutil.rmtree(inner, ignore_errors=True)
            return True
        except Exception as e:
            logger.error(f"[OrchestratorAgent] Clone exception: {redact(str(e), pat_token or '')}")
            return False

    def _copy_local_repo(self, src_dir: str, dest: str) -> bool:
        """Fixture mode: copy a local directory into dest and make it a git repo."""
        try:
            src_abs = os.path.abspath(src_dir)
            if not os.path.isdir(src_abs):
                logger.error(f"[OrchestratorAgent] Local fixture path not found: {src_abs}")
                return False
            shutil.copytree(src_abs, dest, dirs_exist_ok=True)
            if not os.path.isdir(os.path.join(dest, ".git")):
                subprocess.run(["git", "init"], cwd=dest, capture_output=True)
                env = {**os.environ,
                       "GIT_AUTHOR_NAME": "AI-Fix-Agent", "GIT_AUTHOR_EMAIL": "ai-fix@rift.local",
                       "GIT_COMMITTER_NAME": "AI-Fix-Agent", "GIT_COMMITTER_EMAIL": "ai-fix@rift.local"}
                subprocess.run(["git", "add", "-A"], cwd=dest, capture_output=True)
                subprocess.run(["git", "commit", "-m", "fixture baseline"], cwd=dest,
                               capture_output=True, env=env)
            return True
        except Exception as e:
            logger.error(f"[OrchestratorAgent] Local fixture copy failed: {e}")
            return False

    def _create_branch(self, repo_path: str, branch_name: str) -> str:
        env = {**os.environ, "GIT_AUTHOR_NAME": "AI-Agent", "GIT_AUTHOR_EMAIL": "ai@agent.local",
               "GIT_COMMITTER_NAME": "AI-Agent", "GIT_COMMITTER_EMAIL": "ai@agent.local"}
        try:
            # Capture base commit before checkout
            base_commit = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=repo_path, text=True
            ).strip()
            
            subprocess.run(
                ["git", "checkout", "-b", branch_name],
                cwd=repo_path, capture_output=True, text=True, check=True, env=env
            )
            logger.info(f"[OrchestratorAgent] Branch '{branch_name}' created from {base_commit[:7]}.")
            return base_commit
        except subprocess.CalledProcessError as e:
            logger.warning(f"[OrchestratorAgent] Branch creation warning: {e.stderr}")
            return ""

    def _generate_deployment_dockerfile(self, state: SharedState):
        """Generate a basic Dockerfile based on detected language."""
        dockerfile_content = ""
        
        if state.language == "python":
            dockerfile_content = """FROM python:3.11-slim
WORKDIR /app
COPY requirements*.txt ./
RUN pip install --no-cache-dir -r requirements.txt 2>/dev/null || true
COPY . .
EXPOSE 8000
CMD ["python", "main.py"]
"""
        elif state.language == "node":
            dockerfile_content = """FROM node:20-slim
WORKDIR /app
COPY package*.json ./
RUN npm install --legacy-peer-deps 2>/dev/null || true
COPY . .
EXPOSE 3000
CMD ["npm", "start"]
"""
        elif state.language == "go":
            dockerfile_content = """FROM golang:1.21-alpine
WORKDIR /app
COPY go.* ./
RUN go mod download 2>/dev/null || true
COPY . .
RUN go build -o app .
EXPOSE 8080
CMD ["./app"]
"""
        else:
            # Default to Python
            dockerfile_content = """FROM python:3.11-slim
WORKDIR /app
COPY requirements*.txt ./
RUN pip install --no-cache-dir -r requirements.txt 2>/dev/null || true
COPY . .
EXPOSE 8000
CMD ["python", "main.py"]
"""
        
        dockerfile_path = os.path.join(state.repo_path, "Dockerfile")
        with open(dockerfile_path, "w", encoding="utf-8") as f:
            f.write(dockerfile_content)
        logger.info(f"[OrchestratorAgent] Generated Dockerfile for {state.language}")


    def _build_result(self, state: SharedState) -> dict:
        elapsed = 0.0
        if state.start_time and state.end_time:
            elapsed = state.end_time - state.start_time

        # Build cumulative fixes list (all iterations)
        all_fixes_list = []
        for fix in state.all_fixes_applied:
            if isinstance(fix, FixRecord):
                all_fixes_list.append({
                    "file": fix.file,
                    "bug_type": fix.bug_type,
                    "line": fix.line,
                    "commit_message": fix.commit_message,
                    "explanation": fix.explanation,
                    "status": fix.status,
                    "iteration": fix.iteration,
                })
            elif isinstance(fix, dict):
                all_fixes_list.append(fix)

        # Build iteration history
        iter_history = []
        for snap in state.iteration_history:
            iter_history.append({
                "iteration": snap.iteration,
                "exit_code": snap.exit_code,
                "failure_count": snap.failure_count,
                "fix_count": snap.fix_count,
                "failure_signatures": snap.failure_signatures,
            })

        result = {
            "repository": state.repo_url,
            "branch": state.branch_name,
            "total_failures": state.total_failures,
            "total_fixes": state.cumulative_fixes,
            "iterations_used": state.current_iteration,
            "status": state.final_status,
            "time_taken_seconds": round(elapsed, 2),
            "language": state.language,
            "test_framework": state.test_framework,
            "module_system": state.module_system,
            "fixes": all_fixes_list,                   # cumulative fixes for frontend
            "all_fixes": all_fixes_list,               # alias for clarity
            "iteration_history": iter_history,         # per-iteration breakdown
            "repeated_failures": state.get_repeated_failures(),
            "error": state.error_message,
            "deployment_url": getattr(state, "deployment_url", None),
            "git_push_status": getattr(state, "git_push_status", None),
            # v3 GitHub contract (P4) — repo identity + PR outcome
            "repo_owner": state.repo_owner,
            "repo_name": state.repo_name,
            "repo_private": state.repo_private,
            "default_branch": state.default_branch,
            "pr_url": state.pr_url,
            "pr_number": state.pr_number,
            "pr_state": state.pr_state,
            "pr_title": state.pr_title,
            "pr_status": state.pr_status,
        }

        
        # Save results.json
        try:
             with open("results.json", "w", encoding="utf-8") as f:
                 json.dump(result, f, indent=2)
             logger.info("[OrchestratorAgent] Saved results.json")
        except Exception as e:
             logger.error(f"[OrchestratorAgent] Failed to save results.json: {e}")

        logger.info(f"[OrchestratorAgent] Final result: {json.dumps(result, indent=2)}")
        return result
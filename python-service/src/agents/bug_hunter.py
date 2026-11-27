"""
BugHunterAgent (v3)
───────────────────
Static LLM bug review over the repository's source files — the discovery
mechanism for the "repo has no failing tests (or no tests at all)" case (D1/D2).

Design contract (see PLAN.md):
  - Reviews the whole source tree, CAPPED:  ~25 files / ~200KB total / 20KB per file.
  - Skips vendored/build/test/config dirs and binary-ish files.
  - Output uses the EXACT failure schema the FailureClassifierAgent produces:
        {file, bug_type, line, description, raw_error}
    so FixGeneratorAgent treats both identically.
  - Bug types limited to the pipeline's 8 types.
  - Never returns bugs whose file doesn't exist on disk (LLM hallucination guard).
  - Never flags test files (tests are read-only by policy).
  - Rate limiting handled by the shared LLMClient.
"""
import os
import re
import json
import logging

from src.llm.client import LLMClient
from src.agents.shared_state import SharedState
from src.agents.fix_generator import FixGeneratorAgent  # TEST_FILE_PATTERNS shared

logger = logging.getLogger(__name__)

# ── Selection configuration (D2) ──
MAX_FILES = 25
MAX_TOTAL_BYTES = 200_000
MAX_FILE_BYTES = 20_000
FILES_PER_BATCH = 4
MAX_BUGS = 10

SKIP_DIRS = {
    ".git", "node_modules", ".venv", "venv", "__pycache__",
    "dist", "build", "coverage", ".idea", ".vscode", "target",
    "vendor", "migrations", "docs", "examples", "frontend", "fonts",
    "static", "storage", "uploads", "tmp", "logs",
}

SOURCE_EXTS = {".py", ".js", ".ts", ".jsx", ".tsx", ".mjs", ".go", ".rb", ".java", ".c", ".cpp", ".h", ".cs"}

BUG_TYPES = {
    "DEPENDENCY", "STRUCTURAL", "SYNTAX", "IMPORT",
    "TYPE_ERROR", "LOGIC", "LINTING", "INDENTATION",
}

# Same test-file globs as fix_generator — tests are READ-ONLY by policy
TEST_FILE_PATTERNS = FixGeneratorAgent.TEST_FILE_PATTERNS if False else [
    r'.*\.(test|spec)\.(js|ts|jsx|tsx)$',
    r'__tests__/.*\.(js|ts|jsx|tsx)$',
    r'test_.*\.py$',
    r'.*_test\.py$',
    r'tests?/.*\.py$',
    r'.*_test\.go$',
    r'spec/.*_spec\.rb$',
    r'test/.*_test\.rb$',
]

REVIEW_PROMPT = """
You are a rigorous static bug hunter. You will be shown source files from a repository.
Report ONLY real defects that would break behavior:

  - crash bugs (unsupported method, wrong arity, bad argument types)
  - logic errors (wrong operator, off-by-one, inverted condition, missing return statement)
  - type errors (calling .length() instead of .length, int vs str misuse)
  - import/dependency problems (module not imported, wrong path, missing package)
  - syntax errors actually present in the shown code

Do NOT report style, lint, naming, performance, or hypothetical improvements.
Do NOT report changes that would modify test expectations or add features.
If a file looks correct, report nothing for it.

Repository context:
- Language: {language}
- Module system: {module_system}
- Test framework: {test_framework}

SOURCE FILES:
{files_block}

Respond ONLY with a JSON array (possibly empty). Each item:
{{
  "file": "relative/path/exactly/as/shown/above",
  "bug_type": "one of: DEPENDENCY | STRUCTURAL | SYNTAX | IMPORT | TYPE_ERROR | LOGIC | LINTING | INDENTATION",
  "line": <integer line number in that file>,
  "description": "<what is broken> → Fix: <minimal suggested change>",
  "raw_error": "<the offending code snippet, max 200 chars>"
}}
"""


class BugHunterAgent:
    """LLM-driven static review producing classifier-schema bugs."""

    def __init__(self):
        self.client = LLMClient()
        self._test_file = re.compile("|".join(f"(?:{p})" for p in TEST_FILE_PATTERNS), re.IGNORECASE)

    def _is_test_file(self, rel_path: str) -> bool:
        if not rel_path:
            return False
        return bool(self._test_file.search(rel_path.replace("\\", "/")))

    def run(self, state: SharedState) -> SharedState:
        if not self.client.is_ready():
            logger.warning("[BugHunterAgent] No LLM client available — skipping source review.")
            state.review_bugs = []
            return state

        files = self._select_files(state.repo_path)
        if not files:
            logger.info("[BugHunterAgent] No eligible source files to review.")
            state.review_bugs = []
            return state

        self._log_files(state, files)
        bugs = []
        for batch in self._chunk(files, FILES_PER_BATCH):
            bugs.extend(self._review_batch(state, batch))

        bugs = self._sanitize(state, bugs)
        state.review_bugs = bugs
        logger.info(f"[BugHunterAgent] Review complete: {len(bugs)} actionable bug(s) found "
                    f"across {len(files)} file(s).")
        for f in bugs:
            logger.info(f"  → [{f.get('bug_type')}] {f.get('file', '?')}:{f.get('line', 0)}")
        return state

    # ── file selection ───────────────────────────────────────────────────────

    def _select_files(self, repo_path: str):
        """Prioritized, capped source-file selection.

        Priority: files under src/app/lib first (smaller first), then repo-root sources.
        """
        candidates = []
        for root, dirs, files in os.walk(repo_path):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
            for fname in files:
                ext = os.path.splitext(fname)[1].lower()
                if ext not in SOURCE_EXTS:
                    continue
                full = os.path.join(root, fname)
                rel = os.path.relpath(full, repo_path).replace("\\", "/")
                if self._is_test_file(rel):
                    continue  # tests are read-only by policy
                try:
                    size = os.path.getsize(full)
                except OSError:
                    continue
                if size == 0 or size > MAX_FILE_BYTES:
                    continue
                candidates.append((rel, size))

        # priority score: shallow paths + src-ish dirs first, then size
        def priority(item):
            rel, size = item
            depth = rel.count("/")
            src_bonus = 0 if any(p in rel for p in ("src/", "app/", "lib/")) else 1
            return (src_bonus, depth, size, rel)

        candidates.sort(key=priority)

        chosen, total = [], 0
        for rel, size in candidates:
            if len(chosen) >= MAX_FILES or total + size > MAX_TOTAL_BYTES:
                break
            chosen.append(rel)
            total += size
        logger.info(f"[BugHunterAgent] Selected {len(chosen)} file(s) to review "
                    f"({total/1024:.1f} KB, {len(chosen)} capped at {MAX_FILES}).")
        return chosen

    def _log_files(self, state: SharedState, files):
        self._emit(state, f"Code review scope: {len(files)} file(s) — "
                          f"{', '.join(files[:5])}" + ("…" if len(files) > 5 else ""))

    # ── LLM review ───────────────────────────────────────────────────────────

    def _review_batch(self, state: SharedState, rel_files) -> list:
        files_block = ""
        for rel in rel_files:
            full = os.path.join(state.repo_path, rel)
            try:
                with open(full, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
            except Exception as e:
                logger.warning(f"[BugHunterAgent] Could not read {rel}: {e}")
                continue
            numbered = "\n".join(f"{i + 1}: {line}" for i, line in enumerate(content.splitlines()))
            files_block += f"\n=== FILE: {rel} ===\n{numbered}\n"

        prompt = REVIEW_PROMPT.format(
            language=state.language,
            module_system=state.module_system or "n/a",
            test_framework=state.test_framework,
            files_block=files_block[:120_000],
        )

        result = self.client.generate_json(prompt, default_value=[])
        if not isinstance(result, list):
            return []
        return self._validate_batch(state, result)

    def _validate_batch(self, state: SharedState, items) -> list:
        valid = []
        for it in items:
            if not isinstance(it, dict):
                continue
            rel = (it.get("file") or "").strip().replace("\\", "/")
            if not rel or rel == "unknown":
                continue
            if self._is_test_file(rel):
                continue  # policy: never flag test files
            full = os.path.join(state.repo_path, rel)
            if not os.path.isfile(full):
                continue  # hallucination guard
            bug_type = (it.get("bug_type") or "").strip().upper()
            if bug_type not in BUG_TYPES:
                bug_type = "LOGIC"
            try:
                line = int(it.get("line") or 0)
            except (TypeError, ValueError):
                line = 0
            valid.append({
                "file": rel,
                "bug_type": bug_type,
                "line": line,
                "description": (it.get("description") or "")[:300],
                "raw_error": (it.get("raw_error") or "")[:200],
            })
        return valid

    # ── finalize ─────────────────────────────────────────────────────────────

    def _sanitize(self, state: SharedState, bugs) -> list:
        seen = set()
        unique = []
        for b in bugs:
            key = (b["file"], b["bug_type"], b["line"])
            if key in seen:
                continue
            seen.add(key)
            unique.append(b)
            if len(unique) >= MAX_BUGS:
                break
        return unique

    @staticmethod
    def _chunk(seq, n):
        for i in range(0, len(seq), n):
            yield seq[i:i + n]

    # ── logging bridge (orchestrator injects a callback-style emitter) ──────

    def _emit(self, state: SharedState, message: str):
        # BugHunter gets no orchestrator logger directly; log via logging + state-free.
        # Orchestrator surfaces progress at run() level.
        logger.info(f"[BugHunterAgent] {message}")

"""
P3 verification: BugHunterAgent selection + review + sanitization, plus
orchestrator._merge_bugs. No network — LLMClient is stubbed.
Run from python-service/:  .venv/bin/pytest tests/test_bug_hunter.py -v
"""
import os

import pytest

from src.agents import bug_hunter as bh
from src.agents.bug_hunter import BugHunterAgent, MAX_FILES, MAX_TOTAL_BYTES
from src.agents import orchestrator as orch
from src.agents.shared_state import SharedState


@pytest.fixture
def repo(tmp_path):
    """
    Fixture repo tree:
      src/calc.py        small buggy file
      src/na/util.js     JS impl file (nested)
      tests/test_calc.py test file (must be excluded)
      node_modules/x.js  vendored (excluded)
      dist/a.js          build dir (excluded)
    """
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "na").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "dist").mkdir()

    (tmp_path / "src" / "calc.py").write_text(
        "def double(x):\n    x * 2   # missing return\nprint(2)\n"
    )
    (tmp_path / "src" / "na" / "util.js").write_text(
        "function nameLen(s) {\n  return s.length();  // wrong: string method\n}\nmodule.exports = nameLen;\n"
    )
    (tmp_path / "tests" / "test_calc.py").write_text("def test_x():\n    assert True\n")
    (tmp_path / "node_modules" / "x.js").write_text("console.log('v');")
    (tmp_path / "dist" / "a.js").write_text("console.log('b');")
    return tmp_path


def make_state(repo):
    return SharedState(
        repo_url=str(repo),
        repo_path=str(repo),
        language="python",
        test_framework="pytest",
        module_system="",
        retry_limit=1,
        start_time=0.0,
    )


class FakeLLMClient:
    """Stub for LLMClient: returns pre-baked JSON per generated prompt."""

    def __init__(self, response):
        self.response = response
        self.prompts = []

    def is_ready(self):
        return True

    def generate_json(self, prompt, default_value=None):
        self.prompts.append(prompt)
        return self.response

    def generate_content(self, prompt):
        assert False, "generate_content should not be used by BugHunter"


# ─────────────────────── selection ───────────────────────

def test_select_files_excludes_tests_vendored_build(repo):
    agent = BugHunterAgent()
    files = agent._select_files(str(repo))
    rels = set(files)
    assert "src/calc.py" in rels
    assert os.path.sep.join([]) == ""
    assert any(r.startswith("src/na/") for r in rels)
    assert not any(r.startswith("tests/") for r in rels)
    assert not any(r.startswith("node_modules/") for r in rels)
    assert not any(r.startswith("dist/") for r in rels)


def test_select_files_respects_caps(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    for i in range(MAX_FILES + 10):
        (src / f"f{i}.py").write_text("x = 1\n" * 10)
    files = BugHunterAgent()._select_files(str(tmp_path))
    assert len(files) <= MAX_FILES


def test_select_files_size_cap(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    # one file too big (over MAX_TOTAL_BYTES) is skipped entirely
    big = src / "big.py"
    big.write_bytes(b"x = 1\n" * (MAX_TOTAL_BYTES))
    (src / "small.py").write_text("y = 2\n")
    files = BugHunterAgent()._select_files(str(tmp_path))
    assert "src/big.py" not in files
    assert "src/small.py" in files


# ─────────────────────── is_test_file ───────────────────────

@pytest.mark.parametrize("path,is_test", [
    ("tests/test_a.py", True),
    ("src/test_a.py", True),   # test_*.py basename pattern (same policy as fixer)
    ("src/a.test.js", True),
    ("src/__tests__/a.js", True),
    ("src/impl.py", False),
    ("tests/impl.py", True),  # any .py under tests/ is treated as test (policy)
])
def test_is_test_file(path, is_test):
    assert BugHunterAgent()._is_test_file(path) is is_test


# ─────────────────────── review flow ───────────────────────

def test_run_sets_review_bugs(repo, monkeypatch):
    llm = FakeLLMClient([
        {"file": "src/calc.py", "bug_type": "LOGIC", "line": 2,
         "description": "missing return", "raw_error": "x * 2"},
        {"file": "src/na/util.js", "bug_type": "TYPE_ERROR", "line": 2,
         "description": "length()", "raw_error": "s.length()"},
    ])
    monkeypatch.setattr(bh, "LLMClient", lambda: llm)

    state = make_state(repo)
    out = BugHunterAgent().run(state)
    assert len(out.review_bugs) == 2
    assert out.review_bugs[0]["file"] == "src/calc.py"
    assert len(llm.prompts) == 1  # 2 files → single batch


def test_run_drops_hallucinated_and_test_files(repo, monkeypatch):
    llm = FakeLLMClient([
        {"file": "src/calc.py", "bug_type": "LOGIC", "line": 2, "description": "", "raw_error": ""},
        {"file": "src/ghost.py", "bug_type": "LOGIC", "line": 0, "description": "", "raw_error": ""},
        {"file": "tests/test_calc.py", "bug_type": "LOGIC", "line": 0, "description": "", "raw_error": ""},
        {"bug_type": "LOGIC"},          # no file
        "not a dict",                    # invalid
    ])
    monkeypatch.setattr(bh, "LLMClient", lambda: llm)
    state = make_state(repo)
    out = BugHunterAgent().run(state)
    assert out.review_bugs == [
        {"file": "src/calc.py", "bug_type": "LOGIC", "line": 2,
         "description": "", "raw_error": ""},
    ]


def test_run_normalizes_bad_bug_type(repo, monkeypatch):
    llm = FakeLLMClient([
        {"file": "src/calc.py", "bug_type": "whatever", "line": "not-a-number", "description": "", "raw_error": ""},
    ])
    monkeypatch.setattr(bh, "LLMClient", lambda: llm)
    state = make_state(repo)
    out = BugHunterAgent().run(state)
    assert out.review_bugs[0]["bug_type"] == "LOGIC"
    assert out.review_bugs[0]["line"] == 0


def test_run_cap_ten_bugs(repo, monkeypatch):
    many = [
        {"file": "src/calc.py", "bug_type": "LOGIC", "line": i, "description": "", "raw_error": ""}
        for i in range(20)
    ]
    monkeypatch.setattr(bh, "LLMClient", lambda: FakeLLMClient(many))
    state = make_state(repo)
    out = BugHunterAgent().run(state)
    assert len(out.review_bugs) == 10


def test_run_dedups(repo, monkeypatch):
    dup = [
        {"file": "src/calc.py", "bug_type": "LOGIC", "line": 2, "description": "", "raw_error": ""},
        {"file": "src/calc.py", "bug_type": "LOGIC", "line": 2, "description": "same again", "raw_error": ""},
    ]
    monkeypatch.setattr(bh, "LLMClient", lambda: FakeLLMClient(dup))
    state = make_state(repo)
    out = BugHunterAgent().run(state)
    assert len(out.review_bugs) == 1


def test_run_no_llm_gives_empty(repo, monkeypatch):
    class NotReady:
        def is_ready(self):
            return False

    monkeypatch.setattr(bh, "LLMClient", lambda: NotReady())
    state = make_state(repo)
    out = BugHunterAgent().run(state)
    assert out.review_bugs == []


# ─────────────────────── orchestrator merge ───────────────────────

def test_merge_bugs_dedups_and_preserves_order():
    test_bugs = [{"file": "a.py", "bug_type": "SYNTAX", "line": 3, "description": ""}]
    review = [
        {"file": "a.py", "bug_type": "SYNTAX", "line": 3, "description": "dup"},
        {"file": "b.py", "bug_type": "LOGIC", "line": 1, "description": ""},
        "garbage",
    ]
    merged = orch.OrchestratorAgent._merge_bugs(test_bugs, review)
    assert merged == test_bugs + [{"file": "b.py", "bug_type": "LOGIC", "line": 1, "description": ""}]


def test_apply_stop_reason_partial_vs_failed():
    from src.agents.orchestrator import OrchestratorAgent
    agent = OrchestratorAgent(retry_limit=1)
    st = make_state(repo := os.path.join(os.path.dirname(__file__), "_does_not_matter"))
    st.cumulative_fixes = 2
    agent._apply_stop_reason(st, "OSCILLATING")
    assert st.final_status == "PARTIAL"
    st2 = make_state("/tmp/whatever")
    st2.cumulative_fixes = 0
    agent._apply_stop_reason(st2, "OSCILLATING")
    assert st2.final_status == "FAILED"

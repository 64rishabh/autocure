# Rift_AutoCure (AutoCure) — Project Bible

> **Source of truth for all agents working in this repository.** Read this before making changes.
> Last updated: 2026-10-22. If reality and this doc ever disagree, fix the doc in the same PR.

---

## 1. What This Project Is

**AutoCure** is an **autonomous CI/CD healing agent** built for the **RIFT 2026 Hackathon (AI/ML track)** by team **CosmoNibblers** (repo: `https://github.com/Sumits-Cosmos/Rift_AutoCure`).

One-sentence pitch: *Drop in a buggy GitHub repository. The platform clones it, creates an AI branch, runs its test suite in a sandboxed Docker container, classifies the failures, generates LLM-powered code fixes, commits them with an `[AI-AGENT]` prefix, re-runs tests — and keeps iterating until tests pass or a stop condition is hit. Then it optionally pushes a squashed commit back and even deploys the app as a Docker container.*

There are actually **two products** living in one dashboard:

1. **Healing Agent (primary)** — the multi-agent CI/CD repair pipeline described above (`/healing` page; talks **directly to the Python service**).
2. **API Test Generator (secondary / legacy)** — upload a Swagger/OpenAPI spec → LLM generates API test cases → builds a Postman collection → runs it via **Newman** → analyzes the report (Served via the **Node backend**, which proxies the Python service). This is reachable in code via the `testing` page but is **NOT linked in the navbar** (see §7.3 Known Quirks).

### Core hackathon requirements it satisfies
- Exact branch naming: `<TEAMNAME>_<LEADERNAME>_AI_Fix` (sanitized: spaces → `_`, non-alphanumerics removed, uppercase).
- All fix commits prefixed with `[AI-AGENT]`.
- Multi-agent architecture (6 cooperating agents).
- Sandboxed execution (Docker).
- Structured `results.json` output.
- Autonomous stopping (retry limit / oscillation / no-progress detection).

---

## 2. Architecture Overview

```
React Dashboard (frontend/, port 5173)
    │
    ├── healingService.js ──────► Python FastAPI service (python-service/, port 8000)   ← Healing Agent flow
    │                                  │
    │                                  ├── 6-agent pipeline (clone → analyze → run → classify → fix → monitor)
    │                                  ├── LLM client (Gemini OR OpenRouter via `openai` SDK)
    │                                  └── Docker sandbox (docker build/run --rm of target repo)
    │
    └── api.js ─────────────────► Node.js Backend (backend/, port 5000)                  ← API Testing flow
                                       │
                                       ├── stores collections/reports/summaries as JSON files (storage/)
                                       ├── runs Newman (Postman CLI) on collections
                                       └── proxies to FastAPI:
                                           POST /parse-swagger, /parse-swagger-spec,
                                           POST /generate-tests, /analyze-report
```

Key architectural facts:
- **Frontend talks to BOTH backends directly** (two env vars: `VITE_API_URL` → Node :5000, `VITE_PYTHON_API_URL` → FastAPI :8000). The Node backend is a proxy/orchestrator, not a middleman for the healing flow.
- **No real database anywhere.** Persistence = JSON files on disk (`python-service/jobs.json`, `python-service/results.json`, `backend/storage/**`). `backend/src/db/db.js` is empty.
- **No router in the frontend.** Navigation is in-memory state (`useNavigation` hook), the URL never changes (this is why `DEPLOYMENT.md`'s `http://localhost:5173/healing-agent` isn't a real URL — the homepage links to the healing page).
- **Repo cloning happens on the host of the Python service** (temp dir), not inside Docker.

---

## 3. Repository Layout

```
Rift_AutoCure/
├── bible.md                  # ★ THIS FILE — source of truth
├── README.md                 # Marketing/efective setup doc (hackathon-oriented)
├── DEPLOYMENT.md             # Short deployment runbook
├── docker-compose.yml        # 3-service local orchestration (mounts docker.sock into python-service)
├── render.yaml               # Render.com blueprint (3 free-tier services; USE_DOCKER=false there)
├── start-all.sh              # One-command local launcher (Python :8000 → Node :5000 → Vite :5173)
├── start-all.bat             # Windows equivalent
├── storage/                  # (empty) backend storage root — backend creates collections/ reports/ summaries/ on boot
│
├── backend/                  # Node.js Express API ("api-testing-backend")
│   ├── server.js             # entry: creates storage dirs, boots app on env.PORT (default 5000)
│   ├── Dockerfile            # node:20-slim
│   ├── .env                  # PORT, FASTAPI_URL, STORAGE_DIR
│   ├── config/
│   │   ├── env.js            # reads env vars w/ defaults
│   │   └── paths.js          # resolves storage/{collections,reports,summaries}
│   └── src/
│       ├── app.js            # express app, cors "*"/, json 10mb, GET /health, mounts /api/runs
│       ├── routes/runs.routes.js
│       ├── controllers/runs.controller.js
│       ├── modules/runs/
│       │   ├── runs.service.js     # core logic (generate / store / newman execute / batch)
│       │   └── newman.service.js   # newman runner w/ dynamic timeout, htmlextra+json reports
│       ├── clients/fastapi.client.js # axios instance → env.FASTAPI_URL, 5min timeout
│       ├── db/db.js                # EMPTY (placeholder)
│       ├── middlewares/error.middleware.js  # maps axios/ECONNREFUSED/ENOENT → typed JSON errors
│       └── utils/ (fileStore.js read/write JSON, logger.js console wrapper)
│
├── frontend/                 # React 19 + Vite 7 + Tailwind 4 (dark glassmorphic dashboard)
│   ├── Dockerfile            # builds dist, nginx:1.25-alpine, SPA fallback + /api/ proxy→python:8000
│   ├── .env                  # VITE_API_URL, VITE_PYTHON_API_URL
│   ├── index.html            # Inter font, title "CI/CD Healing Agent | Autocure", /logo.png favicon
│   ├── vite.config.js        # react + tailwindcss plugins only
│   ├── dist/                 # committed pre-built bundle (stale relative to src — rebuild before shipping)
│   └── src/
│       ├── main.jsx, App.jsx # page switch: home | testing | features | docs | healing
│       ├── hooks/useNavigation.js       # in-memory page + back-history stack
│       ├── services/
│       │   ├── api.js             # Node-backend client (generate/update/execute/batch/count/collection)
│       │   ├── healingService.js  # FastAPI client (run-agent/agent-status/agent-logs/agent-jobs)
│       │   └── index.js           # re-exports api.js
│       ├── pages/
│       │   ├── HomePage/          # hero + 5 feature cards + CTA → healing
│       │   ├── HealingAgentPage/  # ★ MAIN FEATURE (≈920 lines; form, polling, terminal, results)
│       │   ├── TestingPage/       # Swagger→testcases→batch Newmann runs (legacy)
│       │   ├── FeaturesPage/      # 6 static capability cards
│       │   └── DocsPage/          # 3 static how-to cards
│       ├── components/
│       │   ├── Navbar/            # glass nav: logo→home | Healing Agent (primary) | Features | Docs
│       │   ├── FileUpload/        # Swagger JSON/YAML drag-less upload zone (TestingPage)
│       │   ├── TestTable/         # test-case table: select/delete/view-payload (TestingPage)
│       │   ├── PayloadModal/      # JSON payload viewer modal (TestingPage)
│       │   ├── TestResults/       # total/passed/failed + failed/passed endpoint tabs (TestingPage)
│       │   └── LoadingSpinner/    # gradient ring
│       └── index.css + styles/scrollbar.css  # design tokens (.glass-card, .btn-primary, .input-dark, .gradient-text, animations)
│
└── python-service/           # ★ FastAPI AI engine — the brain
    ├── Dockerfile            # python:3.11-slim + git; uvicorn src.main:app
    ├── .env / .env.example   # LLM keys etc. (see §8)
    ├── jobs.json             # persisted job store for /run-agent (survives restarts)
    ├── results.json          # LAST run's result dump (orchestrator overwrites it every run)
    ├── verify_env.py         # tiny debug script: prints USE_DOCKER before/after load_dotenv()
    ├── main.py               # placeholder uv bootstrap ("Hello from python-service!") — NOT the server
    ├── pyproject.toml + uv.lock + requirements.txt
    └── src/
        ├── main.py           # ★ FastAPI app — ALL endpoints (see §4.1)
        ├── swagger_parser.py # fetch+parse Swagger URL → {baseUrl, endpoints[]}
        ├── gemini_generator.py # LLM → API testcases JSON (uses llm/client.py singleton)
        ├── postman_builder.py  # testcases → Postman v2.1 collection (auth-first ordering, token capture scripts)
        ├── report_analyzer.py  # Newman report → {total, passed, failed, successEndpoints, failedEndpoints}
        ├── llm/client.py      # ★ unified LLM client (Gemini | OpenRouter), singleton, rate-limit + exp backoff
        └── agents/            # ★ multi-agent healing engine (see §5)
            ├── orchestrator.py      # pipeline controller + clone/branch/push/deploy + results.json
            ├── shared_state.py      # SharedState/FixRecord/IterationSnapshot dataclasses
            ├── repo_analyzer.py     # language/framework/module-system detection
            ├── test_runner.py       # Docker (or local) test execution
            ├── failure_classifier.py# LLM classify w/ regex fallback, priority ordering
            ├── fix_generator.py     # deterministic + LLM fixes, syntax gate, git commit per fix
            └── ci_monitor.py        # stop conditions (pass/oscillation/no-progress/retry-limit)
```

---

## 4. Complete API Reference

### 4.1 Python FastAPI service (`python-service/src/main.py`, port **8000**)

Title: "Cognitest AI CI/CD Healing Agent API". CORS: allow all. Startup runs `src.main:app` via uvicorn.

| Method | Path | Request | Response | Notes |
|---|---|---|---|---|
| GET | `/health` | — | `{status:"ok", service:"python-service"}` | used by start-all.sh, docker healthchecks |
| POST | `/parse-swagger` | `{swaggerUrl}` | `{baseUrl, endpoints:[{method,path,summary}]}` | fetches URL w/ httpx (60s), requires JSON/YAML content-type; only GET/POST/PUT/DELETE/PATCH |
| POST | `/parse-swagger-spec` | `{spec: <raw OpenAPI JSON>}` | `{baseUrl, endpoints}` | file-upload path; resolves baseUrl from `servers[0].url` or `scheme://host+basePath` |
| POST | `/generate-tests` | `{parsed}` | `{testcases:[...], collection:<Postman v2.1>}` | LLM generates testcases (`gemini_generator.py`), then `postman_builder.py` builds collection |
| POST | `/analyze-report` | `{report: <Newman JSON>}` | `{total, passed, failed, successEndpoints[], failedEndpoints[]}` | pure function, no LLM |
| POST | `/run-agent` | `{repo_url, team_name, leader_name, retry_limit?=5, pat_token?}` | `{job_id, message, status:"QUEUED"}` | ★ healing entrypoint. Spawns background task in 4-worker ThreadPoolExecutor; persists to `jobs.json` |
| GET | `/agent-status/{job_id}` | — | `{job_id, status, result, repo_url, team_name, leader_name}` | 404 if unknown job. Frontend polls every 2.5s |
| GET | `/agent-logs/{job_id}?since=<ts>` | — | `{job_id, logs:[{ts, level:"info"|"warn"|"error", message}]}` | incremental log streaming (frontend polls every 1.5s) |
| GET | `/agent-jobs` | — | `[{job_id, status, repo_url, team_name}]` | list all jobs |

Job lifecycle statuses: `QUEUED → RUNNING → PASSED | PARTIAL | FAILED | ERROR` (ERROR = pipeline crash/exception; final statuses set by orchestrator).

**Job store**: in-memory dict hydrated from / written to `python-service/jobs.json` (saves on submit, finish, and crash).

### 4.2 Node.js Express backend (`backend/`, port **5000**)

Routes mounted at `/api/runs` + `GET /health` globally. No auth anywhere; CORS `*`; body limit 10MB.

| Method | Path | Body/Params | Response | Backend behavior |
|---|---|---|---|---|
| GET | `/health` | — | `{status:"ok", service:"backend"}` | — |
| POST | `/api/runs/generate` | `{swaggerUrl}` | `{runId, testcases, message}` | generates uuid runId → FastAPI `/parse-swagger` → FastAPI `/generate-tests` → saves `storage/collections/<runId>.json` |
| POST | `/api/runs/generate-from-spec` | `{spec}` | same | same but via FastAPI `/parse-swagger-spec` |
| POST | `/api/runs/update` | `{runId, collection}` | `{message}` | overwrites stored collection (frontend uses this after user deletes test cases) |
| GET | `/api/runs/:runId` | — | `{runId, collection}` | read stored collection |
| GET | `/api/runs/:runId/count` | — | `{runId, totalTests}` | `collection.item.length` |
| POST | `/api/runs/:runId/execute` | — | `{runId, summary}` | runs whole collection via Newman → FastAPI `/analyze-report` → saves `storage/summaries/<runId>.json` |
| POST | `/api/runs/:runId/execute-batch` | `{batchIndex=0, batchSize=10}` | `{runId, batchIndex, isComplete, summary, progress}` | slices `collection.item`, runs Newman per-batch (batchRunId = `<runId>-batch-<i>`), returns progress metadata |

**Newman run specifics** (`newman.service.js`): reporters `cli+json+htmlextra` (reports land in `storage/reports/<runId>.json|.html`), `baseUrl` pulled from collection variables, dynamic total timeout `max(60s, itemCount×30s)`, per-request 30s, `insecure` (self-signed ok), `suppressExitCode`.

**Error middleware** maps: axios upstream errors → `{error: fastapi detail, source:"fastapi"}`; `ECONNREFUSED` → 503 "Python service is not available..."; `ENOENT` → 404 "run ID may not exist"; else 500 `{source:"backend"}`.

### 4.3 Frontend → backend calls (services)

- `src/services/healingService.js` → FastAPI (`VITE_PYTHON_API_URL`, default `http://localhost:8000`): `startHealingAgent`, `getAgentStatus`, `getAgentLogs(jobId, since)`, `listAgentJobs`.
- `src/services/api.js` → Node backend (`VITE_API_URL`, default `http://localhost:5000`): `generateTestCases`, `generateTestCasesFromSpec`, `updateTestCases`, `executeTests` (5-min AbortController), `getCollection`, `getTestCount`, `executeBatch` (2-min per batch).

---

## 5. The Healing Pipeline (the heart) — `python-service/src/agents/`

### 5.1 Flow (`OrchestratorAgent.run`) — v3 (github-client feature)

```
POST /run-agent {repo_url, team_name, leader_name, retry_limit, pat_token?}
  └─ background task _run_orchestrator → OrchestratorAgent(retry_limit).run(...)
       0. _github_preflight: parse URL (or local-dir "fixture mode"); with a PAT
          validate token (GET /user) + fetch repo metadata (default_branch,
          private, permissions) via GitHubClient BEFORE any heavy work — fail fast.
          GITHUB_API_URL env lets tests point at a local mock API.
       1. _clone_repo: authenticated URL (PAT) w/ anonymous fallback — or
          _copy_local_repo for local paths (copy + git init if not a repo).
       2. git checkout -b <TEAM>_<LEADER>_AI_Fix_<7-char base36 suffix>
          (records base_commit for later squash; unique suffix per run → one branch/PR per run)
       3. RepoAnalyzerAgent.run(state)             → language / test_framework / test_command
                                                     / module_system (esm|cjs) / has_jsx / vitest_globals
       4. Merged bug discovery (D1):
            a. test file check → if tests: TestRunnerAgent.run (initial pass)
               + FailureClassifierAgent.run on failures.
            b. ALWAYS: BugHunterAgent.run → LLM static review of up to
               25 source files (200KB total, 20KB/file; skips tests, vendored,
               build dirs; 4 files/batch) → suspected bugs in classifier schema.
            c. _merge_bugs(classified_failures, review_bugs) → single worklist
               consumed once (D3: one pass → fix all → one PR per run).
       5. HEALING LOOP (effective_limit = retry_limit if tests exist else 1):
            a. rounds ≥2 (test repos only): re-run tests → green = PASSED,
               else classify still-failing tests.
            b. no outstanding bugs → PASSED.
            c. FixGeneratorAgent.run → per-failure fixes (see 5.4), syntax gate.
            d. test repos: CIMonitorAgent → TESTS_PASSED | OSCILLATING |
               NO_PROGRESS | RETRY_LIMIT_REACHED|CONTINUE (→ _apply_stop_reason).
               review-only repos: single round then break.
       6. _finalize (runs whenever ≥1 fix: PASSED or PARTIAL — PR policy D3/D9):
            a. no fixes → "not_attempted: no fixes applied"; no PAT → stays local.
            b. _git_push: squash all AI commits onto base_commit → ONE commit
               (D4), push -f to authenticated github.com URL (failures redacted).
            c. GitHubClient.create_pr → PR against default branch with
               auto-generated markdown body (_pr_body: summary/bugs/fixes/verification).
               422 (PR exists) → reuse existing PR (idempotent, "existing" status).
            d. AUTO_DEPLOY env (default false, D7) gates _deploy_container.
       7. _build_result → dict incl. repo_owner/repo_name/repo_private/
          default_branch/pr_url/pr_number/pr_state/pr_title/pr_status; saved to
          results.json; temp dir cleaned.
```

Final `status` values: `PASSED`, `PARTIAL` (some fixes but stopped early), `FAILED` (nothing fixed / clone failure / preflight failure). `pr_status` values: `created` | `existing` | `failed: <reason>` | `not_attempted: <reason>`. The token NEVER appears in logs, jobs.json, results.json, PR bodies, or git_push_status (`redact()` wraps every token-bearing string; PAT-embedded URLs only built via `auth_github_com_url`).

### 5.2 `SharedState` (`shared_state.py`) — the data bus

Single dataclass threaded through every agent. Important fields:
- Input: `repo_url, team_name, leader_name, retry_limit, pat_token`
- Analysis: `repo_path, branch_name, base_commit, language, test_framework, test_command, module_system, has_jsx, vitest_globals`
- Current iteration: `test_stdout/stderr/exit_code`, `classified_failures`, `fixes_applied`
- Cumulative memory (never reset): `all_fixes_applied: [FixRecord]`, `iteration_history: [IterationSnapshot]`, `failure_fingerprints: {signature: count}`, `files_modified: set`, `cumulative_fixes`, `no_progress_count`
- Per-iteration counters: `current_iteration, total_failures, total_fixes`
- v3 GitHub/PR: `github`: `repo_owner, repo_name, repo_private, default_branch, pat_validated` (set in preflight), `pr_url/pr_number/pr_state/pr_title/pr_status` (set in `_finalize`), `review_bugs: [dict]` (BugHunterAgent output, merged then cleared), `review_complete`
- Docker: `docker_image_built` (skips redundant base-image work conceptually; build still re-run but layer-cached)
- Meta: `final_status` (PENDING|PASSED|FAILED|PARTIAL), `error_message`, `start_time/end_time`, plus dynamic `deployment_url`, `git_push_status`

Helpers: `record_iteration()` (snapshot + dedup'd fingerprint counting), `is_oscillating(threshold=3)`, `get_repeated_failures(threshold=2)`, `last_n_had_no_progress(n=2)`.

`FixRecord` = `{file, bug_type, line, commit_message, explanation, status:"Fixed", iteration}` — shape of what the frontend renders in the fixes table.

### 5.3 Agent responsibilities in detail

**RepoAnalyzerAgent** (`repo_analyzer.py`)
- Language via indicator files (`requirements.txt/pyproject.toml/setup.py/Pipfile`→python, `package.json`→node, `go.mod`→go, `Gemfile`→ruby, `pom.xml/build.gradle`→java); fallback: walks for `.py`/`.js|.ts`; else defaults **python**.
- Framework/command per language table (e.g. pytest `pytest -v --tb=short`; jest `npx jest --ci`; vitest `npx vitest run`; go `go test ./...`). Special handling: parses package.json `scripts.test` (detects broken `echo "Error: no test specified"` placeholders!), prefers vitest/jest/mocha found in deps, confirms vitest in deps when `vite.config.*` present. Python requires "pytest" to appear in requirements.txt.
- Node extras: ESM vs CJS (`"type":"module"`), `.jsx/.tsx` presence, vitest `globals:true` config detection.

**TestRunnerAgent** (`test_runner.py`)
- `USE_DOCKER=false` → runs the test command directly on host (timeout 300s; exit 127 cmd missing, 124 timeout).
- Docker path → temp build context, copies repo, writes `.dockerignore` (git/node_modules/.venv/etc.) + `Dockerfile.cicd` per language (`PYTHON_DOCKERFILE_TEMPLATE` installs requirements + dev files + pip-installs pytest/pytest-cov/httpx; `NODE_DOCKERFILE_TEMPLATE` node:20-slim + npm install; `GO_DOCKERFILE_TEMPLATE`).
- Runs: `docker run --rm --network=none --memory=512m --cpus=1 cicd-healing-base-image`. Network is disabled (untrusted code can't escape/call out).
- All subprocess output decoded UTF-8 with `errors="replace"` (never crashes on weird bytes). Images cleaned (`docker rmi -f`) after every run.

**FailureClassifierAgent** (`failure_classifier.py`)
- LLM-first: a detailed classification prompt (max 5000 chars stdout/stderr each + prior-iteration context + repeated-failure warnings) requesting strict JSON array of `{file, bug_type, line, description, raw_error}`. Bug types: `DEPENDENCY | STRUCTURAL | SYNTAX | IMPORT | TYPE_ERROR | LOGIC | LINTING | INDENTATION`.
- Prompt encodes 2 crucial policies: ignore framework internals (site-packages, node_modules, starlette, uvicorn, etc.), and **implementation-first** (wrong return value failures point at the impl file, not the test file).
- If LLM unavailable/empty → rich regex fallback (`_classify_with_regex`): structural patterns (ESM/CJS, JSX token, vitest globals, TS extension, ERR_REQUIRE_ESM), Node "Cannot find module" mapping to importing file, Jest/Vitest `FAIL` lines, pytest `file::test FAILED` with assertion-block detail extraction (`_extract_pytest_failure_detail`), stack-trace frames (first non-library one), `npm ERR!`, Python `File "x", line N` walking backwards to user code, generic last-resort fallback with first matching source path. Capped at 10, dedup'd by `(file, bug_type, line)`.
- `_trace_test_to_impl`: reads the test file's relative imports (JS `import/require` + Python `from .x import`), resolves on disk, returns impl path. Used to redirect LOGIC/TYPE_ERROR out of test files.

**FixGeneratorAgent** (`fix_generator.py`) — tiered fixing:
1. **DEPENDENCY** (deterministic): extracts missing module (`No module named 'x'` / "Cannot find module"), maps common module→pip names (`cv2→opencv-python`, `PIL→Pillow`, `sklearn→scikit-learn`, `yaml→PyYAML`, `bs4→beautifulsoup4`, `dotenv→python-dotenv`, `jwt→PyJWT`, …) and appends to `requirements.txt` (python) or adds `"*"` dep to `package.json` (node). Skips if already present.
2. **STRUCTURAL** (deterministic): ESM/CJS → sets `type:"module"` or adds jest babel transform; vitest missing globals → injects `test:{globals:true}` into vitest/vite config; JSX → injects `@vitejs/plugin-react`. Anything else falls through to LLM.
3. **LLM fixes**: `FIX_PROMPT` for normal files, `IMPL_FIX_PROMPT` when redirecting test-file failures to the implementation (test file sent READ-ONLY). Both return strict JSON `{fixed_content (whole file), commit_message ([AI-AGENT] ...), explanation}`. Context includes file content (≤8000 chars), test-output snippet, prior fixes for the same file, and a compact repo file tree (≤80 entries).
4. **Syntax gate `_validate_syntax`**: python fixes are `compile()`-checked; node fixes rejected if tiny or if the LLM returned the JSON wrapper itself. Bad fixes are discarded (no write).
5. Every applied fix → `git add <file> && git commit -m <msg>` as author `AI-Agent <ai@agent.local>`.

**CIMonitorAgent** (`ci_monitor.py`)
- Records iteration snapshot, then stop decision (order): tests passed → oscillation (≥3 iters & any signature seen ≥3) → no progress (≥3 iters & last 2 had 0 fixes) → retry limit → continue. Returns `{should_stop, reason, metadata}` consumed by orchestrator for status/error message selection.

### 5.4 Post-run actions (inside orchestrator `_finalize`)

- **Git push** (`_git_push`): with PAT → `git reset --soft <base_commit>` + single squashed commit ("AI Fix: Automated fixes for Team / Leader … Fixes applied: N" as `AI-Fix-Agent <ai-fix@rift.local>` — D4 squash-to-1) + push the branch through `auth_github_com_url(repo_url, PAT)`; without PAT → best-effort `git push -u origin <branch>` with ambient credentials. Status stored as `state.git_push_status`; every exception/status passes through `redact()`.
- **Pull request**: `_finalize` → `GitHubClient.create_pr` against `default_branch`, title `[AI-AGENT] Fix bugs for <team> / <leader>`, auto-generated `._pr_body` markdown (summary, bugs found, fixes table, per-iteration verification log; test-file-must-never-change note). 422 → existing PR reused (`pr_status="existing"`). Runs whenever ≥1 fix, PASSED **or** PARTIAL (D9).
- **Deploy** (`_deploy_container`, only when `AUTO_DEPLOY=true` **and** PASSED — D7): if repo lacks Dockerfile, generates a language-default one (python:3.11-slim CMD python main.py; node:20-slim npm start; golang). Builds `cicd-deploy-<branch.lower()>`, `docker run -d -p <random 9000-9999>:<inner_port 3000|8000> …`. Result URL stored in `deployment_url` (or "Failed: ..." string).

### 5.4a BugHunterAgent (`bug_hunter.py`) — LLM static source review (D1/D2)

- File selection walker: max **25 files / 200KB total / 20KB per file**; dedup `src` listed; skips `SKIP_DIRS` (node_modules, dist/build/bin/vendor/.venv, tests dirs), skips test files (`TEST_FILE_PATTERNS` same policy as fixer), depth ≤6, `src|app|lib` first, alphabetical.
- Review: batches of 4 files, numbered lines, strict JSON schema `{file, bug_type, line, description, raw_error}` (empty response object when no LLM); bug types normalized to the classifier set; `line` coerced to int.
- Guards: file-not-in-selection → dropped (hallucination), test files never flagged, dedup `(file, bug_type, line)`, cap 10 bugs, all-bad JSON → empty list. LLM-not-ready → no-op.

### 5.5 LLM client — `src/llm/client.py`

- **Singleton** (`__new__` based). Provider switch via `LLM_PROVIDER`: `gemini` (default) or `openrouter`/`openai` aliases.
- Gemini: `google-generativeai`, model from `GEMINI_MODEL` (default `gemini-2.5-flash`), free-tier default pace `LLM_MIN_SLEEP=4.0`.
- OpenRouter: `openai` SDK against `https://openrouter.ai/api/v1`, model from `OPENROUTER_MODEL` (fallbacks `LLM_MODEL`/`OPENAI_MODEL`, default `google/gemma-4-31b-it:free`), sends `HTTP-Referer`/`X-Title` headers, default sleep 1.0.
- Placeholder keys (starting with "your"/containing "placeholder") are detected → client not ready → downstream agents gracefully degrade (classifier falls back to regex; fixer skips LLM fixes).
- `generate_content`: 5 retries with exponential backoff (2^n × 5s) on 429/quota errors; per-call pacing via `min_sleep`; prompt truncated to ~120k chars.
- `generate_json`: markdown-fence stripping + `json.loads` w/ default on failure.

---

## 6. Data Contracts (schemas the frontend depends on)

### 6.1 Orchestrator result (returned by `/agent-status/{job_id}` in `result`; also dumped to `python-service/results.json`)

```jsonc
{
  "repository": "...", "branch": "TEAM_LEADER_AI_Fix_<7-char base36 suffix>",   // unique per run
  "total_failures": 0, "total_fixes": 3,      // total_fixes = cumulative across all iterations ⚠️ read README score text
  "iterations_used": 2,
  "status": "PASSED|PARTIAL|FAILED",
  "time_taken_seconds": 12.34,
  "language": "node", "test_framework": "vitest", "module_system": "esm",
  "fixes": [ { "file", "bug_type", "line", "commit_message", "explanation", "status", "iteration" } ],
  "all_fixes": (same array, alias),
  "iteration_history": [ { "iteration", "exit_code", "failure_count", "fix_count", "failure_signatures" } ],
  "repeated_failures": ["src/foo.js:LOGIC"],
  "error": "null | explanation for PARTIAL/FAILED",
  "deployment_url": "http://localhost:9042 | Failed: ...",   // only set when AUTO_DEPLOY=true
  "git_push_status": "Success (Squashed & Pushed) | Success | Failed (...)",
  // ── v3 GitHub contract (frontend PR card) ──
  "repo_owner": "owner | local (fixture mode)",
  "repo_name": "name | fixture (fixture mode)",
  "repo_private": true,
  "default_branch": "main",
  "pr_url": "https://github.com/owner/name/pull/7 | null",
  "pr_number": 7, "pr_state": "open|closed", "pr_title": "[AI-AGENT] Fix bugs for Team / Leader",
  "pr_status": "created | existing | failed: <reason> | not_attempted: <reason>"
}
```

### 6.2 Generated testcase (from `/generate-tests` `testcases` items)

`{name, method, path, expected, description, category, priority, requiresAuth, payloadData (added by postman_builder for display), body?}`

Collection items embed `pm.test('Status <expected>')` assertions; token-capturing scripts (looking for `token | accessToken | access_token | data.token | auth.token` and even `Authorization` header) are injected on login/token endpoints and set the `authToken` collection variable, so protected requests carrying `Authorization: Bearer {{authToken}}` work once auth ran first. Ordering: register(0) → login(1) → other auth(2) → everything else(3).

### 6.3 Report summary (from `/analyze-report`)

`{total, passed, failed, successEndpoints:[{endpoint, status, responseTime}], failedEndpoints:[{endpoint, message}]}`

### 6.4 Frontend score (computed client-side in `HealingAgentPage.jsx`)

`score = 100 + (time<5min ? +10 : 0) − (total_fixes>20 ? (total_fixes−20)×2 : 0)`, floor 0. Displayed as a circular gauge with breakdown (Base/Speed/Commits penalty/Final).

---

## 7. Frontend Deep Dive

### 7.1 Pages

| Page key | File | What it shows / does |
|---|---|---|
| `home` | HomePage.jsx | Hero ("CI/CD Healing Powered by AI Agents"), badge, one CTA → heal page, 5 feature cards. |
| `healing` | HealingAgentPage.jsx | ★ Main product. Form (repo URL, team, leader, PAT optional, retry limit 1–10, live branch preview), runs/polls agent, shows ProgressHeader (iteration bar + shimmer + dots), RunSummaryCard (repo/team/leader/branch/language/framework/failures/fixes/iterations/time + deployment URL card + git push status + **PRCard** v3: pr_url link w/ pr_state chip, pr_status failure/not_attempted line for PAT errors, "no fixes" runs show nothing), ScoreBoard gauge, AgentTerminal (live streamed logs w/ level colors, autoscroll, LIVE badge), FixesTable (file/bug-type/line/commit/status rows, clickable → FixDetailModal with diff-rendered explanation), error banner, reset button. Bug-type chips have per-type colors (DEPENDENCY cyan, STRUCTURAL pink, SYNTAX rose, LOGIC purple, TYPE_ERROR orange, IMPORT blue, LINTING amber, INDENTATION teal). PAT hint (v3): fine-grained PAT needs `Pull requests: Read & write` + `Contents: Read & write` on target repo (classic: `repo` scope). Branch preview shows `TEAM_LEADER_AI_Fix_<suffix>`. |
| `testing` | TestingPage.jsx | Legacy API-tester. Swagger upload (parse JSON client-side, extract baseUrl, editable) or URL → generate (via Node backend) → TestTable (checkbox select, delete, view payload modal) → Run Tests: filters collection by remaining cases, `updateTestCases`, then **batch execution** loop (10/batch) with live progress bar, aggregating results into TestResults card (stats + failed/passed tabs w/ status codes + response times). |
| `features` | FeaturesPage.jsx | Static 6-card grid (classification, autonomous repair, verification, git ops, dashboard, oscillation monitoring). |
| `docs` | DocsPage.jsx | Static 3-card how-to (submitting a repo, retry limit & PAT, monitoring the dashboard). |

### 7.2 Polling behavior (HealingAgentPage)

- On `job_id` (non-terminal status): status poll every **2500ms**; stops on PASSED/PARTIAL/FAILED/ERROR.
- Logs poll every **1500ms** using incremental `since=<last ts>`, appending to terminal; stops once final and logs non-empty.
- `job` state merges form fields for the summary card; `result` set when the backend attaches it.

### 7.3 Known quirks / current issues (verify before "fixing" blindly)

- **Navbar does NOT link the Testing page.** `App.jsx` handles `'testing'`, `TestingPage` works technically, but no nav item or CTA points to it. Either reintroduce a nav link or treat as dead code.
- `frontend/dist/` is a committed stale build — always rebuild (`npm run build`) when shipping; don't trust dist contents when reasoning about the UI.
- Frontend `RunSummaryCard` hardcodes `/5` in "Iterations" display instead of using `form.retry_limit`/`result.iterations_used` context; progress header's elapsed time reads `result?.timestamps` which **the backend never sends** (no timestamps key in result) → elapsed row usually absent.
- `run-agent` request includes `retry_limit` (frontend default 5); `MAX_RETRIES` env var in python `.env` is not read by the pipeline (only payload's retry_limit matters). `GITHUB_TOKEN` env is not currently used by the push code (PAT via request body is the used pathway; ambient git credentials and URL-embedded auth are the fallbacks).
- `backend/src/db/db.js` is empty — no DB layer exists at all; storage is file-based JSON in `backend/storage/`.
- README claims a "Score: Base 100 / Speed Bonus / Efficiency Penalty / Final Score" — matches the frontend calc in §6.4 but is not produced by the backend.
- `python-service/README.md` is empty; `python-service/main.py` is a uv stub, not the server (server is `src/main.py`).
- Swagger spec URL flow only supports JSON (swagger_parser errors on non-JSON content types); YAML is only meaningful for the file-upload path (and even there, `parse-swagger-spec` expects already-parsed JSON — the frontend parses only `.json` uploads; YAML uploads will fail client-side). `/parse-swagger-spec` also doesn't filter out non-HTTP keys in `paths` (items like `parameters` iterate as "methods" but are filtered client usage is unhandled — minor).
- `test_runner` local mode assumes deps are already installed; Docker mode is the reliable path.
- `orchestrator._run_orchestrator` passes `pat_token` through, but `RunAgentRequest.pat_token` is optional — no PAT → push falls back to system credentials which usually fail on fresh clones → `git_push_status` shows the failure but run still completes.
- Duplicate key `repeated_failures` set twice in `_build_result` (cosmetic).
- `_deploy_container` assumes inner ports (node→3000, python→8000); if the target app uses neither, the deployed URL won't serve the app.
- Docker sandbox `--network=none` means tests that need network (API tests, DB) always fail inside the sandbox — by design (untrusted repos), but a documentation-worthy limitation.

---

## 8. Configuration & Environment

### 8.1 python-service/.env (backend .env.example mirrors it)

| Var | Meaning | Default / Note |
|---|---|---|
| `LLM_PROVIDER` | `gemini` or `openrouter` | gemini |
| `GEMINI_API_KEY` | Google AI Studio key | required if provider=gemini |
| `GEMINI_MODEL` | Gemini model | `gemini-2.5-flash` |
| `OPENROUTER_API_KEY` | openrouter.ai key | required if provider=openrouter |
| `OPENROUTER_MODEL` | model id (prefer `:free` models) | `google/gemma-4-31b-it:free` |
| `OPENROUTER_SITE_URL` / `OPENROUTER_APP_NAME` | OpenRouter attribution headers | `http://localhost:8000` / `Rift_AutoCure` |
| `GITHUB_TOKEN` | declared for GitHub ops | **not wired into push logic (see §7.3)** |
| `GITHUB_API_URL` | GitHub REST base | `https://api.github.com`; tests/demo override to a local mock |
| `AUTO_DEPLOY` | post-PASSED container deploy | `false` (demo opt-in), v3 gates `_deploy_container` |
| `USE_DOCKER` | `true` → Docker sandbox; `false` → host execution | true (must be `false` on Render where no docker.sock) |
| `MAX_RETRIES` | declared default retry limit | not read by code (request `retry_limit` wins) |
| `LLM_MIN_SLEEP` | rate-limit pacing seconds | 4.0 gemini / 1.0 openrouter |

⚠️ **Keys in `.env` may be expired/outdated** (hackathon-era). Placeholder detection exists so the system degrades rather than crashes, but healing quality depends entirely on a valid key. Check this first whenever "the agent doesn't fix anything".

### 8.2 backend/.env

`PORT` (5000), `FASTAPI_URL` (http://localhost:8000; docker-compose uses `http://python-service:8000`), `STORAGE_DIR` (./storage).

### 8.3 frontend/.env

`VITE_API_URL` (http://localhost:5000), `VITE_PYTHON_API_URL` (http://localhost:8000).

---

## 9. Running Everything

### Local (manual)
```bash
# 1) Python service
cd python-service && python -m venv .venv && source .venv/bin/activate
uv add -r requirements.txt        # or: pip install -r requirements.txt
uvicorn src.main:app --reload --port 8000

# 2) Node backend
cd backend && npm install && node server.js   # :5000

# 3) Frontend
cd frontend && npm install --legacy-peer-deps && npm run dev  # :5173
```
Requires Docker running for the healing sandbox (`USE_DOCKER=true`). `git` required in PATH.

### One command
`./start-all.sh` (Linux/macOS/WSL) or `start-all.bat` (Windows) — preflights node/python/uv/docker + checks for placeholder API keys in `.env`, starts all three, health-checks `/health` on 8000/5000, cleanup on Ctrl+C.

### Docker Compose
`docker-compose.yml` → services `python-service` (:8000, mounts `/var/run/docker.sock` so sandbox builds work), `backend` (:5000, FASTAPI_URL=python-service:8000), `frontend` (:80→host 5173, nginx SPA + `/api/` proxy). Network `cognitest-net` (container names start with `cognitest-`).

### Render (free tier) — `render.yaml`
Blueprint deploys all three. Generic notes: `USE_DOCKER=false` (no docker.sock on Render → local test execution path), set `FASTAPI_URL`, `VITE_API_URL`, `VITE_PYTHON_API_URL` after first deploys (marked `sync: false`), frontend is a static site w/ SPA rewrite.

### To exercise the main flow without UI sub-details
`DEPLOYMENT.md`'s intended demo payload: repo URL of a buggy repo, Team `RIFT ORGANISERS`, Leader `Saiyam Kumar` → branch `RIFT_ORGANISERS_SAIYAM_KUMAR_AI_Fix`.

---

## 10. Tech Stack Summary

- **Frontend**: React 19, Vite 7, Tailwind 4, lucide-react icons, Inter font; custom glassmorphic dark design system in `index.css` (`.glass-card`, `.btn-primary`, `.input-dark`, `.gradient-text`, orb animations); ESLint 9 config present.
- **Backend (Node)**: Express 4, axios (5-min timeout client), newman 6 + newman-reporter-htmlextra, uuid, dotenv, cors. ESM (`"type":"module"`), Node 20.
- **AI Engine (Python)**: FastAPI 0.115, pydantic 2.7, uvicorn, httpx, python-dotenv, google-generativeai 0.7.2, openai SDK ≥1.50 (OpenRouter path), gitpython (in requirements though core code uses raw `subprocess` git), pytest/pytest-cov present in env. Python 3.11.
- **Infra**: Docker (sandbox + deployment images), GitHub (clone/push), docker.sock mount for compose, Render blueprint, nginx for frontend prod.

---

## 11. Glossary (shared vocabulary)

- **Healing / curing** — the autonomous detect→classify→fix→verify loop.
- **Iteration** — one full test-run + classify + fix cycle inside the retry loop.
- **Fingerprint / signature** — `<file>:<bug_type>` string used to detect repeated (oscillating) failures across iterations.
- **Oscillation** — agent flip-flopping: a failure signature re-occurring ≥3 iterations.
- **No_progress** — 2 consecutive iterations with 0 fixes applied.
- **Impl-first** — the policy that failing expected-value tests are bugs in the implementation file, never in test files (enforced in both classifier prompts and fix redirection).
- **runId** — Node-backend artifacts key (uuid, one per generated collection); **job_id** — FastAPI healing-run key (uuid).
- **Batch** — chunk (default 10) of collection requests run separately on the Testing page.

---

*Maintainers: when behavior changes, update §4/§5/§6 and re-verify §7.3 quirks list. Agents should treat this file as the entry point and read the referenced source files for fine detail.*

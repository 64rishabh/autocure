@echo off
REM ─────────────────────────────────────────────────────────────────
REM  Rift_AutoCure — One-command launcher (Windows)
REM  Starts all 3 services: Python (8000) -> Backend (5000) -> Frontend (5173)
REM ─────────────────────────────────────────────────────────────────
echo ========================================
echo    Rift_AutoCure - Starting All Services
echo ========================================
echo.

:: Pre-flight checks
python --version >nul 2>&1
if %errorlevel% neq 0 (
    echo ERROR: Python is not installed or not in PATH
    pause
    exit /b 1
)
node --version >nul 2>&1
if %errorlevel% neq 0 (
    echo ERROR: Node.js is not installed or not in PATH
    pause
    exit /b 1
)

:: Warn if LLM API key is still placeholder (checks active provider)
findstr /C:"LLM_PROVIDER=openrouter" python-service\.env >nul 2>&1
if %errorlevel% equ 0 (
    findstr /C:"your_openrouter_key_here" python-service\.env >nul 2>&1
    if %errorlevel% equ 0 (
        echo WARNING: OPENROUTER_API_KEY is still placeholder in python-service\.env
        echo Get your free key from https://openrouter.ai/keys
        echo Set OPENROUTER_API_KEY + OPENROUTER_MODEL in python-service\.env
        echo.
    )
) else (
    findstr /C:"your_gemini_api_key_here" python-service\.env >nul 2>&1
    if %errorlevel% equ 0 (
        echo WARNING: GEMINI_API_KEY is still placeholder in python-service\.env
        echo Get your key from https://aistudio.google.com/app/apikey
        echo Or switch to OpenRouter: set LLM_PROVIDER=openrouter
        echo.
    )
)

echo Starting Python Service (FastAPI) on port 8000...
start "Python Service" cmd /k "cd python-service && uv sync 2>nul || pip install -r requirements.txt && uv run uvicorn src.main:app --host 0.0.0.0 --port 8000 --reload 2>nul || uvicorn src.main:app --host 0.0.0.0 --port 8000 --reload"

timeout /t 6 /nobreak >nul

echo Starting Backend (Node.js) on port 5000...
start "Backend" cmd /k "cd backend && npm install --silent && node server.js"

timeout /t 3 /nobreak >nul

echo Starting Frontend (Vite) on port 5173...
start "Frontend" cmd /k "cd frontend && npm install --legacy-peer-deps --silent && npm run dev -- --host 0.0.0.0 --port 5173"

echo.
echo ========================================
echo    All services are starting...
echo ========================================
echo.
echo    Frontend:       http://localhost:5173
echo    Backend:        http://localhost:5000  (/health)
echo    Python Service: http://localhost:8000  (/health)
echo.
echo Press any key to exit this window (services keep running in their own windows)...
pause >nul

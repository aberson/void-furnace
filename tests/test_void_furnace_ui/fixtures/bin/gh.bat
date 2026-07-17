@echo off
REM Canned-JSON fake `gh` for the smoke test on Windows.
REM Recognises:
REM   gh issue list ...   -> one open issue
REM   gh pr list ...      -> empty list
REM Anything else exits 0 with empty stdout.
setlocal
if "%1"=="issue" (
    if "%2"=="list" (
        echo [{"number":99,"title":"Smoke test issue","labels":[{"name":"factory:in-progress"}],"createdAt":"2026-05-15T00:00:00Z","updatedAt":"2026-05-15T00:00:00Z","state":"OPEN"}]
        exit /b 0
    )
)
if "%1"=="pr" (
    if "%2"=="list" (
        echo []
        exit /b 0
    )
)
echo []
exit /b 0

@echo off
REM Windows shim for the fake ollama fixture used by run_role_local tests.
REM Forwards all args to fake_ollama.py via the running test's python.
REM %~dp0 expands to the directory of this .bat (with trailing backslash).
python "%~dp0fake_ollama.py" %*
exit /b %ERRORLEVEL%

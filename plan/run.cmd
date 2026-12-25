:; # One file for every shell: sh reads the lines that start like this one, Windows' cmd reads the others.
:; for py in python3 python "py -3"; do if $py -c "import sys; sys.exit(sys.version_info < (3, 9))" </dev/null >/dev/null 2>&1; then MASTER_PLAN_PY="$py"; export MASTER_PLAN_PY; $py "${CLAUDE_PLUGIN_ROOT:-$PLUGIN_ROOT}/plan/hook.py"; exit $?; fi; done
:; echo "Master Plan does not run: no Python 3.9 or newer was found, so messages are NOT recorded." >&2; exit 1
@echo off
python3 -c "import sys; sys.exit(sys.version_info < (3, 9))" <nul >nul 2>nul
if not errorlevel 1 set "MASTER_PLAN_PY=python3" & python3 "%~dp0hook.py" & exit /b
python -c "import sys; sys.exit(sys.version_info < (3, 9))" <nul >nul 2>nul
if not errorlevel 1 set "MASTER_PLAN_PY=python" & python "%~dp0hook.py" & exit /b
py -3 -c "import sys; sys.exit(sys.version_info < (3, 9))" <nul >nul 2>nul
if not errorlevel 1 set "MASTER_PLAN_PY=py -3" & py -3 "%~dp0hook.py" & exit /b
echo Master Plan does not run: no Python 3.9 or newer was found, so messages are NOT recorded. 1>&2
exit /b 1

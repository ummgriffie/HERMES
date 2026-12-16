@echo off
setlocal
REM HERMES1 chart launcher. Args: symbol, account, heartbeat, stop, status, terminal exe.
REM Does not log into an account. The engine attaches to the terminal that is already open.
set "HERMES1_LOCAL=1"
set "HERMES1_SYMBOL=%~1"
set "HERMES1_ACCOUNT=%~2"
set "HERMES1_HEARTBEAT=%~3"
set "HERMES1_STOP_FILE=%~4"
set "HERMES1_STATUS=%~5"
set "HERMES1_TERMINAL=%~6"
cd /d "%~dp0.."
where py >nul 2>&1 && py -3 "%~dp0..\hermes1.py" --symbol "%HERMES1_SYMBOL%" --account "%HERMES1_ACCOUNT%" --heartbeat "%HERMES1_HEARTBEAT%" --stop "%HERMES1_STOP_FILE%" --status "%HERMES1_STATUS%" --terminal "%HERMES1_TERMINAL%" && exit /b 0
where python >nul 2>&1 && python "%~dp0..\hermes1.py" --symbol "%HERMES1_SYMBOL%" --account "%HERMES1_ACCOUNT%" --heartbeat "%HERMES1_HEARTBEAT%" --stop "%HERMES1_STOP_FILE%" --status "%HERMES1_STATUS%" --terminal "%HERMES1_TERMINAL%" && exit /b 0
echo HERMES1 could not find Python. Install Python, then attach the EA again.>> "%HERMES1_STATUS%"
exit /b 1

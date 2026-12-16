@echo off
REM Start the feed and the bot with no console window.
cd /d "%~dp0"
where py >nul 2>&1 && start "" /b py -3 start_outside.py && exit /b 0
where python >nul 2>&1 && start "" /b python start_outside.py && exit /b 0
echo Python was not found. Install Python 3.12, then run this again.
exit /b 1

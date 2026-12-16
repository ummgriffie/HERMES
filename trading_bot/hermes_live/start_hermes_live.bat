@echo off
REM Open the dashboard feed with no console window.
cd /d "%~dp0"
start "" /b wscript //B //Nologo "%~dp0launch_feed_hidden.vbs"
exit /b 0

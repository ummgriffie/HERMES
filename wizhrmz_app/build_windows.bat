@echo off
REM Builds dist\WizHrmz.exe from this folder. Needs Python 3.10+ on Windows.
cd /d "%~dp0"
py -3 -m pip install --quiet pyinstaller pywebview || exit /b 1
py -3 -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name WizHrmz ^
  --icon wizhrmz.ico ^
  --add-data "wizhrmz_app.html;." ^
  --add-data "logo.svg;." ^
  --add-data "wizhrmz.ico;." ^
  wizhrmz_app.py || exit /b 1
echo Built %~dp0dist\WizHrmz.exe

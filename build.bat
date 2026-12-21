@echo off
rem ------------------------------------------------------------------
rem  Builds Morse Station into a single portable MorseStation.exe
rem    1. Creates a clean Python environment in build-env\
rem    2. Bundles morse_station.py and the morsestation folder with PyInstaller into dist\MorseStation.exe
rem  Needs: Python 3 for Windows
rem ------------------------------------------------------------------
setlocal
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo Python was not found. Install it from python.org and tick "Add python.exe to PATH".
    goto fail
)

echo.
echo === [1/2] Setting up build environment ===
if not exist "build-env\Scripts\python.exe" (
    python -m venv build-env
    if errorlevel 1 goto fail
)
"build-env\Scripts\python.exe" -m pip install --upgrade pip --quiet
"build-env\Scripts\python.exe" -m pip install --quiet -r requirements.txt pyinstaller
if errorlevel 1 goto fail

echo.
echo === [2/2] Bundling with PyInstaller ===
"build-env\Scripts\python.exe" -m PyInstaller --noconfirm --clean --onefile --windowed --name MorseStation ^
    --add-data "morsestation\web\page;morsestation\web\page" morse_station.py
if errorlevel 1 goto fail

echo.
echo === Done ===
echo Program: %CD%\dist\MorseStation.exe
goto end

:fail
echo.
echo *** Build failed. See the messages above. ***
pause
exit /b 1

:end
pause

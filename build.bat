@echo off
rem Builds dist\PS5 Library Scanner.exe and the installer installer\PS5LibraryScanner-Setup.exe.
cd /d "%~dp0"
python -m pip install --quiet --upgrade -r requirements.txt pyinstaller || exit /b 1
for /f %%v in ('python ps5_scanner.py --version') do set "APP_VERSION=%%v"
if not defined APP_VERSION (
  echo Couldn't read APP_VERSION from ps5_scanner.py
  exit /b 1
)
python ps5_scanner.py --make-icon app.ico || exit /b 1
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name "PS5 Library Scanner" --icon app.ico --collect-submodules py7zr ps5_scanner.py || exit /b 1

set "ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=%ProgramFiles%\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" (
  echo Inno Setup 6 not found - install it with: winget install JRSoftware.InnoSetup
  exit /b 1
)
"%ISCC%" /Q /DAppVersion=%APP_VERSION% installer.iss || exit /b 1
echo.
echo Built v%APP_VERSION%: %~dp0installer\PS5LibraryScanner-Setup.exe

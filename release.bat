@echo off
rem Publishes a new version that installed copies will pick up automatically.
rem   1. Bump APP_VERSION in ps5_scanner.py
rem   2. release.bat "What changed in this version"
cd /d "%~dp0"
if "%~1"=="" (
  echo Usage: release.bat "Release notes"
  exit /b 1
)
call build.bat || exit /b 1
for /f %%v in ('python ps5_scanner.py --version') do set "APP_VERSION=%%v"
git add -A && git commit -m "Release v%APP_VERSION%" && git push || exit /b 1
gh release create "v%APP_VERSION%" "installer\PS5LibraryScanner-Setup.exe" --title "v%APP_VERSION%" --notes "%~1" || exit /b 1
echo.
echo Released v%APP_VERSION% - installed apps will offer it on their next start.

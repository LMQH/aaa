@echo off
setlocal
rem aaa Windows CMD uninstaller wrapper. The real uninstaller logic lives in uninstall.ps1.
rem Usage: uninstall.cmd [-Yes]

set "PS1=%~dp0uninstall.ps1"
if exist "%PS1%" goto run

set "PS1=%TEMP%\aaa-uninstall-%RANDOM%-%RANDOM%.ps1"
set "AAA_UNINSTALL_PS1=%PS1%"
echo Downloading uninstall.ps1 ...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ProgressPreference='SilentlyContinue'; Invoke-WebRequest -UseBasicParsing -Uri 'https://github.com/LMQH/aaa/releases/latest/download/uninstall.ps1' -OutFile $env:AAA_UNINSTALL_PS1"
if errorlevel 1 (
    echo Failed to download uninstall.ps1. Check network or proxy settings.
    exit /b 1
)

:run
powershell -NoProfile -ExecutionPolicy Bypass -File "%PS1%" %*
set "CODE=%ERRORLEVEL%"
if not "%~dp0uninstall.ps1"=="%PS1%" (
    if exist "%PS1%" del /q "%PS1%" >nul 2>nul
)
exit /b %CODE%

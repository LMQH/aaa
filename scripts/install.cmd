@echo off
setlocal
rem aaa Windows CMD installer wrapper. The real installer logic lives in install.ps1.
rem Usage: install.cmd [-Version vX.Y.Z] [-Wheel path] [-Mirror cn^|tuna^|aliyun] [-IndexUrl URL]

set "PS1=%~dp0install.ps1"
if exist "%PS1%" goto run

set "PS1=%TEMP%\aaa-install-%RANDOM%-%RANDOM%.ps1"
set "AAA_INSTALL_PS1=%PS1%"
echo Downloading install.ps1 ...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ProgressPreference='SilentlyContinue'; Invoke-WebRequest -UseBasicParsing -Uri 'https://github.com/LMQH/aaa/releases/latest/download/install.ps1' -OutFile $env:AAA_INSTALL_PS1"
if errorlevel 1 (
    echo Failed to download install.ps1. Check network or proxy settings.
    exit /b 1
)

:run
powershell -NoProfile -ExecutionPolicy Bypass -File "%PS1%" %*
set "CODE=%ERRORLEVEL%"
if not "%~dp0install.ps1"=="%PS1%" (
    if exist "%PS1%" del /q "%PS1%" >nul 2>nul
)
exit /b %CODE%

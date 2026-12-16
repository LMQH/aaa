@echo off
rem aaa dev entry: run repository source without building a wheel.
rem Usage: run from any directory, or call it from a wrapper in PATH; the workspace is the current directory.
setlocal
for %%I in ("%~dp0..") do set "ROOT=%%~fI"
set "PY=%ROOT%\.venv\Scripts\python.exe"
if defined AAA_PYTHON set "PY=%AAA_PYTHON%"
if exist "%PY%" goto run
echo Missing "%PY%". Run "uv sync --frozen --extra embedding" in "%ROOT%" first. 1>&2
exit /b 2
:run
set "PYTHONPATH=%ROOT%\src"
"%PY%" -m aaa %*
exit /b %ERRORLEVEL%

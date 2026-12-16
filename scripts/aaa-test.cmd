@echo off
rem aaa test entry: offline unit tests by default; pass "e2e ..." to append real-channel e2e.
setlocal
for %%I in ("%~dp0..") do set "ROOT=%%~fI"
pushd "%ROOT%" || exit /b 1
set "PY=%PYTHON%"
if not defined PY set "PY=.venv\Scripts\python.exe"
if exist "%PY%" goto run
echo Missing "%PY%". Run "uv sync --frozen --extra embedding" in "%ROOT%" first. 1>&2
popd
exit /b 2
:run
set "PYTHONPATH=src;tests"
set "TZ=UTC"
set "LC_ALL=C"
set "LANG=C"
set "ALL_PROXY="
set "all_proxy="
set "HTTP_PROXY="
set "http_proxy="
set "HTTPS_PROXY="
set "https_proxy="
"%PY%" -W error::ResourceWarning -m unittest discover -s tests -p "test_*.py"
set "CODE=%ERRORLEVEL%"
if not "%CODE%"=="0" goto finish
if "%~1"=="" goto finish
if /I not "%~1"=="e2e" goto finish
shift
set "E2EARGS="
:collect
if "%~1"=="" goto rune2e
set "E2EARGS=%E2EARGS% %1"
shift
goto collect
:rune2e
"%PY%" tests\e2e.py %E2EARGS%
set "CODE=%ERRORLEVEL%"
:finish
popd
exit /b %CODE%

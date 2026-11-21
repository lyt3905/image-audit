@echo off
setlocal
call "%~dp0..\run.cmd" scheduled-audit --run-now --config-dir "%~dp0..\local\shops\4" --data-root "%~dp0..\data\shops\4" %*
exit /b %errorlevel%

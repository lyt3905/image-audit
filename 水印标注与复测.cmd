@echo off
call "%~dp0run.cmd" watermark-library review
if errorlevel 1 pause

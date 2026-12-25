@echo off
title Video Scanner
where py >nul 2>nul
if errorlevel 1 (python "%~dp0launch.py") else (py -3 "%~dp0launch.py")
rem launch.py returns 1 after showing its own message. Other codes mean Python did not run.
if %errorlevel% leq 1 if %errorlevel% geq 0 exit /b %errorlevel%
echo.
echo Python 3.10 or newer is needed. Get it from https://www.python.org/downloads/
pause
exit /b 1

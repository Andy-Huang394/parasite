@echo off
setlocal
title parasite
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
cd /d "%~dp0"
python -B "%~dp0launcher.py" %*
endlocal

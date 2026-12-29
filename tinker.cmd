@echo off
python -I "%~dp0scripts\tinker.py" %*
exit /b %errorlevel%

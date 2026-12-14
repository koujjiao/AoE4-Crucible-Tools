@echo off
chcp 65001 >nul
cd /d "%~dp0"
python -X utf8 talent_loop.py --rounds 1 %*
pause

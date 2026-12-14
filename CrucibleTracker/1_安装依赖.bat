@echo off
chcp 65001 >nul
cd /d "%~dp0"
python -m pip install -r requirements.txt
if not errorlevel 1 python -X utf8 -c "import vision; vision.OCR(); print('OK')"
pause

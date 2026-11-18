@echo off
cd /d "%~dp0"
if not exist .venv (
  python -m venv .venv
  .venv\Scripts\python -m pip install -r requirements.txt
)
if not exist .env copy .env.example .env >nul && echo Pon tu GEMINI_API_KEY en el archivo .env && notepad .env
.venv\Scripts\python app.py
pause

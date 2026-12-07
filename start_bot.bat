@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] No se encontro el entorno virtual .venv. Ejecuta primero setup.ps1
    pause
    exit /b 1
)

if not exist ".env" (
    copy ".env.example" ".env" >nul
    echo Se ha creado el archivo .env. Pega tu TELEGRAM_BOT_TOKEN y guardalo.
    notepad ".env"
)

echo Iniciando Antigravity Telegram Bot...
".venv\Scripts\python.exe" -X utf8 -m src.main
if %ERRORLEVEL% neq 0 (
    echo.
    echo El bot se detuvo con codigo %ERRORLEVEL%. Revisa la configuracion en .env
    pause
)

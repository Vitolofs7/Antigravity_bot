$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "Creando entorno virtual .venv..." -ForegroundColor Cyan
    python -m venv .venv
}

Write-Host "Instalando dependencias..." -ForegroundColor Cyan
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "Se ha creado el archivo .env a partir de .env.example." -ForegroundColor Green
    Write-Host "Edita .env y pega tu TELEGRAM_BOT_TOKEN de @BotFather." -ForegroundColor Yellow
} else {
    Write-Host "Archivo .env detectado." -ForegroundColor Green
}

Write-Host "`nInstalación completada. Ejecuta .\start_bot.bat para arrancar el bot." -ForegroundColor Green

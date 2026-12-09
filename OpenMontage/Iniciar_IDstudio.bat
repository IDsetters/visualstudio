@echo off
title IDstudio - Creative Engine
cd /d "E:\IDstudio\OpenMontage"
rem ============================================================================
rem IDstudio - launcher do servidor de curadoria (1001 Aesthetics)
rem  - Usa SEMPRE o Python do .venv (o python global nao tem as dependencias).
rem  - Nao mata outros processos Python (Ollama, IDE, jobs): libera so a porta.
rem  - So abre o navegador quando o /health do servidor responde de verdade.
rem  - Se o servidor nao subir, mostra o log em vez de abrir pagina morta.
rem ============================================================================
set "IDSTUDIO_PORT=8080"
set "IDSTUDIO_URL=http://127.0.0.1:%IDSTUDIO_PORT%"
set "IDSTUDIO_AUTO_OPEN_BROWSER=false"
set "LOG=%~dp0idstudio_server.log"
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"


for /f "tokens=5" %%P in ('netstat -aon ^| findstr /r /c:"TCP.*:%IDSTUDIO_PORT% .*LISTENING"') do taskkill /F /PID %%P >nul 2>&1
start "IDstudio Server" /min cmd /c ""%PY%" -m uvicorn pipeline_imagens:app --host 127.0.0.1 --port %IDSTUDIO_PORT% > "%LOG%" 2>&1"

set "SERVER_ONLINE="
for /l %%I in (1,1,45) do (
    if not defined SERVER_ONLINE (
        powershell -NoProfile -Command "try { $r = Invoke-WebRequest -UseBasicParsing -Uri '%IDSTUDIO_URL%/health' -TimeoutSec 2; if ($r.StatusCode -eq 200) { exit 0 } else { exit 1 } } catch { exit 1 }" >nul 2>&1
        if not errorlevel 1 set "SERVER_ONLINE=1"
        if not defined SERVER_ONLINE timeout /t 1 /nobreak >nul
    )
)
if not defined SERVER_ONLINE (
    echo [ERRO] O servidor nao respondeu em 45 segundos. Abrindo o log...
    start "" notepad "%LOG%"
    pause
    exit /b 1
)
echo [IDstudio] Servidor online. Abrindo a interface...

set "CHROME_PATH=C:\Program Files\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME_PATH%" set "CHROME_PATH=C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"

if exist "%CHROME_PATH%" (
    start "" "%CHROME_PATH%" --app=http://127.0.0.1:8080 --window-size=1440,920
) else (
    start "" msedge --app=http://127.0.0.1:8080 --window-size=1440,920
)
exit

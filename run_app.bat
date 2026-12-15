@echo off
setlocal
title Insta Manager (@botan_gra_sam)
cd /d "%~dp0"
echo ========================================================
echo   Insta Manager - Tabletop Social Publisher
echo ========================================================
echo.
echo Wybierz tryb uruchomienia:
echo   [1] Lokalnie (bez publicznego tunelu)
echo   [2] Cloudflare Quick Tunnel (tymczasowy HTTPS)
echo   [3] Ngrok (tymczasowy lub zarezerwowany adres)
echo.
choice /c 123 /n /m "Tryb [1-3]: "
if errorlevel 3 goto :ngrok
if errorlevel 2 goto :cloudflare
goto :local

:select_python
set "PYTHON=%~dp0.venv\Scripts\python.exe"
if exist "%PYTHON%" exit /b 0
set "PYTHON=D:\MatrixDiffusion\Assets\Python\cpython-3.12.11-windows-x86_64-none\python.exe"
if exist "%PYTHON%" exit /b 0
echo [ERROR] Python 3.12 executable not found!
echo Please make sure .venv or Python 3.12 is installed.
exit /b 1

:local
call :select_python
if errorlevel 1 goto :finish
echo [run_app] Starting local server on http://localhost:8000 ...
"%PYTHON%" run.py
goto :finish

:cloudflare
call :select_python
if errorlevel 1 goto :finish
where cloudflared >nul 2>&1
if errorlevel 1 (
    echo [ERROR] cloudflared is not installed or is not on PATH.
    echo Install with: winget install --id Cloudflare.cloudflared
    goto :finish
)
set "CF_QUICK_TUNNEL=1"
set "PUBLIC_MEDIA_ONLY=1"
echo [run_app] Starting Cloudflare Quick Tunnel...
echo [run_app] The public media URL will be wired automatically.
"%PYTHON%" run_public_cf.py
goto :finish

:ngrok
call :select_python
if errorlevel 1 goto :finish
where ngrok >nul 2>&1
if errorlevel 1 (
    echo [ERROR] ngrok is not installed or is not on PATH.
    echo Install ngrok and authenticate it before using this mode.
    goto :finish
)
set "PUBLIC_MEDIA_ONLY=1"
echo [run_app] Starting ngrok tunnel...
echo [run_app] The public media URL will be wired automatically.
"%PYTHON%" run_public.py
goto :finish

:finish
echo.
pause
endlocal

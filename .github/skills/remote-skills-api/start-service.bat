@echo off
setlocal
title Remote Skills API
:: Auto-start Remote Skills API at login
:: Place a shortcut to this in shell:startup, or run install-startup.ps1

set "SCRIPT_DIR=%~dp0"
set "ROOT=%SCRIPT_DIR%..\..\.."
set "LOG=%SCRIPT_DIR%server.log"
set "RESTART_EXIT_CODE=75"

echo.>> "%LOG%"
echo [%date% %time%] Launcher invoked from "%SCRIPT_DIR%" >> "%LOG%"

pushd "%ROOT%" 2>nul
if errorlevel 1 (
	echo [%date% %time%] ERROR: Failed to enter project root "%ROOT%" >> "%LOG%"
	exit /b 1
)

where node >nul 2>&1
if errorlevel 1 (
	echo [%date% %time%] ERROR: node.exe not found on PATH >> "%LOG%"
	popd
	exit /b 1
)

if exist "%USERPROFILE%\.local\bin\claude.exe" (
	set "CLAUDE_PATH=%USERPROFILE%\.local\bin\claude.exe"
)

echo.>> "%LOG%"
echo [%date% %time%] Resetting stale Tailscale serve/funnel config >> "%LOG%"
tailscale serve reset >> "%LOG%" 2>&1
tailscale funnel reset >> "%LOG%" 2>&1
:: Serve, not Funnel: the app is reachable from the tailnet only, never the
:: public internet.
echo [%date% %time%] Starting Tailscale Serve on port 3838 in the background >> "%LOG%"
tailscale serve --bg 3838 >> "%LOG%" 2>&1
if errorlevel 1 (
	echo [%date% %time%] WARNING: Tailscale Serve failed to start >> "%LOG%"
) else (
	echo [%date% %time%] Tailscale Serve active >> "%LOG%"
)

echo [%date% %time%] Starting Remote Skills API from "%ROOT%" >> "%LOG%"
if defined CLAUDE_PATH echo [%date% %time%] CLAUDE_PATH="%CLAUDE_PATH%" >> "%LOG%"

:launch
echo [%date% %time%] Re-enabling Tailscale Serve on port 3838 >> "%LOG%"
tailscale serve --bg 3838 >> "%LOG%" 2>&1
if errorlevel 1 (
	echo [%date% %time%] WARNING: Tailscale Serve failed to re-enable >> "%LOG%"
) else (
	echo [%date% %time%] Tailscale Serve active >> "%LOG%"
)
node ".github\skills\remote-skills-api\server.js" >> "%LOG%" 2>&1
set "EXITCODE=%ERRORLEVEL%"
echo [%date% %time%] Remote Skills API exited with code %EXITCODE% >> "%LOG%"
:: Keep parentheses and :: comments out of this block. An unescaped ")" in the
:: echoed text once closed it early: cmd aborted the whole launcher on the syntax
:: error, so no exit - crash, kill or the exit-75 restart - ever relaunched.
if "%EXITCODE%"=="0" (
	echo [%date% %time%] Clean shutdown with exit 0, not restarting >> "%LOG%"
	popd
	exit /b 0
)
echo [%date% %time%] Non-zero exit (%EXITCODE%); relaunching in 2 seconds >> "%LOG%"
timeout /t 2 /nobreak >nul
goto launch

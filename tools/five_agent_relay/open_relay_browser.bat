@echo off
rem Opens five Edge windows in a dedicated profile with a local-only DevTools port (9222).
rem To use Chrome instead, replace every "msedge" below with "chrome".
set "PROFILE=%LOCALAPPDATA%\FiveAgentRelay\browser-profile"
start "" msedge --remote-debugging-address=127.0.0.1 --remote-debugging-port=9222 --user-data-dir="%PROFILE%" --new-window https://chatgpt.com/
timeout /t 4 /nobreak >nul
for /l %%i in (2,1,5) do (
  start "" msedge --remote-debugging-address=127.0.0.1 --remote-debugging-port=9222 --user-data-dir="%PROFILE%" --new-window https://chatgpt.com/
  timeout /t 1 /nobreak >nul
)

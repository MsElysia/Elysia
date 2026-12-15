@echo off
cd /d "%~dp0"
echo Installing Playwright (Python package only, no browser download)...
py -m pip install --upgrade playwright || python -m pip install --upgrade playwright
if errorlevel 1 goto fail

echo Creating desktop shortcuts...
powershell -NoProfile -Command ^
  "$d=[Environment]::GetFolderPath('Desktop'); $w=New-Object -ComObject WScript.Shell; ^
   $a=$w.CreateShortcut($d+'\Relay Browser.lnk'); $a.TargetPath='%~dp0open_relay_browser.bat'; $a.WorkingDirectory='%~dp0'; $a.Save(); ^
   $b=$w.CreateShortcut($d+'\Five-Agent Relay.lnk'); $b.TargetPath='%~dp0relay.pyw'; $b.WorkingDirectory='%~dp0'; $b.Save()"
if errorlevel 1 goto fail
echo.
echo Done. Two shortcuts are on your desktop:
echo   Relay Browser      opens the five ChatGPT windows
echo   Five-Agent Relay   the controller
pause
exit /b 0

:fail
echo.
echo Install failed. Install Python 3.10+ from python.org and tick "Add python.exe to PATH", then run this again.
pause
exit /b 1

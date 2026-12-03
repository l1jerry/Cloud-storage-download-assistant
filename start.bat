@echo off
setlocal
cd /d "%~dp0"

rem ---- find a Python 3 interpreter ----
set "PYCMD="
for %%V in (313 312 311 310 39) do (
  if not defined PYCMD if exist "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe" set "PYCMD="%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe""
)
if not defined PYCMD for /f "delims=" %%P in ('where python 2^>nul') do if not defined PYCMD set "PYCMD="%%P""
if not defined PYCMD for /f "delims=" %%P in ('where py 2^>nul') do if not defined PYCMD set "PYCMD=py -3"

if not defined PYCMD (
  echo.
  echo   Python was not found.
  echo   Please install Python 3.9+ and tick "Add Python to PATH".
  echo.
  pause
  exit /b 1
)

if exist "url.txt" del "url.txt" >nul 2>nul

echo.
echo   PanSpeed - multi cloud drive downloader
echo   Starting local service, the browser will open automatically...
echo   Close this window to stop.
echo.

start "" /b powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0open_page.ps1"

%PYCMD% "%~dp0app.py" --no-browser
pause
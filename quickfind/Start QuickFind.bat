@echo off
setlocal
cd /d "%~dp0"
set "APP=%~dp0QuickFind.py"
set "PYW="

if exist "%LOCALAPPDATA%\Programs\Python\Python314\pythonw.exe" set "PYW=%LOCALAPPDATA%\Programs\Python\Python314\pythonw.exe"
if not defined PYW if exist "%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe" set "PYW=%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe"
if not defined PYW if exist "%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe" set "PYW=%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe"
if not defined PYW if exist "%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe" set "PYW=%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe"
if not defined PYW if exist "%ProgramFiles%\Python314\pythonw.exe" set "PYW=%ProgramFiles%\Python314\pythonw.exe"
if not defined PYW if exist "%ProgramFiles%\Python313\pythonw.exe" set "PYW=%ProgramFiles%\Python313\pythonw.exe"
if not defined PYW if exist "%ProgramFiles%\Python312\pythonw.exe" set "PYW=%ProgramFiles%\Python312\pythonw.exe"
if not defined PYW if exist "C:\Python314\pythonw.exe" set "PYW=C:\Python314\pythonw.exe"
if not defined PYW if exist "C:\Python312\pythonw.exe" set "PYW=C:\Python312\pythonw.exe"

if defined PYW goto launch
where pyw >nul 2>nul
if %errorlevel%==0 set "PYW=pyw"
if defined PYW goto launch
where pythonw >nul 2>nul
if %errorlevel%==0 set "PYW=pythonw"
if defined PYW goto launch

echo.
echo   QuickFind needs Python 3.9+ with tkinter.
echo   Install it from https://www.python.org/downloads/ and keep
echo   the "tcl/tk and IDLE" option checked, then run this file again.
echo.
pause
exit /b 1

:launch
start "" "%PYW%" "%APP%" %*
exit /b 0

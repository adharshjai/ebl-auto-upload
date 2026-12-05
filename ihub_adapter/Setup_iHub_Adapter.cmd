@echo off
setlocal
cd /d "%~dp0" || exit /b 1
echo iHub adapter setup: Windows 64-bit and Python 3.14, the same Python as the upload kit.
echo This makes a Python environment in this folder and installs the iHub SDK, from the wheels folder if there is one, otherwise from PyPI.
echo It does not change the upload kit.
echo.
set "IHUB_PYTHON=py -3.14"
%IHUB_PYTHON% -c "import sys,struct; assert sys.version_info[:2]==(3,14) and struct.calcsize('P')==8" >nul 2>&1
if not errorlevel 1 goto python_ready
set IHUB_PYTHON="%LOCALAPPDATA%\Programs\Python\Python314\python.exe"
%IHUB_PYTHON% -c "import sys,struct; assert sys.version_info[:2]==(3,14) and struct.calcsize('P')==8" >nul 2>&1
if not errorlevel 1 goto python_ready
set "IHUB_PYTHON=python"
%IHUB_PYTHON% -c "import sys,struct; assert sys.version_info[:2]==(3,14) and struct.calcsize('P')==8" >nul 2>&1
if errorlevel 1 goto no_python
:python_ready
if not exist ".venv\Scripts\python.exe" %IHUB_PYTHON% -m venv .venv
if errorlevel 1 goto failed
if exist "wheels\" goto offline
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto failed
goto installed
:offline
echo Installing from the wheels folder, no internet needed.
".venv\Scripts\python.exe" -m pip install --no-index --find-links wheels -r requirements.txt
if errorlevel 1 goto failed
:installed
".venv\Scripts\python.exe" -c "import intersect_sdk, importlib.metadata as m; print('iHub SDK', m.version('intersect-sdk'))"
if errorlevel 1 goto failed
if not exist "config.local.json" copy "config.example.json" "config.local.json" >nul
echo.
echo Setup complete. Next:
echo   1. Edit config.local.json with the iHub host, username and names from ORNL.
echo   2. Run Start_iHub_Adapter.cmd check
echo   3. Run Start_iHub_Adapter.cmd
pause
exit /b 0
:no_python
echo Python 3.14 64-bit was not found. Install the python-3.14 installer bundled with the upload kit first.
pause
exit /b 1
:failed
echo Setup failed. Read the error above.
pause
exit /b 1

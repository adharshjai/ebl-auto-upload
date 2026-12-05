@echo off
setlocal
cd /d "%~dp0.." || exit /b 1
echo PCL Bridge setup: Windows 64-bit x86 and Python 3.14 required.
echo This will create a Python virtual environment beside the Bridge code.
echo It does not upload files or install Globus Connect Personal.
echo.
set "PCL_PYTHON=py -3.14"
%PCL_PYTHON% -c "import sys,struct; assert sys.version_info[:2]==(3,14) and struct.calcsize('P')==8" >nul 2>&1
if not errorlevel 1 goto python_ready
set PCL_PYTHON="%LOCALAPPDATA%\Programs\Python\Python314\python.exe"
%PCL_PYTHON% -c "import sys,struct; assert sys.version_info[:2]==(3,14) and struct.calcsize('P')==8" >nul 2>&1
if not errorlevel 1 goto python_ready
set "PCL_PYTHON=python"
%PCL_PYTHON% -c "import sys,struct; assert sys.version_info[:2]==(3,14) and struct.calcsize('P')==8" >nul 2>&1
if errorlevel 1 goto no_python
:python_ready
if exist "ARC_SSH_Bridge\.venv\Scripts\python.exe" goto existing
%PCL_PYTHON% -m venv "ARC_SSH_Bridge\.venv"
if errorlevel 1 goto failed
:existing
"ARC_SSH_Bridge\.venv\Scripts\python.exe" -c "import sys,struct; assert sys.version_info[:2]==(3,14) and struct.calcsize('P')==8" >nul 2>&1
if errorlevel 1 goto wrong_python
"ARC_SSH_Bridge\.venv\Scripts\python.exe" -m pip install --no-index --find-links "%~dp0wheels" -r "ARC_SSH_Bridge\requirements-sql.txt"
if errorlevel 1 goto failed
"ARC_SSH_Bridge\.venv\Scripts\python.exe" -c "import PySide6,globus_sdk,psycopg,sqlite3; print('Dependencies OK')"
if errorlevel 1 goto failed
echo.
echo Setup complete. open Start_Web_Bridge.cmd in the kit folder.
pause
exit /b 0
:no_python
echo Python 3.14 64-bit was not found. Install the bundled python-3.14.10-amd64.exe first.
pause
exit /b 1
:wrong_python
echo Existing .venv is not Python 3.14 64-bit. No files were deleted or overwritten.
pause
exit /b 1
:failed
echo Setup failed. Read the error above and contact the project owner.
pause
exit /b 1

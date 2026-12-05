@echo off
setlocal
set "S3_PY=%~dp0.venv\Scripts\python.exe"
if not exist "%S3_PY%" goto setup
if "%~1"=="" goto usage
"%S3_PY%" -B "%~dp0jeol_transfer.py" %*
exit /b %ERRORLEVEL%
:setup
echo Python environment missing. Run Setup_Step3.cmd first.
pause
exit /b 1
:usage
echo Usage:
echo   Run_Step3.cmd probe [host]        which of SSH / FTP answers
echo   Run_Step3.cmd check               log in, look at the remote folders
echo   Run_Step3.cmd check --trust-host  SFTP, first time: save the JEOL PC's key
echo   Run_Step3.cmd plan "job folder"   show what would be sent
echo   Run_Step3.cmd send "job folder"   send the job
exit /b 2

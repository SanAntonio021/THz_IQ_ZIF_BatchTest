@echo off
cd /d "%~dp0"
python build_exe.py
if %ERRORLEVEL% NEQ 0 (
    py -3.12 build_exe.py
)
if %ERRORLEVEL% NEQ 0 (
    echo Build failed!
    pause
    exit /b %ERRORLEVEL%
)
echo Build succeeded: dist\THz_IQ_ZIF_BatchTest.exe
pause

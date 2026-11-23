@echo off
chcp 65001 >nul
cd /d %~dp0
echo.
echo   ArmGO2 AP Self-Check
echo.
python ap_check.py
echo.
echo   ------------- Done -------------
pause

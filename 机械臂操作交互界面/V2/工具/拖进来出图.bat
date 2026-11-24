@echo off
chcp 936 >nul
setlocal
if "%~1"=="" (
  echo 把导出的 CSV 或整个会话文件夹拖到本文件上，就会在旁边生成图片。
  echo.
  pause
  exit /b 1
)
python "%~dp0plot_session.py" %*
echo.
pause
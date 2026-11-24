@echo off
chcp 936 >nul
if "%~1"=="" goto noarg
python "%~dp0plot_session.py" %*
if errorlevel 1 (
  echo.
  echo 出错了：看上面的提示。若提示找不到 python，需要先把 python 加进 PATH。
)
echo.
pause
goto :eof
:noarg
echo 把导出的 CSV 或整个会话文件夹拖到本文件上，就会在旁边生成图片。
echo.
pause

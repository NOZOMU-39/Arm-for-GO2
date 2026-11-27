@echo off
rem 观测版入口：与「打开当前界面.bat」完全相同，只是多开一个本机调试口 9333，
rem 让 AI 在窗口被遮挡/最小化时也能截图取证。日常使用请用「打开当前界面.bat」。
rem 注意：Edge 是单实例，开本入口前请先关闭所有 Edge 窗口，否则调试口不会生效。
cd /d "%~dp0V2"
set ARMG02_DEBUG_PORT=9333
call "启动Demo.bat"

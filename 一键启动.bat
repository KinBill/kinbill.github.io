@echo off
chcp 65001 >nul
title 守护星座 · 一键自动连线
cd /d "%~dp0"

REM 优先用打包好的独立程序（发给别人时推荐这个，无需装 Python）
if exist "守护星座.exe" (
    "守护星座.exe"
    goto :end
)

REM 没有 exe 时，退回用本机 Python 运行（需已安装 Python + opencv-python numpy）
where python >nul 2>nul
if errorlevel 1 (
    echo 没找到 Python，也没找到 守护星座.exe。
    echo 请使用带 exe 的完整版，或先安装 Python 3 并运行「安装依赖.bat」。
    pause
    goto :end
)
python start.py

:end
echo.
pause

@echo off
chcp 65001 >nul
title 生成 伤害HUD.exe
cd /d "%~dp0"
echo ============================================================
echo   生成 Windows 独立程序 伤害HUD.exe
echo   （在一台 Windows 电脑上跑一次，生成的 exe 发给别人即可）
echo ============================================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [错误] 没找到 Python。请先安装 Python 3.10~3.12（勾 Add to PATH）：
    echo        https://www.python.org/downloads/
    pause
    exit /b 1
)

if not exist ".buildvenv" (
    echo [1/4] 创建构建环境...
    python -m venv .buildvenv
)
call .buildvenv\Scripts\activate.bat

REM ddddocr/onnxruntime 带 onnx 模型，必须一起装；版本按已验证组合锁定
echo [2/4] 安装打包依赖（首次约几分钟）...
python -m pip install --upgrade pip
python -m pip install "ddddocr==1.6.1" "onnxruntime" "opencv-python" "numpy" "pillow" "pyinstaller"

echo [3/4] 正在生成 exe（约 2-3 分钟）...
pyinstaller --clean --noconfirm --onefile --console ^
  --name "伤害HUD" ^
  --hidden-import cv2 --hidden-import numpy --hidden-import ddddocr ^
  --hidden-import onnxruntime --hidden-import tkinter ^
  --collect-all cv2 --collect-all ddddocr --collect-all onnxruntime ^
  --add-data "warn_banner_tpl.png;." ^
  --add-data "config.json;." ^
  --add-data "digit_templates.json;." ^
  hud_launcher.py

echo [4/4] 整理交付文件...
if exist "dist\伤害HUD.exe" (
    copy /Y "dist\伤害HUD.exe" "伤害HUD.exe" >nul
    echo.
    echo ============================================================
    echo   完成！生成了：伤害HUD.exe
    echo   把下面这些文件发给别人（放同一个文件夹）：
    echo     伤害HUD.exe
    echo     config.json
    echo   对方双击「伤害HUD.exe」即可，无需装 Python。
    echo   对方电脑需已安装并启动雷电模拟器、进入游戏。
    echo ============================================================
) else (
    echo [错误] exe 生成失败，请看上面的报错。
)
echo.
pause

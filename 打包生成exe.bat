@echo off
chcp 65001 >nul
title 生成 守护星座.exe
cd /d "%~dp0"
echo ============================================================
echo   生成 Windows 独立程序 守护星座.exe
echo   （只需在这一台 Windows 电脑上跑一次，生成的 exe 发给别人即可）
echo ============================================================
echo.

REM 1) 找 Python
where python >nul 2>nul
if errorlevel 1 (
    echo [错误] 没找到 Python。请先安装 Python 3.8~3.12（勾 Add to PATH）：
    echo        https://www.python.org/downloads/
    pause
    exit /b 1
)

REM 2) 建/用虚拟环境
if not exist ".buildvenv" (
    echo [1/4] 创建构建环境...
    python -m venv .buildvenv
)
call .buildvenv\Scripts\activate.bat

REM 3) 装依赖（打包只需要 opencv/numpy/pyinstaller，不需要 tesseract）
echo [2/4] 安装打包依赖（首次约几分钟）...
python -m pip install --upgrade pip
python -m pip install opencv-python numpy pyinstaller

REM 4) 打包成单文件 exe
echo [3/4] 正在生成 exe（约1-2分钟）...
pyinstaller --clean --noconfirm --onefile --console ^
  --name "守护星座" ^
  --hidden-import cv2 --hidden-import numpy ^
  --collect-all cv2 ^
  --add-data "digit_templates.json;." ^
  --add-data "config.json;." ^
  start.py

REM 5) 把运行所需文件复制到 exe 旁边
echo [4/4] 整理交付文件...
if exist "dist\守护星座.exe" (
    copy /Y "dist\守护星座.exe" "守护星座.exe" >nul
    echo.
    echo ============================================================
    echo   完成！生成了：守护星座.exe
    echo   把下面这些文件一起发给别人（放同一个文件夹）：
    echo     守护星座.exe
    echo     一键启动.bat
    echo     config.json
    echo     digit_templates.json
    echo   别人双击「一键启动.bat」即可，无需装 Python。
    echo ============================================================
) else (
    echo [错误] exe 生成失败，请看上面的报错。
)
echo.
pause

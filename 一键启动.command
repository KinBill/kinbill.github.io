#!/bin/bash
cd "$(dirname "$0")"

# 优先用打包好的独立程序
if [ -f "守护星座" ]; then
    chmod +x "守护星座"
    "./守护星座"
else
    # 退回用本机 Python（需 opencv-python numpy）
    if command -v python3 >/dev/null 2>&1; then
        python3 start.py
    else
        echo "没找到 Python3，也没找到打包程序。请先安装 Python3。"
        read -p "按回车退出..."
    fi
fi

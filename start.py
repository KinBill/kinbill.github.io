#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键启动：自动检测模拟器 -> 校验分辨率 -> 自动识别连线。

双击运行（Windows 用「一键启动.bat」，Mac 用「一键启动.command」），
无需输入任何命令。检测不到模拟器/设备时会给出清晰指引。
行为完全等同 `autoplay.py run`，只是把 adb/device 自动探测好。
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import autoplay as A
import autodetect


def banner(text):
    print("\n" + "=" * 56)
    print("  " + text)
    print("=" * 56)


def board_score(adb_path, device, cfg):
    """抓一帧判断该设备是否正显示游戏棋盘，返回匹配度分数（越高越像）。
    13x10 网格全部检测到时 = 13*10+10 = 140；失败返回 -1。"""
    try:
        probe = dict(cfg)
        probe["adb"] = adb_path
        probe["device"] = device
        a = A.ADB(probe)
        a.connect()
        frame = a.capture()
        cx, cy = A.detect_centers(frame)
        return len(cx) * 10 + len(cy)
    except Exception:
        return -1


def main():
    banner("守护星座 · 一键自动连线")
    cfg = A.load_cfg()

    # 划线方式统一走 auto：实测设备能力自动选。
    # 雷电9/Android9 无 input motionevent，会自动改用底层 sendevent 连续手势；
    # 首局探测哪种方式真正能消除，记住后沿用。无需弹出菜单。
    # 若 config 里已记住探测出的生效模式（如 sendevent90），直接沿用，不再强制改回 auto。
    _remembered = cfg.get("input_mode", "auto")
    if _remembered not in ("auto", "stable", "motionevent", None, ""):
        cfg["input_mode"] = _remembered
        cfg["auto_probe_input"] = False
        print("\n划线方式：沿用上次自检生效的方式（%s）" % _remembered)
    else:
        cfg["input_mode"] = "auto"
        cfg["auto_probe_input"] = True
        print("\n划线方式：自动检测（首局会自检哪种划线能消除，无需选择）")

    # 1) 自动检测 adb + 设备（config 里手填的优先，失败则自动搜索）
    # 回到第一版行为：只取第一个在线设备，不逐个抓屏打分。
    # 多设备逐个 connect/capture 会干扰 adb 连接、拖慢启动（实测 26s 才到第3步）；
    # 已验证能点入场、能高亮的第一版正是用这种方式。
    banner("第 1 步：自动检测模拟器")
    prefer_adb = cfg.get("adb") if cfg.get("adb") not in (None, "", "adb") else None
    prefer_dev = cfg.get("device") if cfg.get("device") not in (None, "", "127.0.0.1:5555") else None
    try:
        adb_path, device, info = autodetect.detect(
            prefer_adb=prefer_adb, prefer_device=prefer_dev, log=print)
    except Exception as e:
        banner("检测失败")
        print(e)
        print("\n请把上面这段提示截图发给提供方，或在 config.json 里手动填 adb/device。")
        input("\n按回车键退出...")
        return 1

    cfg["adb"] = adb_path
    cfg["device"] = device
    print("\n[OK] 已连接模拟器: %s" % device)

    # 2) 校验分辨率：必须是横屏（宽 > 高）。识别按 16:9 等比自适应。
    banner("第 2 步：检查画面方向")
    adb = A.ADB(cfg)
    try:
        adb.connect()
        frame = adb.capture()
        h, w = frame.shape[:2]   # 用实际抓屏帧判断方向（wm size 可能报竖屏但游戏已自行旋转）
        print("实际游戏画面: %d x %d" % (w, h))
        if w < h:
            print("\n[警告] 当前游戏画面是竖屏，可能无法识别棋盘。")
            print("请在模拟器设置里把分辨率改为横屏（推荐 1280x720 或 1920x1080），然后重新打开本程序。")
            input("\n按回车键退出...")
            return 1
    except Exception as e:
        print("[警告] 读取画面失败（不影响继续）:", e)

    # 3) 开始自动连线（与 `autoplay.py run` 完全相同的逻辑）
    banner("第 3 步：开始自动连线（Ctrl+C 停止）")
    print("把游戏切到「守护星座」棋盘界面，然后不要再动鼠标。\n")
    try:
        A.cmd_run(adb, cfg, once=False)
    except KeyboardInterrupt:
        print("\n已停止。")
    except Exception as e:
        banner("运行出错")
        print(e)
        print("请把这段提示截图发给提供方。")
        input("\n按回车键退出...")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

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

    # 0) 划线方式选择：优先用上次成功后记住的方式，回车即可；也可手动指定
    saved_mode = cfg.get("input_mode", "stable")
    saved_label = A.MODE_LABELS.get(saved_mode, saved_mode)
    banner("选择划线方式")
    print("  上次记住的方式：%s（%s）" % (saved_mode, saved_label))
    print()
    print("  [回车] 直接用上次记住的方式（推荐，不会再探测）")
    print("  [1] 重新自动探测（换了模拟器/或上次没连上时选这个）")
    print("  [2] motionevent 极速")
    print("  [3] 逐点点击 tap（雷电9 上常有效）")
    print("  [4] 逐段滑动 swipe")
    print("  [5] 单会话连续下发（默认稳速）")
    print("  [6] motionevent 慢速")
    try:
        choice = input("\n请选择，直接回车沿用上次方式: ").strip()
    except Exception:
        choice = ""
    presets = {
        "2": {"input_mode": "motionevent", "interp_steps": 1, "swipe_step_ms": 20,
              "down_hold_ms": 50, "up_hold_ms": 40},
        "3": {"input_mode": "tap"},
        "4": {"input_mode": "swipe"},
        "5": {"input_mode": "stable", "interp_steps": 1, "swipe_step_ms": 20,
              "down_hold_ms": 50, "up_hold_ms": 40},
        "6": {"input_mode": "motionevent", "interp_steps": 2, "swipe_step_ms": 40,
              "down_hold_ms": 100, "up_hold_ms": 80},
    }
    if choice == "1":
        cfg["auto_probe_input"] = True
        print("\n→ 本次将自动探测，成功后会记住，下次回车即可。")
    elif choice in presets:
        cfg.update(presets[choice])
        cfg["auto_probe_input"] = False
        A.remember_input_mode(cfg, "启动菜单选择")
        print("\n→ 已切换到：%s，并已记住。" % A.MODE_LABELS.get(cfg["input_mode"], cfg["input_mode"]))
    else:
        cfg["auto_probe_input"] = False
        print("\n→ 沿用上次方式：%s" % saved_label)

    # 1) 自动检测 adb + 设备（config 里手填的优先，失败则自动搜索）
    banner("第 1 步：自动检测模拟器")
    prefer_adb = cfg.get("adb") if cfg.get("adb") not in (None, "", "adb") else None
    prefer_dev = cfg.get("device") if cfg.get("device") not in (None, "", "127.0.0.1:5555") else None
    try:
        candidates = autodetect.detect_all(
            prefer_adb=prefer_adb, prefer_device=prefer_dev, log=print)
    except Exception as e:
        banner("检测失败")
        print(e)
        print("\n请把上面这段提示截图发给提供方，或在 config.json 里手动填 adb/device。")
        input("\n按回车键退出...")
        return 1

    if not candidates:
        banner("检测失败")
        print("没有找到在线的模拟器设备。请确认模拟器已启动并进入游戏。")
        input("\n按回车键退出...")
        return 1

    # 多个模拟器：逐个抓屏，自动选正在显示棋盘的那台
    if len(candidates) == 1:
        adb_path, device = candidates[0]
        print("\n[OK] 只发现一台模拟器，直接使用: %s" % device)
    else:
        print("\n[提示] 发现 %d 台在线模拟器，正在识别哪台在游戏界面..." % len(candidates))
        # config 里手动指定的设备优先，直接采用，不再逐个判断
        forced = None
        if prefer_dev:
            for a, d in candidates:
                if d == prefer_dev:
                    forced = (a, d)
                    break
        if forced:
            adb_path, device = forced
            print("[OK] 采用 config.json 指定的设备: %s" % device)
        else:
            scored = []
            for a, d in candidates:
                desc = autodetect.describe_devices(a, d)
                sc = board_score(a, d, cfg)
                scored.append((sc, a, d, desc))
                print("   - %s  →  棋盘匹配度 %d" % (desc, sc))
            scored.sort(key=lambda x: -x[0])
            best = scored[0]
            # 有多台都在显示棋盘时，列出让玩家确认，避免连错
            ties = [s for s in scored if s[0] == best[0] and s[0] >= 100]
            if len(ties) > 1:
                banner("多台都在游戏界面，请选一台")
                for i, (_, _, d, desc) in enumerate(ties, 1):
                    print("   [%d] %s" % (i, desc))
                choice = input("\n输入序号回车（默认 1）: ").strip()
                idx = int(choice) - 1 if choice.isdigit() else 0
                idx = max(0, min(idx, len(ties) - 1))
                _, adb_path, device, _ = ties[idx]
            else:
                adb_path, device = best[1], best[2]
            print("\n[OK] 自动选中游戏界面: %s (匹配度 %d)" % (device, best[0]))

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

    # 2.5) 打印触控注入能力诊断：对方把整段截图发回，即可一次性确诊用哪种方式
    try:
        A.input_diagnostics(adb)
    except Exception as e:
        print("[诊断] 打印失败（不影响连线）:", e)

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

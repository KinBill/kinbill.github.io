#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
伤害 HUD 一键启动器（雷电模拟器专用 · 打包入口）

给别人用：双击 exe 即可，无需装 Python。
流程：自动检测雷电模拟器 -> 校验横屏分辨率 -> 启动实时伤害悬浮窗。

打包：见 打包HUD生成exe.bat / GitHub Actions workflow。
"""
import os
import sys
import json
import threading
import queue

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


def banner(text):
    print("\n" + "=" * 56)
    print("  " + text)
    print("=" * 56)


def _app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return HERE


def _init_config():
    """确保 exe 旁边有一份 config.json（打包只带默认，首次运行复制到可写目录）。"""
    cfg_path = os.path.join(_app_dir(), "config.json")
    if not os.path.exists(cfg_path):
        src = os.path.join(HERE, "config.json")
        if os.path.exists(src) and os.path.abspath(src) != os.path.abspath(cfg_path):
            try:
                with open(src, "rb") as f:
                    data = f.read()
                with open(cfg_path, "wb") as f:
                    f.write(data)
            except Exception as e:
                print("[警告] 复制默认配置失败:", e)
    return cfg_path


def main():
    banner("枫之传说 · 伤害 HUD（雷电模拟器）")

    try:
        import autodetect
        import autoplay as A
        import damage_hud as H
    except Exception as e:
        banner("启动失败")
        print("缺少运行库：%s" % e)
        print("请使用完整版（含所有依赖），不要只复制单个 exe。")
        input("\n按回车退出...")
        return 1

    cfg_path = _init_config()
    cfg = H.load_cfg()

    # 1) 自动检测雷电模拟器（config 手填的优先，失败则自动搜索）
    banner("第 1 步：自动检测雷电模拟器")
    prefer_adb = cfg.get("adb") if cfg.get("adb") not in (None, "", "adb") else None
    prefer_dev = cfg.get("device") if cfg.get("device") not in (None, "", "127.0.0.1:5555") else None
    try:
        adb_path, device, info = autodetect.detect(
            prefer_adb=prefer_adb, prefer_device=prefer_dev, log=print)
    except Exception as e:
        banner("检测失败")
        print(e)
        print("\n排查建议：")
        print("  1) 先启动雷电模拟器，并进入游戏；")
        print("  2) 雷电「设置 -> 其他 -> ADB 调试」保持开启（默认开）；")
        print("  3) 若装了雷电 9 和雷电 14 两个版本，只开其中一个；")
        print("  4) 把这页截图发给提供方。")
        input("\n按回车退出...")
        return 1

    cfg["adb"] = adb_path
    cfg["device"] = device
    # 写回配置，后台抓屏线程直接用，不再重复探测
    try:
        json.dump(cfg, open(cfg_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    except Exception:
        pass
    print("\n[OK] 已连接模拟器: %s" % device)

    # 2) 校验分辨率：必须横屏（宽 > 高），并尽量 16:9
    banner("第 2 步：检查画面方向")
    adb = A.ADB(cfg)
    try:
        adb.connect()
        w, h = adb.screen_size()
        print("模拟器分辨率: %d x %d" % (w, h))
        if w < h:
            print("\n[警告] 当前是竖屏，游戏画面会旋转、识别会失效。")
            print("请在雷电里把分辨率改为横屏（推荐 1280x720 或 1920x1080），然后重新打开本程序。")
            input("\n按回车退出...")
            return 1
        ratio = w / float(h)
        if abs(ratio - 16.0 / 9.0) > 0.08:
            print("\n[提示] 当前不是 16:9，识别框按比例缩放后可能有偏差。")
            print("推荐把雷电分辨率设为 1280x720 或 1920x1080（16:9 横屏）。")
            print("若识别不准，改好分辨率后重开本程序即可。")
    except Exception as e:
        print("[警告] 读取分辨率失败（不影响继续）:", e)

    # 3) 启动悬浮 HUD
    banner("第 3 步：启动伤害 HUD")
    print("把小窗拖到伤害条下方；右键退出；中键重置目标（当前伤害+7700亿）。\n")

    class Args(object):
        pass
    args = Args()
    args.step = 7700.0
    args.target = 7700.0
    args.interval = 0.4
    args.digits_box = None

    q = queue.Queue()
    stop = threading.Event()
    t = threading.Thread(target=H.grabber, args=(cfg, None, args.interval, q, stop), daemon=True)
    t.start()

    root = H.build_gui(args, cfg, stop, q)
    try:
        root.mainloop()
    finally:
        stop.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())

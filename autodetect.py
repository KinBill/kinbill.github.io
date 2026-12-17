#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模拟器自动检测：找 adb.exe + 找到在线的设备串号。

支持（Windows 为主，兼顾 macOS）：
  - 雷电9 / 雷电14 : adb 端口 5555 + index*2（0->5555,1->5557...），设备号 emulator-5554+index*2
  - MuMu 12        : adb 在 ...\\Netease\\MuMuPlayer-12.0\\shell\\adb.exe，端口 16384 + index*32
  - MuMu 6/X       : 端口 7555
  - MuMu Pro (Mac) : 端口 16384，adb 在 /Applications/MuMuPro.app/...

对外主入口 detect() -> (adb_path, device, info_lines)，失败 raise RuntimeError。
自动检测失败时，用户仍可用 config.json 手动指定 adb/device（launcher 会先读配置里的）。
"""
import os
import re
import sys
import glob
import shutil
import subprocess

IS_WIN = sys.platform == "win32"


def _run(cmd, timeout=6):
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=timeout, creationflags=(0x08000000 if IS_WIN else 0))
        return (p.stdout.decode("utf-8", "ignore") + p.stderr.decode("utf-8", "ignore")).strip()
    except Exception:
        return ""


def candidate_adbs():
    """按优先级返回 adb 可执行文件的候选绝对路径（去重）。"""
    out = []

    def add(p):
        if p and os.path.isfile(p) and os.path.abspath(p) not in [os.path.abspath(x) for x in out]:
            out.append(p)

    # 1) PATH 中的 adb
    for name in (["adb.exe", "adb"] if IS_WIN else ["adb"]):
        add(shutil.which(name))

    if IS_WIN:
        # 2) 常见安装目录（多盘符 + 常见根）
        drives = ["C:", "D:", "E:", "F:"]
        pats = []
        for d in drives:
            pats += [
                d + r"\leidian\LDPlayer9\adb.exe",
                d + r"\leidian\LDPlayer14\adb.exe",
                d + r"\LDPlayer\LDPlayer9\adb.exe",
                d + r"\LDPlayer\LDPlayer14\adb.exe",
                d + r"\LDPlayer9\adb.exe",
                d + r"\LDPlayer14\adb.exe",
                d + r"\Program Files\Netease\MuMuPlayer-12.0\shell\adb.exe",
                d + r"\Program Files\Netease\MuMu Player 12\shell\adb.exe",
                d + r"\Program Files (x86)\Netease\MuMuPlayer-12.0\shell\adb.exe",
                d + r"\Program Files\Netease\MuMuPlayerGlobal-12.0\shell\adb.exe",
                d + r"\Program Files\Netease\MuMuPlayer-12.0\emulator\nemu\vmonitor\bin\adb_server.exe",
            ]
        for pat in pats:
            add(pat)
        # 3) 通配符兜底：只搜 3 层深，避免慢
        try:
            for d in drives:
                for pat in [
                    d + r"\**\LDPlayer*\adb.exe",
                    d + r"\**\MuMu*\shell\adb.exe",
                ]:
                    for p in glob.glob(pat, recursive=True)[:20]:
                        add(p)
        except Exception:
            pass
        # 4) 注册表里记的安装路径
        add(_adb_from_registry())
    else:
        # macOS MuMu Pro 自带 adb
        for p in [
            "/Applications/MuMuPlayer.app/Contents/MacOS/MuMuEmulator.app/Contents/MacOS/tools/adb",
            "/Applications/MuMuPro.app/Contents/MacOS/MuMuEmulator.app/Contents/MacOS/tools/adb",
            "/Applications/MuMuPlayer.app/Contents/MacOS/tools/adb",
        ]:
            add(p)
    return out


def _adb_from_registry():
    """从 Windows 注册表读模拟器安装目录，拼 adb.exe 路径。"""
    if not IS_WIN:
        return None
    try:
        import winreg
    except Exception:
        return None
    keys = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\ChangZhi\LDPlayer9"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\ChangZhi\LDPlayer14"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Netease\MuMuPlayer-12.0"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\ChangZhi\LDPlayer9"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\ChangZhi\LDPlayer14"),
    ]
    valnames = ["InstallDir", "installDir", "Path", "InstallPath", "AppPath", "MainPath"]
    for root, key in keys:
        try:
            with winreg.OpenKey(root, key) as h:
                for vn in valnames:
                    try:
                        v, _ = winreg.QueryValueEx(h, vn)
                        if v and os.path.isdir(v):
                            for rel in ["adb.exe", r"shell\adb.exe"]:
                                p = os.path.join(v, rel)
                                if os.path.isfile(p):
                                    return p
                    except OSError:
                        continue
        except Exception:
            continue
    return None


def candidate_devices(adb, quick=False):
    """按优先级返回候选 device 串号：先取 adb devices 已列出的，再补常见端口。
    quick=True 时只返回 adb devices 已列出的（多设备枚举时用，避免逐端口探测拖慢）。"""
    devs = []

    def add(d):
        if d and d not in devs:
            devs.append(d)

    # 1) 已经连上的设备（模拟器自带 adb server 通常已注册）
    out = _run([adb, "devices"])
    for line in out.splitlines():
        m = re.match(r"^([\w.:-]+)\s+(device|recovery)$", line.strip())
        if m and m.group(1) not in ("List",):
            add(m.group(1))

    if quick:
        return devs

    # 2) 常见 tcp 端口雷电/MuMu（手动 connect 用）
    ports = []
    for i in range(6):                       # 雷电 5555,5557,...
        ports.append(5555 + i * 2)
    for i in range(4):                       # MuMu 12: 16384,16416,...
        ports.append(16384 + i * 32)
        ports.append(16384 + i * 32 + 1)     # 端口占用时 +1
    ports += [7555, 7556]                    # MuMu 6/X
    ports += [16384, 16385]
    for p in ports:
        add("127.0.0.1:%d" % p)

    # 3) 雷电 emulator-5554 系列（本地设备号，部分版本直接可 -s）
    for i in range(6):
        add("emulator-%d" % (5554 + i * 2))
    return devs


def _device_online(adb, dev):
    out = _run([adb, "-s", dev, "get-state"], timeout=6)
    return "device" in out.lower() and "offline" not in out.lower()


def detect_all(prefer_adb=None, prefer_device=None, log=print):
    """检测所有在线设备，返回 [(adb_path, device), ...]，不去重合并不同 adb。

    用于多模拟器场景：把候选全部交给上层，上层逐个抓屏判断哪个在显示游戏。
    优先级：config 指定的 adb/device 仍是每个 adb 组内最靠前。
    """
    found = []
    seen = set()
    adbs = candidate_adbs()
    if prefer_adb:
        adbs = ([prefer_adb] if os.path.isfile(prefer_adb) else []) + adbs
    if not adbs:
        raise RuntimeError("没找到 adb.exe。请确认已安装雷电/MuMu 模拟器，或把 adb.exe 加入 PATH。")

    for adb in adbs:
        log("[检测] 扫描 adb: %s" % adb)
        devs = candidate_devices(adb, quick=True)   # 只用已列出的，避免多开时逐端口探测过慢
        if prefer_device:
            devs = [prefer_device] + [d for d in devs if d != prefer_device]
        for dev in devs:
            key = (os.path.abspath(adb), dev)
            if key in seen:
                continue
            seen.add(key)
            if dev.startswith("127.0.0.1:"):
                _run([adb, "connect", dev], timeout=4)
            if _device_online(adb, dev):
                found.append((adb, dev))
                log("[检测] 在线: %s" % dev)

    # 若 adb devices 一个都没列出，退回完整端口探测（极端情况）
    if not found:
        for adb in adbs[:3]:
            for dev in candidate_devices(adb, quick=False):
                if dev.startswith("127.0.0.1:"):
                    _run([adb, "connect", dev], timeout=4)
                if _device_online(adb, dev):
                    key = (os.path.abspath(adb), dev)
                    if key not in seen:
                        seen.add(key)
                        found.append((adb, dev))
                        log("[检测] 在线(端口探测): %s" % dev)
    return found


def describe_devices(adb, dev):
    """给单个设备取一个可读描述，如 '雷电9-1 / 1280x720'，失败返回 device 本身。"""
    size = _run([adb, "-s", dev, "shell", "wm", "size"], timeout=6).replace("Physical size:", "").strip()
    brand = ""
    model = _run([adb, "-s", dev, "shell", "getprop", "ro.product.model"], timeout=6).strip()
    if model:
        brand = model.split()[0]
    parts = [p for p in (brand, size.replace("x", "x"), dev) if p]
    return " / ".join(parts)


def detect(prefer_adb=None, prefer_device=None, log=print):
    """自动检测可用的 (adb, device)。

    prefer_adb/prefer_device: config.json 里指定的优先尝试；即使这些失败，
    仍继续自动搜索其它候选。全部失败 raise RuntimeError。
    返回 (adb_path, device, info_lines)。
    """
    info = []
    adbs = candidate_adbs()
    if prefer_adb:
        adbs = ([prefer_adb] if os.path.isfile(prefer_adb) else []) + adbs
    if not adbs:
        raise RuntimeError(
            "没找到 adb.exe。请确认已安装雷电9/雷电14/MuMu 模拟器（其安装目录带 adb.exe），"
            "或把 adb.exe 加入系统 PATH，或在 config.json 里填 adb 绝对路径。")

    seen_combo = set()
    for adb in adbs:
        log("[检测] 尝试 adb: %s" % adb)
        devs = candidate_devices(adb)
        if prefer_device:
            devs = [prefer_device] + [d for d in devs if d != prefer_device]
        for dev in devs:
            combo = (adb, dev)
            if combo in seen_combo:
                continue
            seen_combo.add(combo)
            # tcp 端口先 connect 再验；本地串号直接验
            if dev.startswith("127.0.0.1:"):
                _run([adb, "connect", dev], timeout=6)
            if _device_online(adb, dev):
                info.append("已连接 %s" % dev)
                log("[检测] 找到在线设备: %s" % dev)
                return adb, dev, info
    # 兜底：只返回 adb devices 里即使 offline/unauthorized 的第一项，交上层报错
    raise RuntimeError(
        "找到了 adb，但没有在线的模拟器设备。请确认：\n"
        "  1) 模拟器已启动并进入游戏；\n"
        "  2) 模拟器已开启 USB 调试（开发者选项）；\n"
        "  3) 雷电/MuMu 与脚本用同一个 adb（版本不一致会 offline）。\n"
        "可在模拟器安装目录执行 `adb devices` 自查。")


if __name__ == "__main__":
    try:
        a, d, _ = detect()
        print("检测结果: adb=%s  device=%s" % (a, d))
    except Exception as e:
        print("检测失败:", e)

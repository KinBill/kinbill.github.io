#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
实时伤害 HUD：置顶半透明小窗，实时抓屏识别左侧累计伤害，
在窗口内显示「当前 / 还差多少到达目标」。窗口可拖拽，位置自动记忆。

用法：
  cd "/Volumes/1TB/MXD/game-image-recognizer/autoplay"
  .venv/bin/python damage_hud.py --target 7700

  # 调目标值 / 刷新间隔 / 识别框（框坐标基于参考图 993x597）
  .venv/bin/python damage_hud.py --target 8000 --interval 0.4 \
      --digits-box 204 184 255 210

操作：
  - 拖动窗口到「伤害条下方」合适位置，位置会写入 config.json，下次自动恢复。
  - Ctrl+C 或点窗口 × 退出。
  - 游戏必须在战斗界面（能看到累计伤害那条），否则识别失败会显示 "?".

原理：
  复用 damage_overlay.recognize_damage()（ddddocr 读 G 通道放大数字段）。
"""

import os
import sys
import json
import time
import threading
import queue
import argparse

import cv2

import damage_overlay as D

HERE = os.path.dirname(os.path.abspath(__file__))


def _app_dir():
    """配置读写目录：打包成 exe 后用 exe 所在目录（可记忆窗口位置、可手动改配置），
    源码运行时用脚本目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return HERE


CFG_PATH = os.path.join(_app_dir(), "config.json")
POS_KEY = "hud_pos"          # config.json 中记忆窗口位置的键
DEFAULT_POS = (60, 200)      # 默认位置（屏幕像素），拖动后覆盖

# adb 抓屏 1280x720 的数字段绝对坐标（直接用 adb 抓真实游戏画面校准，非截图换算）。
# 覆盖最大位数如「9,578.11亿」的完整数字段，右边界 350 避开后面的 (100%)。
# 实测：58.40亿 -> 58401Z1 -> 58.40；9578.11亿 -> 957811Z -> 9578.11。
# 旧框 (268,192,352,220) 偏右偏下框进 (100%)/飘字，误读 41.98兆/34.76亿。
DIGITS_BOX_LIVE = (270, 190, 350, 210)
# 静态截图（参考图 993x597）的比例坐标，兜底用
DIGITS_BOX_RATIO = (204, 184, 255, 210)
# 连续多少帧识别失败才判定离开战斗（默认 interval=0.4s，30帧约12秒）
# boss 死亡转场/复活动画时伤害条会消失数秒，阈值太低会误判成"等待进入战斗"
FAIL_FRAMES = 30
# 警告条出现后多少秒闭眼 -> 重置目标基准为当时伤害值
WARN_DELAY_SEC = 10.0
# 连续多少帧读数变小才判定为真重开（否则视为 OCR 抖动，不认）
REOPEN_FRAMES = 5
# 新一局信号必须连续多帧确认，避免单帧 OCR 误读（如把 2.39兆(97%) 读成 0(0%)）
# 就把目标打回 7700；只要当前伤害还在实时显示，就不认新一局。
ZERO_FRAMES = 3       # 连续 3 帧读到 0(0%) 才判定开局（默认 0.4s，约 1.2s）
OUTSIDE_FRAMES = 3    # 连续 3 帧检测离开 boss 房间才判定（避免特效单帧遮挡血条）


def load_cfg():
    cfg = {}
    if os.path.exists(CFG_PATH):
        try:
            cfg = json.load(open(CFG_PATH, encoding="utf-8"))
        except Exception:
            pass
    return cfg


def save_hud_pos(x, y):
    cfg = load_cfg()
    cfg[POS_KEY] = [int(x), int(y)]
    json.dump(cfg, open(CFG_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=2)


def resolve_adb(cfg):
    """和 start.py 一样：config 里 adb 为空时自动探测。"""
    c = dict(cfg)
    if not c.get("adb"):
        try:
            import autodetect
            adb_path, device, _ = autodetect.detect(log=lambda *a: None)
            c["adb"] = adb_path
            c["device"] = device
        except Exception as e:
            raise RuntimeError("自动探测adb失败:%s" % e)
    return c


def grabber(cfg, digits_box, interval, q, stop):
    """后台线程：循环抓屏 + 识别，把结果放进队列。"""
    import autoplay as A
    try:
        cfg = resolve_adb(cfg)
    except Exception as e:
        q.put(("err", str(e)[:80]))
        return
    adb = A.ADB(cfg)
    try:
        adb.connect()
    except Exception as e:
        q.put(("err", "adb连接失败:%s" % e))
        return
    was_masked = False
    warn_prev = False
    was_outside = False
    outside_streak = 0       # 连续检测到「离开 boss 房间」的帧数
    zero_streak = 0          # 连续检测到 0(0%) 的帧数
    warn_deadline = None     # 警告条出现后 10 秒的重置时刻
    while not stop.is_set():
        t0 = time.time()
        now = time.time()
        try:
            frame = adb.capture()
            # 【最高优先级】复活/死亡遮罩：整图变暗（顶部血条也随之消失），
            # 若不先拦截，会被 detect_outside_boss 误判成「离开 boss 房间」而
            # 归零目标、显示「等待进入战斗」。复活是同一局的暂停，只冻结显示。
            revived = D.detect_revive_mask(frame)
            if revived:
                was_masked = True
                zero_streak = 0
                outside_streak = 0     # 复活期间清空离开计数，避免误判
                was_outside = False
                q.put(("masked",))
                dt = time.time() - t0
                stop.wait(max(0.05, interval - dt))
                continue
            if was_masked:
                # 遮罩刚消失：多等一帧让画面稳定，避免残留暗场/转场动画误读
                was_masked = False
                q.put(("masked",))
                dt = time.time() - t0
                stop.wait(max(0.05, interval - dt))
                continue
            # 离开 boss 房间（顶部时间/boss血条消失）-> 新一局，目标归零
            # 必须连续 OUTSIDE_FRAMES 帧确认，避免技能特效单帧遮住血条误判。
            outside = D.detect_outside_boss(frame)
            outside_streak = outside_streak + 1 if outside else 0
            if outside_streak >= OUTSIDE_FRAMES and not was_outside:
                q.put(("newround",))
                warn_prev = False
                warn_deadline = None
                zero_streak = 0
            was_outside = outside_streak >= OUTSIDE_FRAMES
            if was_outside:
                continue   # 不在 boss 房间，不做 OCR/警告检测
            # 警告条上升沿 -> 10 秒后重置目标基准
            warn_now = D.detect_warn_banner(frame)
            if warn_now and not warn_prev:
                warn_deadline = now + WARN_DELAY_SEC
                q.put(("warn",))
            warn_prev = warn_now
            if warn_deadline is not None and now >= warn_deadline:
                warn_deadline = None
                q.put(("reset",))
            # 数字框按实际帧尺寸等比缩放（基准 1280x720），适配雷电任意横屏分辨率。
            # 雷电默认可能是 720x1280 竖屏或 1920x1080，固定绝对坐标会完全错位。
            fh, fw = frame.shape[:2]
            if digits_box is not None:
                # 命令行显式给了框：抓屏用绝对坐标
                cur, txt, _ = D.recognize_damage(frame, digits_box, absolute=True)
            else:
                bx1, by1, bx2, by2 = DIGITS_BOX_LIVE
                sx, sy = fw / 1280.0, fh / 720.0
                live_box = (int(bx1 * sx), int(by1 * sy), int(bx2 * sx), int(by2 * sy))
                cur, txt, _ = D.recognize_damage(frame, live_box, absolute=True)
            # 关键防护：当前伤害还在实时显示（读到了有效值），就否决 0(0%)
            # 新一局判定——单帧把 2.39兆(97%) 误读成 0(0%) 不再打回目标。
            if cur is not None and cur > 0:
                zero_streak = 0
            elif D.detect_zero_damage(txt):
                zero_streak += 1
                if zero_streak >= ZERO_FRAMES:
                    q.put(("newround",))
                    warn_prev = False
                    warn_deadline = None
                    zero_streak = 0
            else:
                zero_streak = 0
            q.put(("val", cur, txt))
        except Exception as e:
            q.put(("err", str(e)[:60]))
        dt = time.time() - t0
        stop.wait(max(0.05, interval - dt))


def build_gui(args, cfg, stop, q):
    import tkinter as tk

    root = tk.Tk()
    root.title("伤害HUD")
    # 置顶 + 半透明 + 无边框（可拖拽）
    root.attributes("-topmost", True)
    root.attributes("-alpha", 0.82)
    root.overrideredirect(True)

    px, py = cfg.get(POS_KEY, DEFAULT_POS)
    root.geometry("+%d+%d" % (int(px), int(py)))

    frm = tk.Frame(root, bg="#101014", padx=12, pady=8,
                   highlightbackground="#3a3a44", highlightthickness=1)
    frm.pack()
    var_cur = tk.StringVar(value="当前伤害：识别中…")
    var_target = tk.StringVar(value="目标：%s" % D.fmt_amount(args.step))
    var_rem = tk.StringVar(value="还差 %s" % D.fmt_amount(args.step))
    l1 = tk.Label(frm, textvariable=var_cur, fg="#ffffff",
                  font=("PingFang SC", 13), bg="#101014")
    l1.pack(anchor="w")
    l2 = tk.Label(frm, textvariable=var_target, fg="#8fd0ff",
                  font=("PingFang SC", 14, "bold"), bg="#101014")
    l2.pack(anchor="w")
    l2b = tk.Label(frm, textvariable=var_rem, fg="#ffeb50",
                   font=("PingFang SC", 16, "bold"), bg="#101014")
    l2b.pack(anchor="w")
    l3 = tk.Label(frm, text="中键重置目标 · 拖动移动 · 右键退出", fg="#888888",
                  font=("PingFang SC", 9), bg="#101014")
    l3.pack(anchor="w")

    state = {"x": 0, "y": 0}

    def on_drag_start(e):
        state["x"] = e.x
        state["y"] = e.y

    def on_drag(e):
        x = root.winfo_pointerx() - state["x"]
        y = root.winfo_pointery() - state["y"]
        root.geometry("+%d+%d" % (x, y))

    def on_drop(e):
        save_hud_pos(root.winfo_x(), root.winfo_y())

    def quit_app(e=None):
        stop.set()
        root.destroy()

    for w in (frm, l1, l2, l2b, l3):
        w.bind("<ButtonPress-1>", on_drag_start)
        w.bind("<B1-Motion>", on_drag)
        w.bind("<ButtonRelease-1>", on_drop)
    root.bind("<Button-3>", quit_app)     # 右键退出
    root.protocol("WM_DELETE_WINDOW", quit_app)

    stage = {"base": 0.0, "last": None, "last_cur": None,
             "fails": 0, "warn_deadline": None, "drop_frames": 0}
    # 基准初始为 0：开局目标固定 = 7700（不随第一帧伤害浮动）。
    # 只有 boss 闭眼(reset)/中键才把基准设为当时伤害；真重开则归零。
    # 字段：滚动基准 / 最近显示 / 最近有效值 / 连续失败帧数 / 警告倒计时 / 连续变小帧数

    def reset_target():
        """把基准设为当前伤害，目标重新 = 当前 + 7700 亿。"""
        stage["warn_deadline"] = None
        cur = stage.get("last_cur")
        if cur is None:
            var_rem.set("等待伤害数据以重置目标")
            return
        stage["base"] = cur
        show_current(cur, cur + args.step, args.step)

    def manual_reset(e=None):
        """中键：立即重置目标（手动兜底）。"""
        reset_target()

    def show_current(cur, target, remain):
        """按统一格式刷新三行。"""
        cur_s = "当前伤害：%s" % D.fmt_amount(cur)
        tgt_s = "目标：%s" % D.fmt_amount(target)
        # 达标后差距固定为「已达成」，不再随伤害增长跳动；等 boss 闭眼才重置
        rem_s = "已达成（等闭眼重置）" if remain <= 0 else ("还差 %s" % D.fmt_amount(remain))
        # 警告倒计时：在当前行加后缀提示
        if stage.get("warn_deadline") and time.time() < stage["warn_deadline"]:
            left = int(stage["warn_deadline"] - time.time()) + 1
            cur_s += "（%ds后重置）" % left
        var_cur.set(cur_s)
        var_target.set(tgt_s)
        var_rem.set(rem_s)
        stage["last"] = (cur_s, tgt_s, rem_s)

    def poll():
        # 一次性事件(reset/warn/err)必须全部收集，不能被后面的 val 覆盖丢弃；
        # val 只取最后一条用于显示。
        latest = None
        got_reset = got_warn = got_newround = got_masked = False
        got_err = None
        while True:
            try:
                msg = q.get_nowait()
            except queue.Empty:
                break
            if msg[0] == "reset":     got_reset = True
            elif msg[0] == "warn":    got_warn = True
            elif msg[0] == "newround": got_newround = True
            elif msg[0] == "masked":  got_masked = True
            elif msg[0] == "err":     got_err = msg
            else:                     latest = msg   # val
        if got_masked:
            # 复活遮罩：冻结上次显示、清零失败计数，绝不弹「等待进入战斗」、不动目标。
            # 复活是同一局的暂停，不是新一局/离开战斗。
            stage["fails"] = 0
            stage["drop_frames"] = 0
            if stage["last"]:
                var_cur.set(stage["last"][0])
                var_target.set(stage["last"][1])
                var_rem.set(stage["last"][2])
        elif got_newround:
            # 新一局（0(0%) 或离开 boss 房间）：目标归零回 7700
            stage["base"] = 0.0
            stage["last_cur"] = None
            stage["drop_frames"] = 0
            stage["warn_deadline"] = None
            stage["fails"] = 0
            var_cur.set("当前伤害：?")
            var_target.set("目标：%s" % D.fmt_amount(args.step))
            var_rem.set("等待进入战斗")
        if got_warn:
            stage["warn_deadline"] = time.time() + WARN_DELAY_SEC
        if got_reset:
            # 到点（boss闭眼）：重置目标为当前伤害 + 7700 亿
            reset_target()
        if got_err is not None:
            var_cur.set("抓屏异常")
            var_target.set("目标：?")
            var_rem.set(got_err[1])
        if latest:
            if latest[0] == "masked":
                # 复活遮罩：静默冻结当前/目标/差距，不加任何提示文字
                pass
            elif latest[0] == "val":
                cur, txt = latest[1], latest[2]
                if cur is not None:
                    prev = stage.get("last_cur")
                    # 累计伤害只增不减（重开除外）。若此前已是兆级、这一帧突然
                    # 掉到亿级且恰好差 10000 倍，判定为 OCR 把「兆」读成「亿」，还原。
                    if (prev is not None and prev >= 10000.0 and cur < prev * 0.5
                            and cur < 10000.0):
                        restored = cur * 10000.0
                        if prev * 0.5 <= restored <= prev * 2.0:
                            cur = restored
                    # 累计伤害只增不减：任何读小都是 OCR 抖动/单位误读，一律沿用
                    # 上次值。绝不因"连续变小"自动归零——兆级正常抖动(203→202→
                    # 201兆)曾连读5帧略小被误判重开，目标从 2.03兆弹回 7700。
                    # 真重开只由显式信号触发：0(0%)连续3帧 / 离开boss房间连续3帧
                    # (newround)、闭眼(reset)、中键。伤害还在显示就不动目标。
                    if prev is not None and cur < prev:
                        cur = prev                   # 读小一律沿用，不判重开
                    # 【暴涨保护】满屏粉色飘字会飘过伤害框，某一帧被读成 4198兆
                    # (=41.98兆)这类巨值。累计伤害 0.4s 内不可能涨几倍，单帧
                    # 跳到 prev 的 3 倍以上一律判为飘字误读、沿用上次值。
                    if (prev is not None and prev > 0 and cur > prev * 3.0):
                        cur = prev
                    stage["drop_frames"] = 0
                    stage["last_cur"] = cur
                if cur is None:
                    # 单帧 OCR 失败很常见（boss死亡转场/特效遮挡），期间冻结上次
                    # 数值、不清空、不加后缀，避免 HUD 乱跳；只有连续失败超过
                    # FAIL_FRAMES（真离开战斗）才提示"等待进入战斗"。
                    stage["fails"] += 1
                    if stage["fails"] >= FAIL_FRAMES:
                        cur_s, tgt_s, rem_s = "当前伤害：?", "目标：?", "等待进入战斗"
                    elif stage["last"]:
                        cur_s, tgt_s, rem_s = stage["last"]
                    else:
                        cur_s, tgt_s, rem_s = "当前伤害：?", "目标：?", "等待进入战斗"
                    var_cur.set(cur_s)
                    var_target.set(tgt_s)
                    var_rem.set(rem_s)
                else:
                    stage["fails"] = 0
                    # 目标锁定：达到后不自动跳档。base 只在三类显式信号改变：
                    # newround(0(0%)/离开房间连续3帧)->归零；闭眼(reset)/中键->
                    # 设为当前伤害。读小/抖动绝不改 base。
                    base = stage.get("base")
                    if base is None:
                        base = 0.0
                    stage["base"] = base
                    target = base + args.step
                    show_current(cur, target, target - cur)
        root.after(150, poll)

    # 中键重置目标（放在函数定义之后绑定）
    for w in (frm, l1, l2, l2b, l3):
        w.bind("<Button-2>", manual_reset)

    root.after(150, poll)
    return root


def main():
    ap = argparse.ArgumentParser(description="实时伤害HUD（置顶悬浮窗）")
    ap.add_argument("--target", type=float, default=7700.0, help="（兼容旧参数）每档步长用 --step，默认 7700")
    ap.add_argument("--step", type=float, default=7700.0,
                    help="每档目标增量（亿），满一档自动切下一个。默认 7700")
    ap.add_argument("--interval", type=float, default=0.4, help="识别间隔秒，默认 0.4")
    ap.add_argument("--digits-box", nargs=4, type=int, metavar=("x1", "y1", "x2", "y2"),
                    help="数字段坐标（参考图993x597坐标系），默认 204 184 255 210")
    args = ap.parse_args()
    # 未显式给 --step 时，沿用 --target 的值（兼容旧用法）
    if args.step == 7700.0 and args.target != 7700.0:
        args.step = args.target

    digits_box = tuple(args.digits_box) if args.digits_box else None
    cfg = load_cfg()

    q = queue.Queue()
    stop = threading.Event()
    t = threading.Thread(target=grabber, args=(cfg, digits_box, args.interval, q, stop),
                         daemon=True)
    t.start()

    root = build_gui(args, cfg, stop, q)
    try:
        root.mainloop()
    finally:
        stop.set()


if __name__ == "__main__":
    main()

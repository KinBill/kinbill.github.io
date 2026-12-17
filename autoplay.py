#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
守护星座 · 模拟器自动操作脚本（雷电9 / MuMu模拟器 Pro）

完整链路：
  ADB 抓屏 -> 自动定位棋盘 -> OCR 识别数字 -> 求解最优分组 -> 逐组长按拖动 -> 循环
  用户点「重新开始」后：等待倒计时结束 -> 识别新棋盘 -> 重新求解并连线
  活动页出现「入场」按钮时：自动点击进入（可用 auto_start=false 关闭）

运行前：
  1. pip install opencv-python numpy
  2. 模拟器开启 ADB：雷电 127.0.0.1:5555；MuMu Pro 用自带 adb，端口见 mumutool info all
  3. 把 config.json 的 adb/device 配好
  4. 把游戏切到「守护星座」棋盘界面，不要再动鼠标

用法：
  python autoplay.py calibrate   # 标定：截图并识别，生成核对图 + 自动检测棋盘边界
  python autoplay.py run          # 持续跑；点「重新开始」后会自动识别新棋盘并重新连线
  python autoplay.py once         # 只做一局，跑完停
  python autoplay.py test-swipe   # 触摸自检：在棋盘上划一条线，验证注入是否生效

坐标约定：ADB 抓屏是纯游戏画面（不含模拟器标题栏/边框），分辨率即抓屏分辨率。
"""
import os, sys, io, re, json, time, base64, subprocess, argparse
import cv2
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))

# 打包成 onefile exe 后，__file__ 在临时解压目录(_MEIPASS)，里面是 --add-data 带的资源；
# 而 exe 自身所在目录（APP_DIR）用于放置可编辑的 config.json。
def _app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.argv[0]))
    return HERE


APP_DIR = _app_dir()
TPL_PATH = os.path.join(HERE, "digit_templates.json")   # 数字模板：随包内置
# 配置：优先用 exe/脚本同目录的 config.json（用户可改），否则用内置那份
CFG_PATH = os.path.join(APP_DIR, "config.json")
if not os.path.exists(CFG_PATH):
    CFG_PATH = os.path.join(HERE, "config.json")

BONUS = {2: 0, 3: 1, 4: 1, 5: 2, 6: 2, 7: 3, 8: 4, 9: 5, 10: 6}
ROWS, COLS = 10, 13


# ---------------------------------------------------------------- 配置
DEFAULT_CFG = {
    "adb": "adb",                       # adb 可执行文件；填绝对路径更稳妥
    "device": "127.0.0.1:5555",         # 雷电第一个实例；第二个是 127.0.0.1:5557 依此类推
    "input_mode": "auto",               # auto / motionevent / swipe
    "capture_raw": True,                # raw 抓屏比 PNG 快近一倍；设备不支持时自动回退 PNG
    "board_poll_ms": 250,               # 等待棋盘时的轮询间隔毫秒（越小开局识别越快）
    "interp_steps": 2,                  # 相邻两格间插值的 MOVE 点数（越少越快；2 仍连续，1 最快但可能被判瞬移）
    "swipe_step_ms": 6,                 # 相邻两点的间隔毫秒（越小越快）
    "group_gap_ms": 50,                 # 组与组之间的停顿
    "down_hold_ms": 18,                 # 按下后到第一个移动的停顿
    "up_hold_ms": 18,                   # 最后一个移动到松开的停顿
    "verify_after_group": True,         # 每组后重新抓屏核对棋盘变化
    "auto_start": True,                 # 活动页出现"入场"按钮时自动点击
    "auto_skip_tutorial": True,         # 点入场后的教程弹窗自动再点一次跳过（中央任意处）
    "start_wait_sec": 20,               # 等待棋盘/活动页的最长秒数
    "max_rounds": 60,                   # 最多连多少组，防止死循环
    "solver_time_limit": 20,            # 求解器最长思考秒数
    "board_region": None,               # 标定后自动写入：{x,y,w,h} 相对比例(0~1)
    "screen_w": None, "screen_h": None,
}


def load_cfg():
    cfg = dict(DEFAULT_CFG)
    if os.path.exists(CFG_PATH):
        cfg.update(json.load(open(CFG_PATH, encoding="utf-8")))
    return cfg


def save_cfg(cfg):
    json.dump(cfg, open(CFG_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=2)


# 注入方式相关字段：记忆/切换模式时只写这些，绝不动 adb/device（避免把串号带给别人）
INPUT_KEYS = ("input_mode", "interp_steps", "swipe_step_ms",
              "down_hold_ms", "up_hold_ms", "group_gap_ms")

MODE_LABELS = {
    "auto": "自动检测(推荐)",
    "sendevent": "底层sendevent直连",
    "sendevent90": "底层sendevent旋转90",
    "sendevent270": "底层sendevent旋转270",
    "stable": "单会话连续下发",
    "motionevent": "motionevent 拼接",
    "tap": "逐点点击 tap",
    "swipe": "逐段滑动 swipe",
}


def remember_input_mode(mode_cfg, label=""):
    """把探测到的有效注入方式写回 config.json，下次启动直接沿用。"""
    try:
        cur = {}
        if os.path.exists(CFG_PATH):
            cur = json.load(open(CFG_PATH, encoding="utf-8"))
        for k in INPUT_KEYS:
            if k in mode_cfg:
                cur[k] = mode_cfg[k]
        cur["auto_probe_input"] = False   # 已记住方式，下次不必再逐个探测
        json.dump(cur, open(CFG_PATH, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=2)
        print("[记忆] 已保存生效方式%s到 config.json，下次启动直接沿用"
              % (("（%s）" % label) if label else ""))
        return True
    except Exception as e:
        print("[记忆] 写入 config.json 失败（不影响本次运行）:", e)
        return False


# ---------------------------------------------------------------- 分辨率自适应
# 所有坐标/像素阈值都以 1280x720（横屏抓屏）为标定基准。
# 别人的模拟器可能是 1920x1080 等，按比例缩放即可；16:9 的游戏画面缩放后完全一致。
REF_W, REF_H = 1280, 720


def res_scale(frame):
    """返回 (sx, sy) = 实际帧相对标定基准的缩放比。1280x720 时为 (1.0, 1.0)。"""
    H, W = frame.shape[:2]
    return W / float(REF_W), H / float(REF_H)


def scale_box(box, frame):
    """把标定基准下的 [cx,cy,w,h]（或 [x,y]）按实际帧尺寸缩放。"""
    sx, sy = res_scale(frame)
    if len(box) >= 4:
        return [box[0] * sx, box[1] * sy, box[2] * sx, box[3] * sy]
    return [box[0] * sx, box[1] * sy]


# ---------------------------------------------------------------- ADB
class ADB:
    def __init__(self, cfg):
        self.adb = cfg["adb"]
        self.dev = cfg["device"]
        self.prefix = [self.adb, "-s", self.dev]
        # raw 抓屏比 PNG 快近一倍（0.16s vs 0.30s），开局循环每帧都抓屏，收益明显。
        # 设备不支持时自动回退 PNG。设 capture_raw:false 可强制用 PNG。
        self.capture_raw = cfg.get("capture_raw", True)

    def _run(self, args, timeout=20, binary=False):
        cmd = self.prefix + args
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        if binary:
            return p.stdout, p.returncode, p.stderr.decode("utf-8", "ignore")
        return p.stdout.decode("utf-8", "ignore").strip(), p.returncode, p.stderr.decode("utf-8", "ignore")

    def connect(self):
        # 本地串号(emulator-5554 等)本来就在 adb server 里，不能也不必 connect，
        # 否则 adb 会把 "emulator-5554" 当主机名解析，报 cannot resolve hostname 的吓人错误。
        if self.dev.startswith("emulator-"):
            out, rc, err = "", 0, ""
        else:
            out, rc, err = self._run(["connect", self.dev], timeout=15)
            info = (out + " " + err).strip()
            if info:
                print("[ADB]", info)
        # 校验设备在线
        out, rc, _ = self._run(["get-state"], timeout=10)
        if "device" not in out:
            raise RuntimeError("设备未连接: " + out + " " + err)
        return True

    def screen_size(self):
        out, rc, err = self._run(["shell", "wm", "size"])
        m = re.search(r"(\d+)x(\d+)", out)
        if not m:
            raise RuntimeError("无法获取分辨率: " + out + " " + err)
        return int(m.group(1)), int(m.group(2))

    def android_version(self):
        out, rc, _ = self._run(["shell", "getprop", "ro.build.version.release"])
        return out.strip()

    def capture(self):
        # 优先 raw 抓屏：screencap 不带 -p 输出 [w:4][h:4][RGBA]，省去 PNG 编解码，
        # 实测 0.16s vs PNG 0.30s，开局等待循环每帧都抓屏，提速明显。
        # 若 raw 输出异常则回退 PNG。
        use_raw = getattr(self, "capture_raw", True)
        if use_raw:
            try:
                data, rc, err = self._run(["exec-out", "screencap"], timeout=25, binary=True)
                if data and len(data) >= 8:
                    w = int.from_bytes(data[0:4], "little")
                    h = int.from_bytes(data[4:8], "little")
                    need = w * h * 4
                    if 0 < w <= 4096 and 0 < h < 4096 and len(data) >= 8 + need:
                        rgba = np.frombuffer(data[8:8 + need], dtype=np.uint8).reshape(h, w, 4)
                        return cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGR)
            except Exception:
                pass
            # raw 失败 -> 本次及以后回退 PNG
            self.capture_raw = False
        # PNG 兜底（Windows 下 adb 可能把 \n 变 \r\n，需修正 PNG 头）
        data, rc, err = self._run(["exec-out", "screencap", "-p"], timeout=25, binary=True)
        if not data:
            raise RuntimeError("抓屏失败: " + err)
        sig = b"\x89PNG\r\n\x1a\n"
        pos = data.find(sig)
        if pos < 0:
            data2 = data.replace(b"\r\n", b"\n")
            pos = data2.find(sig)
            if pos < 0:
                raise RuntimeError("抓屏数据不是有效 PNG (前16字节 %s)" % data[:16])
            data = data2
        data = data[pos:]
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            raise RuntimeError("PNG 解码失败")
        return img

    def tap(self, x, y):
        self._run(["shell", "input", "tap", str(int(x)), str(int(y))])

    def swipe(self, x1, y1, x2, y2, ms=200):
        self._run(["shell", "input", "swipe", str(int(x1)), str(int(y1)), str(int(x2)), str(int(y2)), str(int(ms))])

    def _shell_script(self, script):
        self._run(["shell", script], timeout=30)

    def draw_path(self, points, cfg):
        """沿给定屏幕像素点，长按起点 -> 依次移动 -> 松开。"""
        pts = [(int(x), int(y)) for x, y in points]
        if len(pts) < 2:
            return
        mode = cfg.get("input_mode", "auto")
        if mode == "auto":
            # Android9(雷电9)没有 input motionevent；逐段 swipe 只会高亮不消除。
            # 优先用底层 sendevent 画真正连续的手势（唯一能在 Android9 上连成线的办法）。
            if self._supports_motionevent():
                mode = "motionevent"
            elif self._touch_info():
                mode = "sendevent"
            else:
                mode = "swipe"

        if mode in ("sendevent", "sendevent90", "sendevent270"):
            rot = {"sendevent": 0, "sendevent90": 90, "sendevent270": 270}[mode]
            if self.draw_sendevent(pts, cfg, rot):
                return
            # sendevent 不可用（无 root / 找不到触摸设备）时回退到逐段 swipe
            mode = "swipe"

        if mode == "tap":
            # 逐点点击：用兼容性最好的 input tap（已验证在雷电9上生效）。
            # 部分连线消除游戏支持「点起点→依次点相邻格」的点选式连线。
            # 作为自适应探测的候选之一，专门对付 motionevent 失效的机型。
            for (x, y) in pts:
                self._run(["shell", "input", "tap", str(x), str(y)])
                time.sleep(0.06)
            return

        # 相邻两格之间插值多个 MOVE 点，模拟真实手指滑动，
        # 让游戏把整条路径识别为一次连续拖拽，而非瞬移。
        interp = max(1, int(cfg.get("interp_steps", 4)))
        move_pts = []
        for a, b in zip(pts, pts[1:]):
            for s in range(1, interp + 1):
                t = s / interp
                move_pts.append((int(a[0] + (b[0] - a[0]) * t),
                                 int(a[1] + (b[1] - a[1]) * t)))
        step_ms = float(cfg.get("swipe_step_ms", 10))
        hold_d = float(cfg.get("down_hold_ms", 25)) / 1000.0
        hold_u = float(cfg.get("up_hold_ms", 25)) / 1000.0

        if mode in ("stable", "motionevent"):
            # 关键：DOWN/MOVE/UP 必须拼成一条 shell 脚本、在一次 adb shell 会话里
            # 连续执行，系统才会把它们当成同一次手势。逐条独立下发(每次都是新会话)
            # 会让手势被拆散，表现就是"棋盘纹丝不动、连高亮都没有"。
            # 间隔也不能太小：低于一帧(~16ms)时游戏采样不到中间 MOVE，路径会断在
            # 起点附近(表现是"只高亮两三格")。取 >=20ms，默认约 28ms。
            step_ms = max(20.0, step_ms)
            step = step_ms / 1000.0
            cmds = ["input motionevent DOWN %d %d" % pts[0]]
            if hold_d > 0:
                cmds.append("sleep %.3f" % hold_d)
            for (x, y) in move_pts:
                cmds.append("input motionevent MOVE %d %d" % (x, y))
                cmds.append("sleep %.3f" % step)
            if hold_u > 0:
                cmds.append("sleep %.3f" % hold_u)
            cmds.append("input motionevent UP %d %d" % pts[-1])
            self._shell_script("; ".join(cmds))
        else:
            # 退化方案：逐段 swipe（部分路径会被判成多次，成功率低，仅作兜底）
            for a, b in zip(pts, pts[1:]):
                self.swipe(a[0], a[1], b[0], b[1], max(60, cfg.get("swipe_step_ms", 30) * 3))

    _me_cache = None
    _touch_cache = None  # None=未探测；False=不可用；tuple=可用

    def _supports_motionevent(self):
        if ADB._me_cache is not None:
            return ADB._me_cache
        # 不要只执行 "input motionevent"：Android 12 的 help 在 stderr，
        # 且无参数调用会抛异常，MuMu Pro 会被误判为不支持。
        out, rc, err = self._run(["shell", "input"], timeout=10)
        text = (out or "") + "\n" + (err or "")
        ok = "motionevent" in text.lower()
        ADB._me_cache = ok
        return ok

    # ---- 底层 sendevent 连续手势（雷电9/Android9 无 motionevent 时的正解）----
    def _touch_info(self):
        """解析 getevent -il，返回 (设备节点, xmax, ymax)；失败返回 None。
        需要 root（雷电/MuMu 的 adb shell 默认 root）。"""
        if ADB._touch_cache is not None:
            return ADB._touch_cache if ADB._touch_cache is not False else None
        result = None
        try:
            out, rc, err = self._run(["shell", "getevent", "-il"], timeout=10)
            text = (out or "") + "\n" + (err or "")
            node = None
            xmax = ymax = None
            for ln in text.splitlines():
                s = ln.strip()
                m = re.search(r"add device\s+\d+:\s*(/dev/input/event\d+)", s)
                if m:
                    # 进入新设备块：若上一块已收集到 X/Y，就用它
                    if node and xmax and ymax:
                        result = (node, xmax, ymax)
                        break
                    node = m.group(1)
                    xmax = ymax = None
                    continue
                # 形如: 0035 : value ... min 0 max 1279 ...   (0x35=ABS_MT_POSITION_X)
                if "0x35" in s or re.search(r"\b0035\b", s):
                    mm = re.search(r"max\s+(\d+)", s)
                    if mm:
                        xmax = int(mm.group(1))
                if "0x36" in s or re.search(r"\b0036\b", s):
                    mm = re.search(r"max\s+(\d+)", s)
                    if mm:
                        ymax = int(mm.group(1))
            if node and xmax and ymax and result is None:
                result = (node, xmax, ymax)
        except Exception:
            result = None
        ADB._touch_cache = result if result else False
        return result

    def draw_sendevent(self, points, cfg, rotate=0):
        """用底层 sendevent 在触摸设备上画一条连续轨迹（DOWN->MOVE..->UP 同会话）。
        rotate: 0 直连 / 90 / 270，用来适配 wm size 竖屏但游戏横屏的坐标旋转。
        返回 True 表示命令已下发。"""
        info = self._touch_info()
        if not info:
            return False
        node, dev_w, dev_h = info
        W = float(cfg.get("screen_w") or 1280)
        H = float(cfg.get("screen_h") or 720)

        def to_dev(x, y):
            tx = x / W if W else 0.0
            ty = y / H if H else 0.0
            if rotate == 90:      # 设备竖屏、画面横屏：顺/逆时针两种，交给探测挑对的
                dx, dy = dev_w * ty, dev_h * (1.0 - tx)
            elif rotate == 270:
                dx, dy = dev_w * (1.0 - ty), dev_h * tx
            else:
                dx, dy = dev_w * tx, dev_h * ty
            return int(max(0, min(dev_w, dx))), int(max(0, min(dev_h, dy)))

        pts = [to_dev(x, y) for x, y in points]
        # 相邻格之间插值，避免被判成瞬移
        interp = max(1, int(cfg.get("interp_steps", 2)))
        move_pts = []
        for a, b in zip(pts, pts[1:]):
            for s in range(1, interp + 1):
                t = s / float(interp)
                move_pts.append((int(a[0] + (b[0] - a[0]) * t),
                                 int(a[1] + (b[1] - a[1]) * t)))
        step = max(0.020, float(cfg.get("swipe_step_ms", 20)) / 1000.0)

        def se(t, c, v):
            return "sendevent %s %d %d %d" % (node, t, c, int(v))

        # ABS_MT_SLOT=0(0x2f=47) / TRACKING_ID(0x39=57) / X(0x35=53) / Y(0x36=54)
        # BTN_TOUCH(0x14a=330, type 1) / SYN_REPORT(type 0 code 0)
        cmds = [se(3, 47, 0), se(3, 57, 1),
                se(3, 53, pts[0][0]), se(3, 54, pts[0][1]),
                se(1, 330, 1), se(0, 0, 0)]
        for (x, y) in move_pts:
            cmds += [se(3, 53, x), se(3, 54, y), se(0, 0, 0), "sleep %.3f" % step]
        cmds += [se(3, 57, -1), se(1, 330, 0), se(0, 0, 0)]
        self._shell_script("; ".join(cmds), timeout=30)
        return True


def input_diagnostics(adb):
    """打印本机触控注入能力，用于远程确诊。所有命令无副作用（DOWN 立即 UP，坐标 1,1）。"""
    print()
    print("===== 触控注入诊断（请把整段截图发回）=====")
    try:
        o, rc, err = adb._run(["shell", "getprop", "ro.build.version.release"], timeout=8)
        print("Android 版本:", (o or "").strip() or "(空)")
        o, rc, err = adb._run(["shell", "getprop", "ro.product.model"], timeout=8)
        print("机型:", (o or "").strip() or "(空)")
    except Exception as e:
        print("机型信息失败:", e)
    try:
        w, h = adb.screen_size()
        print("wm size: %dx%d" % (w, h))
        frame = adb.capture()
        hh, ww = frame.shape[:2]
        print("抓屏帧: %dx%d" % (ww, hh))
    except Exception as e:
        print("分辨率失败:", e)
    # input 帮助是否含 motionevent
    try:
        o, rc, err = adb._run(["shell", "input"], timeout=8)
        txt = ((o or "") + "\n" + (err or "")).lower()
        print("input help 含 motionevent:", "motionevent" in txt)
    except Exception as e:
        print("input help 失败:", e)
    tests = [
        ("input motionevent", ["shell", "input", "motionevent", "DOWN", "5", "5"],
         ["shell", "input", "motionevent", "UP", "5", "5"]),
        ("input touchscreen motionevent", ["shell", "input", "touchscreen", "motionevent", "DOWN", "5", "5"],
         ["shell", "input", "touchscreen", "motionevent", "UP", "5", "5"]),
        ("input swipe", ["shell", "input", "swipe", "5", "5", "6", "6", "30"], None),
    ]
    for name, dn, up in tests:
        try:
            o, rc, err = adb._run(dn, timeout=8)
            if up:
                adb._run(up, timeout=8)
            print("  %-30s rc=%d err=%s" % (name, rc, (err or "").strip()[:70]))
        except Exception as e:
            print("  %-30s 异常 %s" % (name, e))
    try:
        o, rc, err = adb._run(["shell", "id"], timeout=8)
        print("id: %s" % (o.strip()[:60]))
        o, rc, err = adb._run(["shell", "getevent", "-il"], timeout=8)
        touches = [ln.strip() for ln in (o + "\n" + err).splitlines()
                   if "ABS_MT_POSITION" in ln]
        print("触摸设备 ABS 行 %d 条:" % len(touches))
        for ln in touches[:6]:
            print("    " + ln[:110])
    except Exception as e:
        print("getevent 失败: %s" % e)
    print("===== 诊断结束 =====")


# ---------------------------------------------------------------- 数字模板
def load_templates():
    raw = json.load(open(TPL_PATH, encoding="utf-8"))
    tpls = {}
    for d, obj in raw.items():
        # 兼容旧 PNG 格式与新 numpy raw 格式
        if isinstance(obj, dict) and "raw" in obj:
            arr = np.frombuffer(base64.b64decode(obj["raw"]), np.uint8)
            tpls[int(d)] = arr.reshape(obj["shape"]).astype(np.uint8)
        else:
            arr = np.frombuffer(base64.b64decode(obj), np.uint8)
            img = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
            tpls[int(d)] = (img > 127).astype(np.uint8)
    return tpls


# ---------------------------------------------------------------- 棋盘定位
def detect_board_region(frame):
    """保留接口：返回覆盖全部数字的边界框 (x,y,w,h)。真正定位靠数字块聚类。"""
    cx, cy = detect_centers(frame)
    if not cx:
        return None
    pad = int(np.mean(np.diff(cx)) * 0.6) if len(cx) > 1 else 20
    x0, x1 = int(min(cx) - pad), int(max(cx) + pad)
    ypad = int(np.mean(np.diff(cy)) * 0.6) if len(cy) > 1 else 20
    y0, y1 = int(min(cy) - ypad), int(max(cy) + ypad)
    return (x0, y0, x1 - x0, y1 - y0)


def _cluster_1d(vals, k, tol_ratio, span):
    """把一维坐标聚类成 k 组，返回每组中心。"""
    tol = max(4.0, span * tol_ratio)
    groups = []
    for v in sorted(vals):
        hit = None
        for g in groups:
            if abs(v - sum(g) / len(g)) < tol:
                hit = g
                break
        if hit is None:
            groups.append([v])
        else:
            hit.append(v)
    groups.sort(key=lambda g: sum(g) / len(g))
    if len(groups) != k:
        return None
    return [sum(g) / len(g) for g in groups]


def detect_centers(frame):
    """自适应检测 13x10 数字网格中心（不依赖棋盘边框/留白）。
    返回 (cx_list, cy_list)，失败返回 ([],[])。"""
    H, W = frame.shape[:2]
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    mask = (gray > 150).astype(np.uint8) * 255

    # 第一遍：原始亮块。适合雷电等数字笔画完整的抓屏。
    n, lab, stats, cent = cv2.connectedComponentsWithStats(mask)
    blobs = []
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if 12 <= area <= frame.size * 0.002 and 6 <= h <= H * 0.06 and 4 <= w <= W * 0.04:
            blobs.append((cent[i][0], cent[i][1]))
    if len(blobs) >= ROWS * COLS * 0.8:
        xs = [b[0] for b in blobs]
        ys = [b[1] for b in blobs]
        cx = _cluster_1d(xs, COLS, 0.055, W)
        cy = _cluster_1d(ys, ROWS, 0.055, H)
        if cx is not None and cy is not None:
            return cx, cy

    # 第二遍：MuMu Pro 的数字会被拆成多个小亮块，先做闭合再聚类。
    # 右侧信息栏也含文字，棋盘固定位于画面左侧，按 x 排除右侧面板。
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    n, lab, stats, cent = cv2.connectedComponentsWithStats(closed)
    blobs = []
    min_area = max(20, int(frame.size * 0.00003))
    max_area = frame.size * 0.002
    min_h, max_h = 8, min(50, int(H * 0.08))
    min_w, max_w = 3, min(40, int(W * 0.05))
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if x > W * 0.72:
            continue
        if min_area <= area <= max_area and min_h <= h <= max_h and min_w <= w <= max_w:
            blobs.append((cent[i][0], cent[i][1]))

    if len(blobs) < ROWS * COLS * 0.8:
        return [], []
    xs = [b[0] for b in blobs]
    ys = [b[1] for b in blobs]
    cx = _cluster_1d(xs, COLS, 0.04, W)
    cy = _cluster_1d(ys, ROWS, 0.04, H)
    if cx is None or cy is None:
        return [], []
    return cx, cy


def grid_centers(frame, region=None):
    """优先用数字块检测；失败时回退到区域均分。"""
    cx, cy = detect_centers(frame)
    if cx:
        return cx, cy
    if region:
        x, y, w, h = region
        cx = [x + (c + 0.5) * w / COLS for c in range(COLS)]
        cy = [y + (r + 0.5) * h / ROWS for r in range(ROWS)]
        return cx, cy
    return [], []


# ---------------------------------------------------------------- 数字识别
def recognize_grid(frame, cx, cy, tpls):
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    H, W = gray.shape
    grid = [[0] * COLS for _ in range(ROWS)]
    conf = [[0.0] * COLS for _ in range(ROWS)]
    step = (cx[1] - cx[0]) if COLS > 1 and cx[1] > cx[0] else 44
    # 模板是用 ±24 × ±30 的小窗口提取的，识别必须用同样的窗口，
    # 否则会框进相邻数字导致误判（尤其底行）。按格子间距缩放以适配不同分辨率。
    scale = step / 107.0
    hx = max(8, int(round(24 * scale)))
    hy = max(10, int(round(30 * scale)))
    for r in range(ROWS):
        for c in range(COLS):
            gx, gy = int(round(cx[c])), int(round(cy[r]))
            # 用 pad 方式取 patch，边界格子也能拿到完整窗口
            x0, x1 = gx - hx, gx + hx
            y0, y1 = gy - hy, gy + hy
            px0, py0 = max(0, x0), max(0, y0)
            px1, py1 = min(W, x1), min(H, y1)
            patch = np.zeros((y1 - y0, x1 - x0), dtype=np.uint8)
            if px1 > px0 and py1 > py0:
                patch[py0 - y0:py1 - y0, px0 - x0:px1 - x0] = gray[py0:py1, px0:px1]
            mask = (patch > 150).astype(np.uint8)
            ys, xs = np.where(mask)
            if len(xs) < 6:
                grid[r][c] = 0
                continue
            sub = mask[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
            sub = cv2.resize(sub, (24, 28), interpolation=cv2.INTER_AREA)
            best_d, best_s = 0, -1
            for d, t in tpls.items():
                score = (sub == t).mean()
                if score > best_s:
                    best_s, best_d = score, d
            grid[r][c] = best_d
            conf[r][c] = best_s
    return grid, conf


# ---------------------------------------------------------------- 求解器
def gen_paths(val, nb):
    N = ROWS * COLS
    paths = set()

    def dfs(cur, mask, s, length):
        if s == 10 and length >= 2:
            paths.add(mask)
            return
        if length >= 10:
            return
        for j in nb[cur]:
            if mask >> j & 1:
                continue
            nv = s + val[j]
            if nv > 10:
                continue
            dfs(j, mask | (1 << j), nv, length + 1)

    for i in range(N):
        dfs(i, 1 << i, val[i], 1)
    return list(paths)


def build_neighbors():
    nb = [[] for _ in range(ROWS * COLS)]
    for r in range(ROWS):
        for c in range(COLS):
            i = r * COLS + c
            for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                nr, nc = r + dr, c + dc
                if 0 <= nr < ROWS and 0 <= nc < COLS:
                    nb[i].append(nr * COLS + nc)
    return nb


def solve_grid(grid, time_limit=20):
    """返回最优分组：每组是格子索引列表（追求 bonus 最高）。"""
    val = [grid[r][c] for r in range(ROWS) for c in range(COLS)]
    total = sum(val)
    if total % 10 != 0:
        raise RuntimeError("棋盘总和 %d 不能被10整除，无法全清" % total)
    N = len(val)
    NG = total // 10
    FULL = (1 << N) - 1
    nb = build_neighbors()
    all_paths = gen_paths(val, nb)
    # 只保留本局数字组合合法的路径（生成时已按 val 约束，合法）
    pw = [BONUS[p.bit_count()] for p in all_paths]
    bycell = [[] for _ in range(N)]
    for k, p in enumerate(all_paths):
        m = p
        while m:
            b = m & -m
            i = b.bit_length() - 1
            m ^= b
            bycell[i].append(k)
    for i in range(N):
        bycell[i].sort(key=lambda k: -pw[k])

    # 长度 DP 上界
    NEG = -10 ** 9
    dp = [[NEG] * (N + 1) for _ in range(NG + 1)]
    dp[0][0] = 0
    for g in range(1, NG + 1):
        for c in range(2 * g, min(8 * g, N) + 1):
            for l in range(2, 9):
                if 0 <= c - l <= N and dp[g - 1][c - l] > NEG:
                    dp[g][c] = max(dp[g][c], dp[g - 1][c - l] + BONUS[l])

    best = [-1, None]
    t0 = time.time()
    stopped = [False]

    def dfs(covered, chosen, score):
        if stopped[0]:
            return
        if time.time() - t0 > time_limit:
            stopped[0] = True
            return
        g = len(chosen)
        c = covered.bit_count()
        if score + dp[NG - g][N - c] <= best[0]:
            return
        if covered == FULL:
            if score > best[0]:
                best[0] = score
                best[1] = chosen[:]
            return
        pick, opts, minc = -1, None, 99
        for i in range(N):
            if covered >> i & 1:
                continue
            o = [k for k in bycell[i] if not (all_paths[k] & covered)]
            if len(o) < minc:
                minc, pick, opts = len(o), i, o
                if minc == 0:
                    return
                if minc == 1:
                    break
        for k in opts:
            dfs(covered | all_paths[k], chosen + [k], score + pw[k])

    dfs(0, [], 0)
    if best[1] is None:
        raise RuntimeError("无可行全清方案（时间不足或棋盘异常）")

    groups = []
    for k in best[1]:
        p = all_paths[k]
        cells = [i for i in range(N) if p >> i & 1]
        groups.append(order_path(cells, nb))
    groups.sort(key=len, reverse=True)
    return groups, best[0], stopped[0]


def order_path(cells, nb):
    """把一组格子按相邻关系串成有序路径。"""
    cs = set(cells)

    def dfs(path, left):
        if not left:
            return path
        cur = path[-1]
        for j in nb[cur]:
            if j in left:
                r = dfs(path + [j], left - {j})
                if r:
                    return r
        return None

    for st in cells:
        r = dfs([st], cs - {st})
        if r:
            return r
    return cells


# ---------------------------------------------------------------- 绘制/核对
def draw_debug(frame, grid, region, path=None, name="calibrate_view.png"):
    im = frame.copy()
    x, y, w, h = region
    cv2.rectangle(im, (x, y), (x + w, y + h), (0, 255, 0), 2)
    cx = [x + (c + 0.5) * w / COLS for c in range(COLS)]
    cy = [y + (r + 0.5) * h / ROWS for r in range(ROWS)]
    for r in range(ROWS):
        for c in range(COLS):
            gx, gy = int(cx[c]), int(cy[r])
            cv2.putText(im, str(grid[r][c]), (gx - 8, gy + 7), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 255), 1, cv2.LINE_AA)
    if path:
        pts = [(int(cx[i % COLS]), int(cy[i // COLS])) for i in path]
        for a, b in zip(pts, pts[1:]):
            cv2.line(im, a, b, (0, 255, 255), 2)
    out = os.path.join(HERE, name)
    cv2.imwrite(out, im)
    return out


# ---------------------------------------------------------------- 主流程
def detect_entry_button(frame):
    """检测活动页底部的黄色「入场」按钮，返回 (x,y)；没有则返回 None。"""
    H, W = frame.shape[:2]
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, np.array([15, 90, 140]), np.array([40, 255, 255]))
    # 只看画面下方中间：避开棋盘里的黄色已完成星星/标题装饰
    mask[:int(H * 0.78), :] = 0
    mask[:, :int(W * 0.30)] = 0
    mask[:, int(W * 0.85):] = 0
    sx, sy = res_scale(frame)
    min_area = 3000 * sx * sy
    min_w, min_h, max_h = 120 * sx, 20 * sy, 140 * sy
    n, lab, stats, cent = cv2.connectedComponentsWithStats(mask)
    best = None
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if area >= min_area and w >= min_w and min_h <= h <= max_h:
            if best is None or area > best[0]:
                best = (area, float(cent[i][0]), float(cent[i][1]))
    if best is None:
        return None
    return best[1], best[2]


def countdown_overlay(frame):
    """检测开局中央的大号倒计时数字/动画遮罩，返回 True 表示当前画面不可操作。

    注意：活动页棋盘上散布着黄色/橙色星星装饰（约50x50、面积~1170），
    旧阈值 area>=1000 会把它们误判成倒计时，导致脚本卡在等待分支不点入场、
    不识别棋盘。真正的倒计时是「画面中央、单个更大的数字」，所以收紧为：
    面积更大 + 必须落在水平中央 ±12% + 高度足够大。
    """
    H, W = frame.shape[:2]
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, np.array([10, 100, 140]), np.array([45, 255, 255]))
    roi = np.zeros_like(mask)
    roi[int(H * 0.15):int(H * 0.85), int(W * 0.38):int(W * 0.62)] = 255  # 只保留画面水平中央
    mask = cv2.bitwise_and(mask, roi)
    sx, sy = res_scale(frame)
    min_area, max_area = 2500 * sx * sy, 40000 * sx * sy
    min_h, min_w, max_w = 70 * sy, 20 * sx, 200 * sx
    n, lab, stats, cent = cv2.connectedComponentsWithStats(mask)
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        # 倒计时数字：单个大块，面积/高度明显高于装饰星星
        if min_area <= area <= max_area and h >= min_h and min_w <= w <= max_w:
            return True
    return False


def detect_tutorial_overlay(frame):
    """检测点「入场」后出现的教程弹窗：画面中部左右各一个大色块（左金黄圆、右粉红圆/叉）。

    该弹窗覆盖在棋盘上、底部写着「10秒后，小游戏开始」，必须再点一次中央任意处
    才会进入倒计时。用「左右各一个大面积色块、中心 y 接近、分别位于中线两侧」
    作为特征，普通棋盘（星星装饰面积小且分散）不会同时满足。

    返回 True 表示当前是教程弹窗。
    """
    H, W = frame.shape[:2]
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    roi = np.zeros((H, W), np.uint8)
    roi[int(H * 0.20):int(H * 0.72), int(W * 0.15):int(W * 0.85)] = 255
    yellow = cv2.inRange(hsv, np.array([15, 120, 150]), np.array([40, 255, 255]))
    red = cv2.bitwise_or(
        cv2.inRange(hsv, np.array([0, 90, 140]), np.array([12, 255, 255])),
        cv2.inRange(hsv, np.array([165, 90, 140]), np.array([180, 255, 255])),
    )

    sx, sy = res_scale(frame)
    min_area = 4000 * sx * sy
    k = max(5, int(round(15 * (sx + sy) / 2)))

    def largest(mask):
        m = cv2.bitwise_and(mask, roi)
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((k, k), np.uint8))
        n, lab, stats, cent = cv2.connectedComponentsWithStats(m)
        best = None
        for i in range(1, n):
            x, y, w, h, area = stats[i]
            if area >= min_area and (best is None or area > best[0]):
                best = (area, float(cent[i][0]), float(cent[i][1]))
        return best

    # 活动页有「入场」按钮且散布黄/红星星装饰，也会被上面颜色特征命中；
    # 教程弹窗没有入场按钮，先据此排除，避免误点中央误触。
    if detect_entry_button(frame) is not None:
        return False
    yc = largest(yellow)   # 左：金黄圆
    rc = largest(red)      # 右：粉红圆/叉
    if not yc or not rc:
        return False
    # 左块在中线左侧、右块在中线右侧，且中心 y 接近（同一排的两个示例圆）
    return yc[1] < W * 0.5 and rc[1] > W * 0.5 and abs(yc[2] - rc[2]) < H * 0.15


def grid_signature(grid):
    """棋盘指纹：用于判断「重新开始」后是否换了新棋盘。"""
    if not grid:
        return None
    return tuple(tuple(row) for row in grid)


def wait_for_board(adb, cfg, tpls, timeout=20, exclude_signature=None, require_transition=False):
    """等待棋盘出现；自动点击「入场」，等待开局倒计时动画结束。

    exclude_signature: 若指定，则跳过这个指纹的旧棋盘。
    require_transition: True 时先等一次「旧棋盘消失/倒计时/活动页」，
                       确保用户确实点了「重新开始」，再接受新棋盘。
    """
    deadline = time.time() + max(1, timeout)
    last_n = 0
    transition_seen = not require_transition
    last_bad_print = [0]
    bad_since = [None]                      # 稳定坏棋盘首次出现时刻
    last_bad_total = [None]                 # 上一帧可疑棋盘总和（用于识别翻牌动画中间态）
    last_restart = [0]                      # 上次重开时刻（冷却用）
    bad_wait_sec = cfg.get("bad_board_wait_sec", 30)
    bad_confirm_sec = max(0.8, float(cfg.get("bad_confirm_sec", 1.5)))
    t_wait0 = time.time()                   # 诊断：等待循环起点，用于打印各阶段耗时
    countdown_logged = [False]
    while time.time() < deadline:
        frame = adb.capture()
        # 入场按钮检测必须放在 countdown 之前：活动页的黄色星星装饰会被
        # countdown_overlay 误判成倒计时遮罩，若先 continue 就永远走不到这里、卡死不点入场。
        if cfg.get("auto_start", True):
            btn = detect_entry_button(frame)
            if btn:
                transition_seen = True
                print("[入场] 检测到活动页「入场」按钮，自动点击... (+%.1fs)" % (time.time() - t_wait0))
                adb.tap(btn[0], btn[1])
                time.sleep(1.2)
                continue
        # 点入场后会出现教程弹窗（左右两个示例圆、底部「10秒后小游戏开始」），
        # 必须再点一次中央任意处才会进入倒计时。放在 countdown 之前处理：
        if cfg.get("auto_skip_tutorial", True) and detect_tutorial_overlay(frame):
            th, tw = frame.shape[:2]
            print("[教程] 检测到开局教程弹窗，自动点击中央跳过，进入倒计时... (+%.1fs)" % (time.time() - t_wait0))
            adb.tap(int(tw * 0.5), int(th * 0.45))
            time.sleep(0.8)
            continue
        if countdown_overlay(frame):
            if not countdown_logged[0]:
                print("[等待] 进入开局倒计时遮罩 (+%.1fs)" % (time.time() - t_wait0))
                countdown_logged[0] = True
            transition_seen = True
            last_n = 0
            bad_since[0] = None
            last_bad_total[0] = None
            time.sleep(0.25)
            continue
        grid, cx, cy, n = board_state(frame, tpls)
        if not cx or n < 20:
            if require_transition:
                transition_seen = True
            bad_since[0] = None
            last_bad_total[0] = None
            last_n = n
        elif transition_seen:
            # 棋盘必须完整且可解才返回；坏棋盘（未识别格 / 总和不能被10整除）
            # 绝不拿去求解。持续 bad_wait_sec 秒后自动点右下角重开（用户要求）。
            bad = sum(1 for r in range(ROWS) for c in range(COLS) if grid[r][c] == 0)
            total = sum(sum(row) for row in grid)
            if bad == 0 and total % 10 == 0:
                print("[就绪] 棋盘合法(总和%d)，耗时 %.1fs，开始求解连线" % (total, time.time() - t_wait0))
                return frame, grid, cx, cy, n
            # 可疑棋盘：先确认稳定性。入场/翻牌动画期间数字逐帧变化，总和会
            # 出现 361/363/359/381 等中间值——这些不是真坏棋盘，静默快速重试，
            # 不计入 bad_dur、不打印吓人日志、绝不因此误重开。
            if last_bad_total[0] != total:
                # 诊断：总和刚变化（翻牌/消除动画中间态），首次打印一次耗时
                if last_bad_total[0] is None:
                    print("[等待] 棋盘总和波动中(当前%d)，耗时 %.1fs，等动画稳定..." % (total, time.time() - t_wait0))
                last_bad_total[0] = total
                bad_since[0] = time.time()
                last_n = n
                time.sleep(0.25)
                continue
            # 连续两帧总和相同 -> 认为稳定，才开始计时/打印/重开
            if bad_since[0] is None:
                bad_since[0] = time.time()
            bad_dur = time.time() - bad_since[0]
            # 延长等待窗口，保证能撑到 bad_wait_sec 后触发重开
            deadline = max(deadline, time.time() + bad_wait_sec + 5)
            if bad_dur >= bad_confirm_sec and time.time() - last_bad_print[0] > 3:
                print("[等待] 棋盘数据异常(未识别%d格, 总和%d)，稳定%.0f秒（脚本不退出）..." % (bad, total, bad_dur))
                last_bad_print[0] = time.time()
            cooldown = max(bad_wait_sec, cfg.get("restart_cooldown_sec", 10))
            if (cfg.get("auto_restart_bad_board", True) and bad_dur >= bad_wait_sec
                    and time.time() - last_restart[0] >= cooldown):
                print("[重开] 坏棋盘持续 %.0f 秒，自动点右下角「重新开始」..." % bad_dur)
                if wait_restart_ready(adb, cfg):
                    do_restart(adb, cfg)
                    last_restart[0] = time.time()
                    bad_since[0] = None
                    last_bad_total[0] = None
                    deadline = time.time() + max(1, timeout)
                    if require_transition:
                        transition_seen = False
                else:
                    print("[重开] 按钮未变亮，本轮跳过，下轮再试")
                    time.sleep(1)
            last_n = n
        time.sleep(cfg.get("board_poll_ms", 250) / 1000.0)
    frame = adb.capture()
    return frame, None, [], [], last_n


def board_state(frame, tpls):
    """返回 (grid, cx, cy, 数字块数)。数字块数用于判断是否已清空。"""
    cx, cy = grid_centers(frame)
    if not cx:
        return None, [], [], 0
    grid, conf = recognize_grid(frame, cx, cy, tpls)
    n = sum(1 for r in range(ROWS) for c in range(COLS) if grid[r][c] > 0)
    return grid, cx, cy, n


def cmd_calibrate(adb, cfg):
    print("== 标定 / 自检模式 ==")
    adb.connect()
    frame = adb.capture()
    print("抓屏尺寸:", frame.shape[1], "x", frame.shape[0], " Android", adb.android_version())
    cfg["screen_w"], cfg["screen_h"] = frame.shape[1], frame.shape[0]
    save_cfg(cfg)
    tpls = load_templates()
    frame, grid, cx, cy, n = wait_for_board(adb, cfg, tpls, cfg.get("start_wait_sec", 20))
    if not cx:
        cv2.imwrite(os.path.join(HERE, "raw_capture.png"), frame)
        print("!! 等待 %d 秒后仍未检测到 13x10 数字网格。原始截图已存 raw_capture.png，请发我。" % cfg.get("start_wait_sec", 20))
        return
    print("检测到数字网格中心 X:", [int(v) for v in cx])
    print("检测到数字网格中心 Y:", [int(v) for v in cy])
    print("识别到的棋盘 (%d/130 格):" % n)
    for r in grid:
        print("  " + " ".join(str(v) for v in r))
    total = sum(sum(r) for r in grid)
    print("总和:", total, " 可被10整除:", total % 10 == 0)
    low = [(r + 1, c + 1, grid[r][c]) for r in range(ROWS) for c in range(COLS) if grid[r][c] == 0]
    if low:
        print("未识别格子(行,列,值):", low)
    reg = detect_board_region(frame) or (int(min(cx)), int(min(cy)), int(max(cx) - min(cx)), int(max(cy) - min(cy)))
    out = draw_debug(frame, grid, reg)
    print("核对图:", out)
    print("打开核对图确认：绿框=棋盘，红字=识别数字。全对就直接 run；有错把图发我。")


def play_round(adb, cfg, tpls, frame, max_rounds=None):
    t_play0 = time.time()
    grid, cx, cy, n = board_state(frame, tpls)
    if not cx or n < 20:
        print("[跳过] 未检测到有效棋盘 (数字格=%d)" % n)
        return 0, None
    bad = [(r + 1, c + 1) for r in range(ROWS) for c in range(COLS) if grid[r][c] == 0]
    if bad:
        print("[警告] %d 格未识别: %s" % (len(bad), bad[:8]))
    total = sum(sum(r) for r in grid)
    if total % 10 != 0:
        print("[跳过] 棋盘总和 %d 不能被10整除（%d 格未识别），暂不连线，等待重试..." % (total, len(bad)))
        return 0, None
    try:
        groups, bonus, truncated = solve_grid(grid, cfg.get("solver_time_limit", 20))
    except RuntimeError as e:
        print("[跳过] 求解失败：%s，暂不连线，等待重试..." % e)
        return 0, None
    mode = "(时间截断,可能非最优)" if truncated else "(已收敛最优)"
    print("[求解] 组数=%d 额外分=%d %s 耗时%.2fs" % (len(groups), bonus, mode, time.time() - t_play0))
    print("[策略] 不计算总分、不做任何预判，直接连完全部 %d 组" % len(groups))

    done = 0
    # 自适应注入：第一组连完后抓屏比对棋盘，若没消除就依次换方式重试，
    # 找到这台机器真正生效的方式后固定下来。彻底摆脱"猜参数/赌机型"。
    probes = [
        ("底层sendevent直连", {"input_mode": "sendevent"}),
        ("底层sendevent旋转90", {"input_mode": "sendevent90"}),
        ("底层sendevent旋转270", {"input_mode": "sendevent270"}),
        ("motionevent慢速", {"input_mode": "motionevent", "interp_steps": 2,
                             "swipe_step_ms": 40, "down_hold_ms": 100, "up_hold_ms": 80}),
        ("逐点点击tap", {"input_mode": "tap"}),
        ("逐段滑动swipe", {"input_mode": "swipe"}),
    ]
    use_cfg = cfg
    probed = not cfg.get("auto_probe_input", True)  # 关闭探测则直接用当前配置
    for gi, g in enumerate(groups, 1):
        pts = [(cx[i % COLS], cy[i // COLS]) for i in g]
        print("[操作] 组 %d/%d 长度=%d" % (gi, len(groups), len(g)))
        adb.draw_path(pts, use_cfg)
        if gi == 1 and not probed:
            # 等消除动画完成后抓屏，看第一格是否真的被消掉（该位置数字变化）
            time.sleep(0.6)
            try:
                after = adb.capture()
                g2, _, _, _ = board_state(after, tpls)
                changed = sum(1 for i in g
                              if g2 and i // COLS < ROWS
                              and g2[i // COLS][i % COLS] != grid[i // COLS][i % COLS])
                if changed >= max(1, len(g) // 2):
                    print("[探测] 当前配置生效，沿用（变化%d格）" % changed)
                    remember_input_mode(cfg, "当前配置")
                    probed = True
                else:
                    print("[探测] 当前配置无消除（变化%d格），依次尝试其它注入方式..." % changed)
                    for name, patch in probes[1:]:
                        use_cfg = dict(cfg)
                        use_cfg.update(patch)
                        print("[探测] 尝试：%s" % name)
                        adb.draw_path(pts, use_cfg)
                        time.sleep(0.6)
                        after2 = adb.capture()
                        g3, _, _, _ = board_state(after2, tpls)
                        changed2 = sum(1 for i in g
                                       if g3 and i // COLS < ROWS
                                       and g3[i // COLS][i % COLS] != grid[i // COLS][i % COLS])
                        if changed2 >= max(1, len(g) // 2):
                            print("[探测] ✓「%s」生效（变化%d格），后续全部沿用此方式" % (name, changed2))
                            remember_input_mode(use_cfg, name)
                            cfg.update(use_cfg)   # 同步到内存 cfg，后续组与下次启动都用这个
                            probed = True
                            break
                        else:
                            print("[探测] 「%s」无效（变化%d格）" % (name, changed2))
                    if not probed:
                        use_cfg = cfg
                        print("[探测] 所有方式均未观察到消除，仍按当前配置继续（请反馈录屏）")
            except Exception as e:
                print("[探测] 抓屏比对失败(%s)，按当前配置继续" % e)
                use_cfg = cfg
                probed = True
        done += 1
        time.sleep(use_cfg.get("group_gap_ms", 250) / 1000.0)
        if max_rounds and done >= max_rounds:
            break

    print("[完成] 本局已连 %d/%d 组，停手等结算；连线耗时%.1fs" % (done, len(groups), time.time() - t_play0))
    return done, None


def cmd_run(adb, cfg, once=False):
    print("== 自动操作模式 ==" + ("（单局）" if once else "（持续，Ctrl+C 停止；识别完即连线，不计算总分；任何异常都不退出）"))
    tpls = load_templates()
    adb.connect()
    w, h = adb.screen_size()
    print("分辨率:", w, "x", h, " Android", adb.android_version(), " 注入方式:", cfg.get("input_mode"))
    played_signature = None
    while True:
        frame, grid, cx, cy, cnt = wait_for_board(
            adb, cfg, tpls, cfg.get("start_wait_sec", 20),
            exclude_signature=played_signature,
            require_transition=(played_signature is not None),
        )
        if not cx:
            print("等待棋盘 / 重新开始（数字格=%d）... 脚本继续运行，不退出" % cnt)
            time.sleep(0.5)
            continue
        sig = grid_signature(grid)
        # 识别完直接连完所有组；不计算总分、不做任何达标/低分判断
        n, _ = play_round(adb, cfg, tpls, frame,
                          max_rounds=cfg.get("max_rounds") if once else None)
        if n <= 0:
            # 棋盘异常（未识别格 / 求解失败）：不重开，短等后重新检测
            time.sleep(0.5)
            continue
        print("本局完成组数:", n)
        if once:
            return
        # 连完即停手等结算。下一局靠用户手动点「重新开始」，脚本用棋盘指纹识别新棋盘。
        played_signature = None
        time.sleep(1.0)


# ---------------------------------------------------------------- 实时分数 / 剩余时间
_TESS_TMP = os.path.join(HERE, "_ocr_tmp.png")


def _ocr_text(frame, box, lang="eng", whitelist=None, psm=7):
    """通用 OCR：裁剪 -> 二值放大 -> 写项目目录临时图 -> tesseract -> 返回文本。
    注意：tesseract 读不到 /tmp 下的文件，临时图必须写在 HERE。"""
    x, y, w, h = box
    crop = frame[y:y+h, x:x+w]
    if crop.size == 0:
        return ""
    g = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
    # 面板数字是白字深底，取亮前景
    _, th = cv2.threshold(g, 150, 255, cv2.THRESH_BINARY)
    big = cv2.resize(th, None, fx=5, fy=5, interpolation=cv2.INTER_CUBIC)
    cv2.imwrite(_TESS_TMP, big)
    cmd = ["tesseract", _TESS_TMP, "stdout", "--psm", str(psm), "-l", lang]
    if whitelist:
        cmd += ["-c", "tessedit_char_whitelist=" + whitelist]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=10)
        return r.stdout.decode("utf-8", "ignore").strip()
    except Exception:
        return ""


def read_live_score(frame, cfg=None):
    """读右侧「当前分数」的数字。返回 int，失败 None。"""
    c = cfg or {}
    box = tuple(c.get("score_box", [1175, 158, 85, 48]))
    txt = _ocr_text(frame, box, lang="eng", whitelist="0123456789", psm=7)
    m = re.findall(r"\d+", txt)
    return int(m[-1]) if m else None


def read_live_time(frame, cfg=None):
    """读「剩余时间」，支持 '01分钟08秒' / '10秒'。返回剩余秒数，失败 None。

    坑：整框给 tesseract 会把「分钟」也认成数字（'01分08秒' -> '01508'），
    旧兜底取末两位会得到 8 秒而非 68 秒，导致总分被严重低估、误判重开。
    改为按固定位置分三块 OCR：
      - 分钟位(左)：'01分钟xx秒' 中读到 '013'/'015'（末位是'分'误识），取前两位=01
      - 秒位(中右)：读到 '08'/'11'/'30'
      - 纯秒位(居中)：只有 '10秒' 时数字居中，读作 '10'
    """
    c = cfg or {}
    bx, by, bw, bh = tuple(c.get("time_box", [1090, 60, 130, 46]))

    def _sub(rx, ry, rw, rh):
        return _ocr_text(frame, (bx + rx, by + ry, rw, rh), lang="eng",
                         whitelist="0123456789", psm=7)

    def _digits(s):
        return re.sub(r"\D", "", s or "")

    # 三块分别 OCR（相对 time_box 的位置，已用多帧标定）
    min_raw = _sub(10, 8, 26, 32)
    sec_raw = _sub(60, 8, 34, 34)
    sole_raw = _sub(30, 8, 36, 32)
    min_d, sec_d, sole_d = _digits(min_raw), _digits(sec_raw), _digits(sole_raw)

    # 形态A：'01分钟08秒' —— 分钟位读到 01x，秒位读到 08
    mm = 0
    if len(min_d) >= 2 and min_d[0] == "0":
        try:
            mm = int(min_d[1])
        except ValueError:
            mm = 0
    elif len(min_d) == 1:
        mm = int(min_d)
    if mm > 0 and sec_d:
        return mm * 60 + int(sec_d[-2:])

    # 形态B：'10秒' —— 居中纯秒
    if sole_d:
        return int(sole_d[-2:])

    # 兜底：整框 OCR 后按中文锚点解析（保留兼容其他分辨率）
    txt = _ocr_text(frame, (bx, by, bw, bh), lang="chi_sim+eng",
                    whitelist="0123456789分钟秒", psm=7).replace(" ", "")
    mi = re.search(r"(\d+)\s*分", txt)
    se = re.search(r"(\d+)\s*秒", txt)
    if mi or se:
        return (int(mi.group(1)) if mi else 0) * 60 + (int(se.group(1)) if se else 0)
    digits = re.sub(r"\D", "", txt)
    if digits:
        return int(digits[-2:]) if len(digits) >= 3 else int(digits)
    return None


def read_live_total(frame, cfg=None):
    """实时总分估算 = 当前分数 + 剩余秒数（1秒=1分）。返回 (total, score, secs) 或 (None,score,secs)。"""
    score = read_live_score(frame, cfg)
    secs = read_live_time(frame, cfg)
    if score is None or secs is None:
        return None, score, secs
    return score + secs, score, secs


def restart_button_ready(frame, cfg=None):
    """判断右下角「重新开始」按钮是否已从灰色变为可点。
    灰色态: BGR≈146 纯灰(饱和度~0)；可点态通常变亮/带色。
    返回 (ready:bool, info:str)。"""
    c = cfg or {}
    btn = scale_box(tuple(c.get("restart_button", [1105, 667, 150, 60])), frame)  # cx, cy, w, h
    bx, by, bw, bh = btn
    H, W = frame.shape[:2]
    x0, x1 = max(0, bx - bw // 2), min(W, bx + bw // 2)
    y0, y1 = max(0, by - bh // 2), min(H, by + bh // 2)
    patch = frame[y0:y1, x0:x1]
    if patch.size == 0:
        return False, "按钮区域为空"
    bgr = patch.reshape(-1, 3).mean(axis=0)
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV).reshape(-1, 3).mean(axis=0)
    sat, val = hsv[1], hsv[2]
    # 可点判据：明显偏离纯灰（有饱和度）或明显变亮（>175）
    colored = sat > c.get("restart_ready_sat", 25)
    brighter = val > c.get("restart_ready_val", 175)
    ready = bool(colored or brighter)
    return ready, "BGR=(%.0f,%.0f,%.0f)  saturation=%.0f  value=%.0f  ->%s" % (
        bgr[0], bgr[1], bgr[2], sat, val, "可点" if ready else "灰色不可点")


def wait_restart_ready(adb, cfg, max_wait=None):
    """等待「重新开始」按钮变亮可点（开局约30秒）。返回 True/False。"""
    unlock = cfg.get("restart_unlock_sec", 30)
    # 修复：原写法 `time.time()+max_wait if max_wait else unlock+20` 在 max_wait=None 时
    # deadline=50（1970年绝对时间戳），循环一次都不进就超时。必须相对当前时间。
    deadline = time.time() + (max_wait if max_wait else unlock + 20)
    last_print = [0]
    while time.time() < deadline:
        frame = adb.capture()
        ready, info = restart_button_ready(frame, cfg)
        if ready:
            print("[重开] 按钮已可点 (%s)" % info)
            return True
        if time.time() - last_print[0] > 5:
            print("[重开] 等待按钮变亮... %s" % info)
            last_print[0] = time.time()
        time.sleep(1.0)
    print("[重开] 等待按钮可点超时，放弃本轮重开")
    return False


def detect_confirm_button(frame, cfg=None):
    """检测「重新开始吗?」确认弹窗里的橙色「确定」按钮。
    橙色 HSV≈(10~25, >150, >150)，取画面中部偏下的大橙色块中心。
    返回 (x,y) 或 None。"""
    c = cfg or {}
    H, W = frame.shape[:2]
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    # 橙色按钮：H 5~30, S>120, V>140（比时间框更饱和的橙）
    mask = cv2.inRange(hsv, np.array([5, 120, 140]), np.array([30, 255, 255]))
    # 只看画面中部 x:20%~80%, y:30%~85%，避开右上角时间框和底部其他橙
    roi = np.zeros_like(mask)
    roi[int(H*0.30):int(H*0.85), int(W*0.20):int(W*0.80)] = 255
    mask = cv2.bitwise_and(mask, roi)
    n, lab, stats, cent = cv2.connectedComponentsWithStats(mask)
    sx, sy = res_scale(frame)
    min_area = c.get("confirm_min_area", 1500) * sx * sy
    min_w, min_h = 40 * sx, 25 * sy
    cands = []
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if area >= min_area and w >= min_w and h >= min_h:
            cands.append((area, cent[i][0], cent[i][1], w, h))
    if not cands:
        return None
    cands.sort(reverse=True)
    area, cx, cy, w, h = cands[0]
    return float(cx), float(cy)


def do_restart(adb, cfg):
    """点「重新开始」-> 等确认弹窗 -> 点橙色「确定」-> 等棋盘重置。"""
    btn = cfg.get("restart_button", [1105, 667, 150, 60])
    bx, by = btn[0], btn[1]
    # 按钮坐标按 1280x720 标定，先抓一帧拿缩放比（抓不到则用原坐标）
    _f = None
    try:
        _f = adb.capture()
        bx, by = scale_box((bx, by), _f)
    except Exception:
        pass
    print("[重开] 点击右下角「重新开始」(%d, %d)..." % (bx, by))
    adb.tap(bx, by)

    # 等确认弹窗出现，找橙色「确定」按钮
    confirm = None
    deadline = time.time() + cfg.get("confirm_wait_sec", 6)
    last = [0]
    while time.time() < deadline:
        time.sleep(0.4)
        try:
            frame = adb.capture()
            confirm = detect_confirm_button(frame, cfg)
        except Exception:
            confirm = None
        if confirm:
            print("[重开] 检测到「确定」按钮 (%.0f, %.0f)" % confirm)
            break
        if time.time() - last[0] > 2:
            print("[重开] 等待「重新开始吗?」确认弹窗...")
            last[0] = time.time()

    if confirm:
        cx, cy = confirm
    else:
        # 兜底：用标定好的固定坐标（校验过 ≈785,535）
        scale_ref = _f if _f is not None else (frame if 'frame' in dir() and frame is not None else None)
        if scale_ref is not None:
            fb = scale_box(cfg.get("confirm_button", [785, 535]), scale_ref)
            cx, cy = fb[0], fb[1]
        else:
            cx, cy = cfg.get("confirm_button", [785, 535])[:2]
        print("[重开] 未检测到橙色按钮，用兜底坐标点「确定」(%d, %d)" % (cx, cy))
    adb.tap(int(cx), int(cy))
    print("[重开] 已点「确定」，等待棋盘重置...")
    time.sleep(cfg.get("restart_wait_ms", 2500) / 1000.0)


def cmd_live(adb, cfg):
    """实时读数自检：连一组后跑这个，确认当前分数/剩余秒读得准。"""
    print("== 实时分数自检 ==")
    adb.connect()
    frame = adb.capture()
    H, W = frame.shape[:2]
    cv2.imwrite(os.path.join(HERE, "live_capture.png"), frame)
    print("抓屏尺寸:", W, "x", H, " 已存 live_capture.png")
    total, score, secs = read_live_total(frame, cfg)
    print("当前分数:", score, " 剩余秒数:", secs, " 估算总分:", total)
    print("目标阈值: >= %d" % cfg.get("min_total_score", 250))
    # 标注框
    vis = frame.copy()
    for key, col in [("score_box", (0, 255, 0)), ("time_box", (255, 0, 0))]:
        b = tuple(cfg.get(key, [0, 0, 0, 0]))
        if b[2] > 0:
            cv2.rectangle(vis, (b[0], b[1]), (b[0]+b[2], b[1]+b[3]), col, 2)
    cv2.imwrite(os.path.join(HERE, "live_marked.png"), vis)
    print("标注图:", os.path.join(HERE, "live_marked.png"))


def cmd_test_swipe(adb, cfg):
    print("== 触摸自检 ==")
    adb.connect()
    frame = adb.capture()
    cx, cy = grid_centers(frame)
    if not cx:
        print("未检测到棋盘，请先 calibrate 看截图")
        return
    pts = [(cx[i], cy[0]) for i in range(3)]
    print("尝试划线像素:", [(int(x), int(y)) for x, y in pts], " 注入方式:", cfg.get("input_mode"))
    adb.draw_path(pts, cfg)
    print("已下发。看模拟器：第一行前 3 颗星是否被连线选中？是则注入正常。")


def main():
    ap = argparse.ArgumentParser(description="守护星座 模拟器自动操作（雷电 / MuMu Pro）")
    ap.add_argument("cmd", choices=["calibrate", "run", "once", "test-swipe", "info", "live"])
    args = ap.parse_args()
    cfg = load_cfg()
    adb = ADB(cfg)

    if args.cmd == "info":
        adb.connect()
        w, h = adb.screen_size()
        print("分辨率:", w, "x", h)
        print("Android:", adb.android_version())
        print("支持 motionevent:", adb._supports_motionevent())
        print("当前配置:", json.dumps(cfg, ensure_ascii=False, indent=2))
        return

    if args.cmd == "calibrate":
        adb.connect()
        cmd_calibrate(adb, cfg)
    elif args.cmd == "run":
        cmd_run(adb, cfg, once=False)
    elif args.cmd == "once":
        cmd_run(adb, cfg, once=True)
    elif args.cmd == "test-swipe":
        cmd_test_swipe(adb, cfg)
    elif args.cmd == "live":
        cmd_live(adb, cfg)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
伤害条识别 + 差值提示叠加工具（枫之传说 / 累计伤害目标）。

功能：
  抓一帧游戏画面（或从本地图片读取）-> 识别左侧「累计伤害」数字 ->
  计算 目标 - 当前 的差值 -> 把提示画在伤害条下方 -> 另存成图片。

用法：
  # 1) 对当前模拟器画面抓一帧并叠加（需先连上 adb，config.json 里配好 adb/device）
  .venv/bin/python damage_overlay.py

  # 2) 对指定图片叠加（比如你发来的截图）
  .venv/bin/python damage_overlay.py /path/to/shot.jpg

  # 3) 自定义目标（亿）和输出路径
  .venv/bin/python damage_overlay.py --target 7700 --out /tmp/result.png [图片]

识别原理：
  伤害数字是「浅色描边艺术字压在亮绿条上」，tesseract 读不出。
  实测 ddddocr 对 G 通道放大后的数字段识别稳定，截图坐标 x=204..255 读出 486975。
  坐标按图片宽高比例自动换算，适配不同分辨率。
"""

import os
import sys
import json
import argparse

import cv2
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(HERE, "config.json")

# ddddocr 惰性初始化（首次调用较慢）
_OCR = None


def _get_ocr():
    global _OCR
    if _OCR is None:
        import ddddocr
        _OCR = ddddocr.DdddOcr(show_ad=False)
    return _OCR


def load_cfg():
    cfg = {}
    if os.path.exists(CFG_PATH):
        cfg = json.load(open(CFG_PATH, encoding="utf-8"))
    return cfg


def _abs_box(img, box):
    """box 为基于参考图 993x597 的比例坐标 [x1,y1,x2,y2]，换算到实际图片。"""
    h, w = img.shape[:2]
    x1, y1, x2, y2 = box
    return (int(x1 / 993 * w), int(y1 / 597 * h),
            int(x2 / 993 * w), int(y2 / 597 * h))


_WARN_TPL = None


def detect_warn_banner(img, threshold=0.7):
    """检测「周围的能量正被吸入巨大怪兽中心！」警告条。

    用紫色花纹边框模板匹配，实测警告帧相似度 1.0、其它战斗帧 <0.25。
    模板存于 warn_banner_tpl.png（1280x720 尺度），按实际帧宽高自动缩放。
    """
    global _WARN_TPL
    h, w = img.shape[:2]
    path = os.path.join(HERE, "warn_banner_tpl.png")
    if not os.path.exists(path):
        return False
    if _WARN_TPL is None:
        _WARN_TPL = cv2.imread(path)
    tpl0 = _WARN_TPL
    th, tw = tpl0.shape[:2]
    # 模板按帧尺度缩放（基准 1280x720）
    tpl = cv2.resize(tpl0, (int(tw * w / 1280), int(th * h / 720)),
                     interpolation=cv2.INTER_CUBIC)
    th, tw = tpl.shape[:2]
    # 警告条出现在画面中上部：搜索 y 25%~50%, x 20%~85%
    y1, y2 = int(h * 0.25), min(h, int(h * 0.50))
    x1, x2 = int(w * 0.20), min(w, int(w * 0.85))
    roi = img[y1:y2, x1:x2]
    if roi.shape[0] < th or roi.shape[1] < tw:
        return False
    res = cv2.matchTemplate(roi, tpl, cv2.TM_CCOEFF_NORMED)
    _, mx, _, _ = cv2.minMaxLoc(res)
    return mx >= threshold


def detect_outside_boss(img, threshold=200):
    """检测是否已离开 boss 房间（顶部不再有「时间 xx:xx」和 boss 名/血条）。

    boss 房间在画面中上部有「时间 09:xx」+ boss 名「至暗魔晶」的浅色文字，
    非 boss 场景（如主界面/其他房间）该区域为空。用浅色像素数判断，
    实测 boss 帧约 400~770，非 boss 帧为 0，区分度极高。
    坐标按 1280x720 抓屏比例换算（参考 Mac 截图 1406x829 的 y140-185, x470-930）。
    """
    h, w = img.shape[:2]
    x1, x2 = int(w * 0.335), int(w * 0.665)
    y1, y2 = int(h * 0.169), int(h * 0.223)
    roi = img[y1:y2, x1:x2]
    if roi.size == 0:
        return True
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    light = cv2.countNonZero(cv2.inRange(gray, 150, 255))
    return light < threshold


def detect_zero_damage(txt):
    """OCR 识别串是否为开局 0(0%)（伤害条尚无伤害）。"""
    if not txt:
        return False
    s = txt.strip().replace(" ", "")
    # 常见形态: 0(0%) / 0(0) / 0%  / 0.00亿 但此时读数为 0
    digits = "".join(ch for ch in s if ch.isdigit())
    # 去掉全为 0 的情况（如 "000"），视为 0 伤害
    if digits and all(ch == "0" for ch in digits) and ("(" in s or "%" in s):
        return True
    return False


def detect_revive_mask(img):
    """检测是否处于死亡/复苏遮罩。两个信号任一命中即为复活：

    1) 整图暗场：复苏遮罩把全屏压暗，平均亮度 ~24（正常战斗 66~76）。
       这是最早出现的信号——死亡瞬间就变暗，橙色按钮可能还没弹出，
       用它可避免转场期间 OCR 连续失败被误判成「等待进入战斗」。
    2) 中央偏下的橙色「复苏」按钮（比例 x 38%~62%, y 66%~82%），兜底。

    复活期间左侧数字 OCR 会误读，实时 HUD 应据此冻结显示而不是重置。
    """
    h, w = img.shape[:2]
    # 信号1：整图暗场（复活遮罩平均亮度 ~24，正常战斗 >60，留 40 阈值）
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    if float(gray.mean()) < 40.0:
        return True
    # 信号2：中央橙色复苏按钮
    x1, y1 = int(w * 0.38), int(h * 0.66)
    x2, y2 = int(w * 0.62), int(h * 0.82)
    roi = img[y1:y2, x1:x2]
    if roi.size == 0:
        return False
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (5, 120, 150), (25, 255, 255))
    # 真复苏按钮橙色约 1.1 万像素；普通战斗技能特效约 1300，
    # 阈值抬到 0.7% 面积避免特效误判成复苏。
    return cv2.countNonZero(mask) > max(5000, int(w * h * 0.007))


def recognize_damage(img, box=None, absolute=False):
    """识别累计伤害，返回 (亿为单位的浮点值, 原始识别串, 裁剪图)。失败返回 (None, txt, crop)。

    box 默认是「参考图 993x597」坐标，会按图片尺寸等比换算；
    absolute=True 时 box 直接当作实际像素坐标（adb 抓屏 1280x720 用这个）。
    """
    if box is None:
        box = (204, 184, 255, 210)   # 数字段 4,869.75（参考图 993x597 坐标）
    if absolute:
        x1, y1, x2, y2 = box
    else:
        x1, y1, x2, y2 = _abs_box(img, box)
    crop = img[y1:y2, x1:x2]
    if crop.size == 0:
        return None, "", crop

    # 放大 10 倍送 ddddocr；对「亮字压亮绿条」实测稳定
    big = cv2.resize(crop, None, fx=10, fy=10, interpolation=cv2.INTER_CUBIC)
    ok, enc = cv2.imencode(".png", big)
    txt = ""
    try:
        txt = _get_ocr().classification(enc.tobytes())
    except Exception as e:
        return None, str(e), crop

    val = _parse_value(txt)
    return val, txt, crop


def _parse_value(txt):
    """从 OCR 串解析出「亿」为单位的数值，兼容 亿 / 兆 两种单位。

    游戏显示规则：固定两位小数，超过 1 兆(10000亿)后单位切换为「兆」。
      486975        -> 4869.75 亿
      7787741z1     -> 7787.74 亿   (尾部噪声)
      483北b1 / 483兆 -> 4.83 兆 = 48300 亿
    返回 None 表示无法解析。
    """
    s = txt.strip().replace(" ", "")
    # 兆/北 优先于 亿：OCR 常把「兆」误读成「亿」或在串里混入「亿」噪声，
    # 只要出现兆或「北」（兆的常见误识别）就按兆算，避免从兆级跳回亿级。
    unit = None
    if any(ch in ("兆", "北") for ch in s):
        unit = "兆"
    elif "亿" in s:
        unit = "亿"
    # 数字串 = 第一个非数字字符之前的连续数字
    cut = len(s)
    for i, ch in enumerate(s):
        if not ch.isdigit():
            cut = i
            break
    digits = s[:cut]
    if len(digits) > 6:              # 去掉尾部噪声，如 7787741z1 -> 778774
        digits = digits[:6]
    # 「亿」常被 OCR 拆成偏旁 「1Z/1z」，多出一个前导 1 混进数字串。
    # 有效数字固定两位小数、位数必为偶数；奇数位(>=5)且末位为 1 时
    # 去掉末位噪声：58401Z1 -> 5840 -> 58.40亿。
    if len(digits) >= 5 and len(digits) % 2 == 1 and digits.endswith("1"):
        digits = digits[:-1]
    if len(digits) < 3:
        return None
    val = int(digits[:-2]) + int(digits[-2:]) / 100.0   # 固定两位小数
    if unit == "兆":
        val *= 10000.0
    return val


def fmt_yi(v):
    """按亿格式化：4869.75 -> '4,869.75'"""
    if v is None:
        return "?"
    return "{:,.2f}".format(v).rstrip("0").rstrip(".")


STEP_YI = 7700.0   # 每攒满一个 step 就切换到下一个目标


def fmt_amount(v):
    """自动单位：>=1兆(10000亿)显示兆，否则显示亿。"""
    if v is None:
        return "?"
    if v >= 10000.0:
        return "{:,.2f}".format(v / 10000.0).rstrip("0").rstrip(".") + "兆"
    return "{:,.2f}".format(v).rstrip("0").rstrip(".") + "亿"


def rolling_target(current, state, step=STEP_YI):
    """滚动目标：从「阶段基准」再攒 step，满了就把基准推进一格。

    state 是可变 dict（键 'base'），跨帧保存阶段起点：
      - 首次识别 / 伤害变小(重开一局) -> base 重置为 current
      - current 达到 base+step -> base 前进 step（可一帧跳多档）
    返回 (target, remain, base)，current=None 时返回 (None, None, base)。
    """
    if current is None:
        return None, None, state.get("base")
    base = state.get("base")
    if base is None or current < base:
        base = current
    while current >= base + step:
        base += step
    state["base"] = base
    target = base + step
    return target, target - current, base


def draw_overlay(img, current_yi, target_yi, bar_box, out_path):
    """在伤害条下方画提示并保存。bar_box 为参考图坐标的整条伤害条范围。"""
    vis = img.copy()
    h, w = vis.shape[:2]

    bx1, by1, bx2, by2 = _abs_box(img, bar_box)
    remain = target_yi - current_yi if current_yi is not None else None
    line1 = "当前累计伤害：%s" % fmt_amount(current_yi)
    if remain is None:
        line2 = "目标 %s · 识别失败" % fmt_amount(target_yi)
    elif remain <= 0:
        line2 = "已达成目标 %s（超出 %s）" % (fmt_amount(target_yi), fmt_amount(-remain))
    else:
        line2 = "还差 %s 到达 %s" % (fmt_amount(remain), fmt_amount(target_yi))

    # 字体
    font_path = "/System/Library/Fonts/STHeiti Medium.ttc"
    try:
        from PIL import Image, ImageDraw, ImageFont
        pil = Image.fromarray(cv2.cvtColor(vis, cv2.COLOR_BGR2RGB))
        d = ImageDraw.Draw(pil)
        f1 = ImageFont.truetype(font_path, max(14, int(h * 0.026)))
        f2 = ImageFont.truetype(font_path, max(18, int(h * 0.034)))
        pad = 8
        # 文字放伤害条正下方
        tx = bx1
        ty = by2 + max(4, int(h * 0.006))
        w1 = d.textbbox((0, 0), line1, font=f1)[2]
        w2 = d.textbbox((0, 0), line2, font=f2)[2]
        bw = max(w1, w2) + pad * 2
        bh = int(h * 0.026) + int(h * 0.034) + pad * 3
        # 半透明黑底：画在单独层再合成
        overlay = Image.new("RGBA", pil.size, (0, 0, 0, 0))
        od = ImageDraw.Draw(overlay)
        od.rounded_rectangle([tx, ty, tx + bw, ty + bh], radius=8, fill=(0, 0, 0, 170))
        pil = Image.alpha_composite(pil.convert("RGBA"), overlay)
        d = ImageDraw.Draw(pil)
        d.text((tx + pad, ty + pad), line1, font=f1, fill=(255, 255, 255, 255))
        d.text((tx + pad, ty + pad + int(h * 0.028)), line2, font=f2, fill=(255, 235, 80, 255))
        vis = cv2.cvtColor(np.array(pil.convert("RGB")), cv2.COLOR_RGB2BGR)
    except Exception as e:
        # PIL 不可用时退回 cv2 英文/简单文字
        cv2.putText(vis, line2[:40], (bx1, by2 + 26), cv2.FONT_HERSHEY_SIMPLEX,
                    0.7, (80, 235, 255), 2, cv2.LINE_AA)

    cv2.imwrite(out_path, vis)
    return out_path, line1, line2


def grab_from_adb(cfg):
    """用 adb 抓一帧，返回 BGR 图。"""
    import autoplay as A
    adb = A.ADB(cfg)
    adb.connect()
    return adb.capture()


def main():
    ap = argparse.ArgumentParser(description="伤害条识别 + 差值提示叠加")
    ap.add_argument("image", nargs="?", help="输入图片路径；不传则用 adb 抓当前画面")
    ap.add_argument("--target", type=float, default=7700.0, help="目标伤害（亿），默认 7700")
    ap.add_argument("--digits-box", nargs=4, type=int, metavar=("x1", "y1", "x2", "y2"),
                    help="数字段坐标（参考图 993x597 坐标系），默认 204 184 255 210")
    ap.add_argument("--bar-box", nargs=4, type=int, metavar=("x1", "y1", "x2", "y2"),
                    help="整条伤害条坐标（用于放置提示），默认 70 183 360 212")
    ap.add_argument("--out", default=os.path.join(HERE, "damage_result.png"), help="输出图片路径")
    args = ap.parse_args()

    if args.image:
        img = cv2.imread(args.image)
        if img is None:
            print("无法读取图片:", args.image)
            sys.exit(1)
        src = args.image
    else:
        cfg = load_cfg()
        try:
            img = grab_from_adb(cfg)
            src = "adb 实时抓屏"
        except Exception as e:
            print("adb 抓屏失败:", e)
            print("可直接传入图片： .venv/bin/python damage_overlay.py 图片路径")
            sys.exit(1)

    digits_box = tuple(args.digits_box) if args.digits_box else (204, 184, 255, 210)
    bar_box = tuple(args.bar_box) if args.bar_box else (70, 183, 360, 212)

    cur, txt, crop = recognize_damage(img, digits_box)
    print("来源:", src, "尺寸 %dx%d" % (img.shape[1], img.shape[0]))
    print("识别原始串:", repr(txt), "-> 当前累计伤害:", fmt_yi(cur), "亿")
    out, l1, l2 = draw_overlay(img, cur, args.target, bar_box, args.out)
    print("提示:", l1, "|", l2)
    print("已保存:", out)


if __name__ == "__main__":
    main()

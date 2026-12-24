"""画面识别：区域定义、三选一/结算画面检测、OCR。

所有坐标都以 2560x1440 为基准，运行时按实际分辨率等比缩放（需 16:9）。
"""
import os
import re
import threading

import cv2
import numpy as np

BASE_W, BASE_H = 2560, 1440
HERE = os.path.dirname(os.path.abspath(__file__))

# ---- 区域（x0, y0, x1, y1），基于 2560x1440 ----
TITLE_SEARCH = (1135, 370, 1425, 465)        # "选择一项增益" 标题搜索区
CARD_BODY = [(680, 850, 960, 1000), (1140, 850, 1420, 1000), (1600, 850, 1880, 1000)]
CARD_CLICK = [(645, 480, 1000, 1035), (1105, 480, 1455, 1035), (1560, 480, 1915, 1035)]
CARD_LEFT_EDGE_X = [651, 1112, 1568]          # 卡片左边框 x，用于判断鼠标悬停（金色边框）
CARD_EDGE_Y = (600, 1000)
CARD_NAME = [(660, 585, 990, 655), (1118, 585, 1445, 655), (1575, 585, 1905, 655)]
CARD_DESC = [(660, 690, 990, 860), (1118, 690, 1445, 860), (1575, 690, 1905, 860)]
BTN_LATER = (1108, 1094, 1272, 1166)          # 选择稍后
BTN_REROLL = (1290, 1094, 1454, 1166)         # 重掷
DOTS_ROW = (900, 300, 1660, 352)              # 三选一上方的小圆点（排队中的三选一，圈住的是当前这组）
TIMER = (1225, 128, 1335, 178)                # 顶部计时器
RESULT_BTN_SEARCH = (140, 1266, 506, 1358)    # 结算画面 "再玩一次" 按钮
RESULT_OUTCOME = (240, 380, 640, 500)         # 失败 / 胜利
RESULT_MEDAL = (480, 650, 760, 708)           # 无奖牌 / 铜牌 / 银牌 / 金牌
RESULT_TIME = (480, 700, 900, 800)            # 42 秒 / 25 分 3 秒
RESULT_MISSION = (240, 190, 700, 290)         # 标准 + 任务名
RESULT_DIFF = (2260, 1300, 2360, 1355)        # 难度


def gold_mask(img):
    b, g, r = [img[..., i].astype(np.int16) for i in range(3)]
    return (((r > 150) & (g > 100) & (r - b > 60)) * 255).astype(np.uint8)


def blue_btn_mask(img):
    b, g, r = [img[..., i].astype(np.int16) for i in range(3)]
    return (((b > 90) & (b - r > 40)) * 255).astype(np.uint8)


# 模板是从公开测试区域计算出的二值数组，不依赖图片元数据。
with np.load(os.path.join(HERE, "templates", "masks.npz"), allow_pickle=False) as _masks:
    _TITLE_TPL = _masks["title"]
    _RETRY_TPL = _masks["retry"]


def _match(mask, tpl):
    if mask.shape[0] < tpl.shape[0] or mask.shape[1] < tpl.shape[1]:
        return 0.0
    if mask.max() == 0:
        return 0.0
    return float(cv2.matchTemplate(mask, tpl, cv2.TM_CCOEFF_NORMED).max())


def title_score(title_img):
    return _match(gold_mask(title_img), _TITLE_TPL)


def card_color(img):
    """避开底部花纹和描述末行，悬停时仍能识别蓝卡和紫卡。"""
    h, w = img.shape[:2]
    patch = img[h//3:11*h//15, w//9:-w//9]
    if not patch.size:
        return None
    c = patch.reshape(-1, 3).astype(np.float32)
    b, g, r = c.mean(0)
    if c.std(0).mean() >= 7 or not (30 < b < 85 and b - r > 12 and b - g > 9):
        return None
    return "紫" if r - g > 2 and b - g > 19 else "蓝"


def cards_present(bodies):
    return all(card_color(img) for img in bodies)


def result_score(btn_img):
    return _match(blue_btn_mask(btn_img), _RETRY_TPL)


def hovered_slot(edge_strips):
    """返回边框发金色（被鼠标悬停）的卡片序号，没有则 None。edge_strips: 每张卡左边框附近的竖条。"""
    best, best_v = None, 0
    for i, strip in enumerate(edge_strips):
        cols = strip.astype(np.int16).mean(axis=0)          # (宽, 3) BGR
        v = float((cols[:, 2] - cols[:, 0]).max())            # R - B，金色时很大
        if v > best_v:
            best, best_v = i, v
    return best if best_v > 60 else None


def dots_state(row_img):
    """读小圆点：返回 (总组数, 当前是第几组 从0开始)；没看到圆点返回 (0, None)。"""
    m = gold_mask(row_img)
    n, _, st, _ = cv2.connectedComponentsWithStats(m)
    dots, rings = [], []
    for i in range(1, n):
        x, y, w, h, a = st[i]
        cx, cy = x + w / 2, y + h / 2
        if 8 <= w <= 16 and 8 <= h <= 16 and a >= 50:
            dots.append((cx, cy))
        elif 24 <= w <= 36 and 24 <= h <= 36:
            rings.append((cx, cy))
    if not dots:
        return 0, None
    # 只保留同一行的点（以多数点的高度为准）
    ys = sorted(d[1] for d in dots)
    mid = ys[len(ys) // 2]
    dots = sorted(d for d in dots if abs(d[1] - mid) < 6)
    sel = None
    for rx, ry in rings:
        for i, (dx, dy) in enumerate(dots):
            if abs(dx - rx) < 8 and abs(dy - ry) < 8:
                sel = i
    return len(dots), sel


def names_signature(name_imgs):
    """增益名（金色字）的指纹，用来判断三选一内容是否变了（重掷/翻页）。不受悬停高亮影响。"""
    parts = [cv2.resize(gold_mask(im), (48, 8), interpolation=cv2.INTER_AREA) for im in name_imgs]
    return np.concatenate([p.ravel() for p in parts]).astype(np.int16)


def signature_changed(a, b, thresh=6.0):
    """任意一张卡的名字变了就算变了。"""
    if a is None or b is None:
        return True
    d = np.abs(a - b).reshape(3, -1).mean(axis=1)
    return float(d.max()) > thresh


# ---- OCR ----
class OCR:
    def __init__(self):
        from rapidocr_onnxruntime import RapidOCR
        self._ocr = RapidOCR()
        self._lock = threading.Lock()

    def lines(self, img, min_score=0.4):
        if img is None or img.size == 0:
            return []
        # 小字放大一点更准
        if img.shape[0] < 60:
            img = cv2.resize(img, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        with self._lock:
            res, _ = self._ocr(img)
        return [t for _, t, s in (res or []) if float(s) >= min_score]

    def text(self, img, sep=""):
        return sep.join(self.lines(img))


def prep_name(img):
    """增益名、计时器和结算时长共用。取红色通道，将暗底亮字拉伸反色成白底黑字，四周留白。
    直接识别彩色图会漏字/错字（“唯一幸存者”→“幸存者”、“温顺者”→“显顺者”），这样处理后实测全对。"""
    r = cv2.normalize(img[..., 2], None, 0, 255, cv2.NORM_MINMAX)
    # 留白 40：20 时“一批石料”的“一”（只有一横）会被漏掉；放大或加粗反而更差
    r = cv2.copyMakeBorder(255 - r, 40, 40, 40, 40, cv2.BORDER_CONSTANT, value=255)
    return cv2.cvtColor(r, cv2.COLOR_GRAY2BGR)


def clean_name(s):
    s = re.sub(r"[\s　()（）\[\]【】|｜]", "", s or "")   # 增益名里没有括号，OCR 偶尔多认出来
    s = re.sub(r"[-－—–_一]", "一", s)                      # 横线其实是汉字“一”（“一批石料”被认成“-批石料”）
    return s.strip("·.:：,，。'\"“”")


def parse_timer(s):
    """'00:27' / '1:02:03' -> 秒；识别失败返回 None。"""
    if not s:
        return None
    s = s.translate(str.maketrans({"O": "0", "o": "0", "D": "0", "l": "1", "I": "1", "|": "1",
                                   "S": "5", "B": "8", "：": ":", ".": ":", "；": ":"}))
    m = re.search(r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})", s)
    if not m:
        return None
    h = int(m.group(1) or 0)
    mm, ss = int(m.group(2)), int(m.group(3))
    if ss >= 60:
        return None
    return h * 3600 + mm * 60 + ss


def score_result(mode, medal):
    """自定义计分结算有分段奖牌，如青铜 I。淡入时模式或奖牌可能只读到一个。"""
    return "自定义" in (mode or "") or "青铜" in (medal or "")


def parse_result_time(s):
    """结算画面存活时长：'42 秒' -> 42；'25 分 3 秒' -> 1503；'1 小时 2 分 3 秒' -> 3723。"""
    if not s:
        return None
    nums = [int(x) for x in re.findall(r"\d+", s)]
    if not nums or re.fullmatch(r"\s*\d+\s*", s):
        return None  # 只有一个裸数字，无法判断是秒数、漏字的分钟数还是分数，继续等结算
    if "秒" not in s and "时" not in s and (nums[0] >= 1000 or (len(nums) > 1 and (nums[0] >= 100 or nums[1] >= 60))):
        return None  # 四位得分或分数被拆成两段，不能把它当时长
    if "时" in s and len(nums) >= 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    if len(nums) >= 2:
        return nums[0] * 60 + nums[1]
    if "分" in s:
        return nums[0] * 60
    return nums[0]  # 如“42 秒”，秒字也可能被认成其他符号

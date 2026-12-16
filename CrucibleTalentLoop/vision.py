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
GARRISON = (1190, 456, 1360, 540)
TIMER = (1225, 128, 1335, 178)                # 顶部计时器
RESULT_BTN_SEARCH = (140, 1266, 506, 1358)    # 结算画面 "再玩一次" 按钮
RESULT_OUTCOME = (240, 380, 640, 500)         # 失败 / 胜利
# 自定义炼狱速刷。大厅右下、读条后左下都可能有金色“开始游戏”。
START_AREAS = ((1920, 1010, 2550, 1320), (30, 800, 660, 1310))
BRONZE_NOTICE = (1000, 492, 1560, 642)       # 屏幕中央“目标完成 / 青铜 I：2400”
BRONZE_TASKS = (12, 0, 610, 157)             # 左上角解锁下一档后的目标
END_BUTTON = (1070, 847, 1490, 923)          # 暂停菜单，紧邻上方的“重新开始”
END_QUESTION = (945, 600, 1615, 740)
END_YES = (1290, 784)
UNIT_BOX = ((1800, 1170), (700, 770))        # 初始镜头下城镇中心南边的村民和侦察兵
TOWN_CENTER = (1280, 755)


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


def start_button(src, ocr):
    """先按颜色找金色按钮，再核对文字，返回按钮中心。"""
    for area in START_AREAS:
        img = src.grab(area)
        stats = cv2.connectedComponentsWithStats(gold_mask(img))[2]
        for x, y, w, h, pixels in stats[1:]:
            if 250 <= w <= 410 and 48 <= h <= 96 and pixels > w * h * 0.45:
                crop = img[max(0, y-15):y+h+15, max(0, x-20):x+w+20]
                if "开始游戏" in clean_name(ocr.text(crop)):
                    return int(area[0]+x+w//2), int(area[1]+y+h//2)
    return None


def card_count(src, ocr):
    """开局增益随机，按布局识别，中间是单卡或三选一的第二张。"""
    if title_score(src.grab(TITLE_SEARCH)) <= 0.6:
        return 0
    present = [cards_present([src.grab(box)]) for box in CARD_BODY]
    if present not in ([False, True, False], [True, True, True]):
        return 0
    seconds = parse_timer(ocr.text(src.grab(TIMER)))
    if seconds is None or seconds > 45:
        return 0
    if all(present):
        return 3
    if "选择稍后" in clean_name(ocr.text(src.grab((1180, 1075, 1380, 1170)))):
        return 1
    # 紫卡悬停时按钮可能读不清，保留标题、布局和开局计时器三重检查。
    if card_color(src.grab(CARD_BODY[1])) == "紫":
        name = clean_name(ocr.text(src.grab((1118, 585, 1445, 655))))
        if re.search(r"[一-鿿]{2}", name):
            return 1
    return 0


def grants_choices(text):
    return bool(re.search(r"[2两二]次增益选择", clean_name(text)))


def bronze_reached(notice, tasks):
    """左上开局就有 2400 分的目标，单独出现不能证明已拿到奖牌。"""
    def compact(s):
        return re.sub(r"[\s,，]", "", s)
    notice, tasks = compact(notice), compact(tasks)
    if "2400" in notice and ("青铜" in notice or "目标完成" in notice):
        return True
    return "青铜" in tasks and "2800" in tasks and ("2400" in tasks or "3400" in tasks)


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

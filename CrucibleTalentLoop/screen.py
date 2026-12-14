import logging

import cv2
import numpy as np

import vision as V

log = logging.getLogger("talent")


class ScreenSource:
    """用 mss 抓屏，只抓需要的小区域，开销很小。"""

    def __init__(self, monitor=None):
        import mss
        self.sct = mss.MSS() if hasattr(mss, "MSS") else mss.mss()
        mons = self.sct.monitors[1:]   # [0] 是所有屏幕拼起来的整块
        for i, m in enumerate(mons, 1):
            log.info("显示器 %d：%dx%d%s", i, m["width"], m["height"], "（主显示器）" if m.get("is_primary") else "")
        if monitor is None:
            # 自动选：主显示器是 16:9 就用它；否则找一个 16:9 的；都不是就用主显示器。
            # 注意编号 1 不一定是主显示器。
            is169 = lambda m: abs(m["width"] / m["height"] - 16 / 9) < 0.02
            primary = next((m for m in mons if m.get("is_primary")), mons[0])
            self.mon = primary if is169(primary) else next((m for m in mons if is169(m)), primary)
        else:
            self.mon = self.sct.monitors[monitor]
        log.info("抓取显示器 %d（%dx%d）", self.sct.monitors.index(self.mon), self.mon["width"], self.mon["height"])
        self.sx = self.mon["width"] / V.BASE_W
        self.sy = self.mon["height"] / V.BASE_H
        if abs(self.mon["width"] / self.mon["height"] - 16 / 9) > 0.02:
            log.warning("屏幕不是 16:9（%dx%d），区域坐标可能对不上", self.mon["width"], self.mon["height"])

    def grab(self, box):
        x0, y0, x1, y1 = box
        reg = {"left": self.mon["left"] + int(x0 * self.sx), "top": self.mon["top"] + int(y0 * self.sy),
               "width": max(1, int((x1 - x0) * self.sx)), "height": max(1, int((y1 - y0) * self.sy))}
        img = np.asarray(self.sct.grab(reg))[..., :3]
        if self.sx != 1 or self.sy != 1:
            img = cv2.resize(img, (x1 - x0, y1 - y0), interpolation=cv2.INTER_AREA)
        return np.ascontiguousarray(img)

    def full(self):
        return self.grab((0, 0, V.BASE_W, V.BASE_H))

    def to_base(self, x, y):
        return (x - self.mon["left"]) / self.sx, (y - self.mon["top"]) / self.sy


class ImageSource:
    """离线测试用：把截图当成屏幕。"""

    def __init__(self):
        self.img = None

    def set(self, img):
        h, w = img.shape[:2]
        if (w, h) != (V.BASE_W, V.BASE_H):
            img = cv2.resize(img, (V.BASE_W, V.BASE_H))
        self.img = img

    def grab(self, box):
        x0, y0, x1, y1 = box
        return self.img[y0:y1, x0:x1].copy()

    def full(self):
        return self.img.copy()

    def to_base(self, x, y):
        return x, y

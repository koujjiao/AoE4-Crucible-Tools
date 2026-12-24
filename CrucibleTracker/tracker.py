"""帝国时代4 炼狱增益统计 —— 后台识别程序。

用法：python tracker.py            （开着它玩游戏即可，Ctrl+C 退出）
      python tracker.py --shots    （同时把每次三选一和结算画面存图，方便核对）
"""
import argparse
import collections
import datetime
import logging
import os
import sys
import time

from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np

import vision as V
from store import Store

HERE = os.path.dirname(os.path.abspath(__file__))
LOCAL_INI = os.path.join(os.path.expanduser("~"), "Documents", "My Games", "Age of Empires IV", "local.ini")
log = logging.getLogger("tracker")


def in_box(x, y, box):
    x0, y0, x1, y1 = box
    return x0 <= x <= x1 and y0 <= y <= y1


def read_local_ini():
    """游戏在 local.ini 里记着最近选的炼狱文明和任务（ID）。"""
    # 按行读，不用 configparser：游戏的 local.ini 第一行是 “[]”，configparser 会整个解析失败
    try:
        kv = {}
        with open(LOCAL_INI, encoding="utf-8", errors="ignore") as f:
            for line in f:
                k, sep, v = line.partition("=")
                if sep:
                    kv[k.strip().lower()] = v.strip()
        return kv.get("rogue_mode_selected_race_key"), kv.get("rogue_mode_selected_mission_key")
    except Exception:
        return None, None


# ---------------- 画面来源 ----------------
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


# ---------------- 主逻辑 ----------------
class Group:
    """看到的一组三选一：截图 + 圆点 + 结果。OCR 完成后才有 oid / names。"""

    def __init__(self, frame, dots, t, visible_since=None):
        self.frame, self.dots, self.t = frame, dots, t
        # 包括等卡片稳定的这段时间，手快的点击可能早于截图。
        self.visible_since = t if visible_since is None else visible_since
        self.oid = self.names = None
        self.status = self.slot = None


class Tracker:
    TIMER_EVERY = 5.0          # 每 5 秒读一次计时器
    RESULT_EVERY = 1.0
    RESULT_WAIT = 8.0          # 结算画面内容最多等这么多秒出齐
    EMPTY_RUN_MAX = 60         # 没看到结算就结束的局，计时器不到这么多秒就不保存（不管有没有三选一）
    CLICK_WINDOW = 2.5         # 面板关闭/切换前这么多秒内的点击算数
    HOVER_WINDOW = 0.8
    NO_TIMER_TIMEOUT = 15 * 60 # 15 分钟看不到计时器也没结算，就按计时器结束这一局
    SUMMARY_AT = 44 * 60       # 打到 44 分钟弹出本局增益统计（这时游戏里还能看到已选增益，方便核对）

    def __init__(self, source, store, ocr, clock=time.monotonic, shots_dir=None, read_ini=read_local_ini,
                 notify=None, async_ocr=False, game_version=lambda: None, foreground=lambda: True):
        self.src, self.store, self.ocr, self.clock = source, store, ocr, clock
        # 游戏窗口在不在前台。Alt+Tab 切走时：画面被别的窗口挡住，不能当成面板关了；点别的窗口也不能算点卡片
        self.foreground = foreground
        self.was_foreground = True
        self.game_version = game_version   # 开局时调用一次，记下帝国时代4版本号
        self.notify = notify       # notify(文本)：弹窗；None 则只写日志
        # 识别一组卡要 1 秒多（CPU OCR）。async_ocr=True 时放到后台线程排队做，主循环只截图、判断，
        # 开局连续两次三选一点得再快也不会漏看；离线测试默认同步，结果可复现。
        self.pool = ThreadPoolExecutor(max_workers=1) if async_ocr else None
        self.jobs = collections.deque()   # (Group, Future)，按出现顺序
        self.shots_dir = shots_dir
        self.read_ini = read_ini
        self.clicks = collections.deque(maxlen=50)   # (t, x, y) 基准坐标
        self.hover = collections.deque(maxlen=50)    # (t, slot)
        self._reset_run()
        self.result_shown = False
        self.panel_visible = False
        self.panel_sig = None
        self.pending_sig, self.pending_since = None, 0.0
        self.ocr_done_sig = None
        self.unsettled_since = None
        self.result_since = None   # 看到“再玩一次”的时刻，结算内容出齐前会重读几次
        self.result_best = {}
        self.next_timer = 0.0
        self.next_result = 0.0
        self.invisible_since = None

    def _reset_run(self):
        self.run_id = None
        self.pending_start = None  # 通用计时器只暂存首次时间和是否中途加入，等炼狱画面确认
        self.run_offers = {}       # frozenset(增益名) -> offer_id
        self.offer_status = {}     # offer_id -> status
        self.cur_offer = None      # 当前显示的那组（Group）
        self.cur_dots = (0, None)  # (排队组数, 当前第几组)
        self.seq = 0
        self.timer_max = 0
        self.timer_last_ok = None  # (墙钟, 值)
        self.restart_sample = None  # 疑似归零的首次采样，下一次走秒正常才确认
        self.last_timer_seen = None
        self.summary_popped = False
        self.run_chosen = False    # 这局有没有选过增益（重开检测用）
        self.run_joined_late = False

    # ---- 外部输入 ----
    def on_click(self, x, y):
        if not self.foreground():   # 点的是别的窗口
            return
        bx, by = self.src.to_base(x, y)
        self.clicks.append((self.clock(), bx, by))

    # ---- 每帧 ----
    def step(self):
        now = self.clock()
        self._drain()
        fg = self.foreground()
        if fg != self.was_foreground:
            self.was_foreground = fg
            log.info("游戏画面%s", "恢复可见，继续识别" if fg else "被别的窗口挡住，暂停识别")
        if not fg:
            # 切走期间整个状态冻结：不判面板关闭、不读计时器、不算超时；切回来接着来
            self.invisible_since = None
            self.restart_sample = None
            return 0.5
        visible = self._panel_visible()
        if visible:
            self.invisible_since = None
            self._handle_panel(now)
        elif self.panel_visible:
            # 防抖：连续 0.4 秒看不到才算面板关了（避免一两帧识别失败被当成关闭再打开）
            if self.invisible_since is None:
                self.invisible_since = now
            elif now - self.invisible_since >= 0.4:
                self._on_panel_closed(self.invisible_since)
                self.invisible_since = None

        if not visible and now >= self.next_result:
            self.next_result = now + self.RESULT_EVERY
            rs = V.result_score(self.src.grab(V.RESULT_BTN_SEARCH))
            if rs > 0.6:
                # 结算面板是淡入的，按钮出来时胜负/奖牌/时长可能还没显示：每秒重读，出齐了或等满 RESULT_WAIT 秒再记
                if not self.result_shown:
                    self.result_shown, self.result_since, self.result_best = True, now, {}
                if self.result_since is not None and self._on_result(force=now - self.result_since >= self.RESULT_WAIT):
                    self.result_since = None
            elif rs < 0.3:
                if self.result_since is not None:   # 没等内容出齐就离开了结算画面：用读到的最好结果
                    self._on_result(force=True, read=False)
                    self.result_since = None
                self.result_shown = False

        if now >= self.next_timer and not self.jobs:   # 后台在识别卡片时先不读计时器（OCR 不并发）
            self.next_timer = now + self.TIMER_EVERY
            self._read_timer(now)

        # 单张开局增益也能确认模式，不要求识别到完整三选一。
        if visible and self.run_id is None and V.cards_present([self.src.grab(V.CARD_BODY[1])]):
            self._start_run()

        if self.run_id and not self.summary_popped and self.timer_max >= self.SUMMARY_AT:
            self._pop_summary(f"—— 已到 {fmt(self.timer_max)}")

        if self.last_timer_seen is not None and now - self.last_timer_seen > self.NO_TIMER_TIMEOUT:
            log.info("长时间没看到计时器，按计时器结束本局")
            self._drain(wait=True)
            self._finish_by_timer("timeout")
        return 0.1 if self.panel_visible else 0.4   # 下一次采样间隔

    # ---- 三选一面板 ----
    def _panel_visible(self):
        ts = V.title_score(self.src.grab(V.TITLE_SEARCH))
        if ts > 0.6:
            return True
        # 只看到深蓝卡片、没有“选择一项增益”金字：只用来维持已经打开的面板（标题偶尔一两帧认不出），
        # 不能用来新开面板——主菜单的文明精通面板也是这种深蓝色块，曾被误认成三选一
        return self.panel_visible and V.cards_present([self.src.grab(b) for b in V.CARD_BODY])

    def _handle_panel(self, now):
        sig = V.names_signature([self.src.grab(b) for b in V.CARD_NAME])
        if not self.panel_visible:
            self.panel_visible = True
            self.panel_sig = None
        # 记录鼠标悬停的卡（金色边框）
        y0, y1 = V.CARD_EDGE_Y
        strips = [self.src.grab((x - 8, y0, x + 9, y1)) for x in V.CARD_LEFT_EDGE_X]
        slot = V.hovered_slot(strips)
        if slot is not None:
            self.hover.append((now, slot))

        # 内容变了（新弹出 / 重掷 / 翻页 / 选完自动下一个）→ 等画面稳定再识别
        if V.signature_changed(sig, self.pending_sig):
            self.pending_sig, self.pending_since = sig, now
            return
        # 弹出动画（卡片发金光）还没放完就不识别：那时名字认不准，还会被当成另一组。
        # 卡片下半部分变成均匀深蓝才算放完；万一一直不像（比如描述特别长），2 秒后照样识别。
        if not V.cards_present([self.src.grab(b) for b in V.CARD_BODY]):
            if self.unsettled_since is None:
                self.unsettled_since = now
            if now - self.unsettled_since < 2.0:
                return
        else:
            self.unsettled_since = None
        if now - self.pending_since < 0.25:
            return
        if self.ocr_done_sig is not None and not V.signature_changed(sig, self.ocr_done_sig):
            return
        # 稳定了而且是新内容：先判断上一组怎么了，再把这一组截下来交给 OCR
        frame = self.src.full()
        dots = V.dots_state(self._crop(frame, V.DOTS_ROW))
        # 重开检测：面板是重新打开的（中间关过/读过图），圈在第 1 个点，而这局已经选过增益 →
        # 同一局里选完第一组圈就会移到第 2 个点，不可能再回到第 1 个，所以一定是重开了新的一局
        if self.cur_offer is None and dots[0] and dots[1] == 0 and self.run_chosen and self.run_id:
            log.info("三选一回到第 1 组、这局已经选过增益 → 判断为重开了游戏")
            self._drain(wait=True)
            self._finish_by_timer("restart")
        if self.cur_offer is not None:
            # 只用新画面出现之前的点击/悬停判断上一组：手快时新一组上的点击可能已经发生了
            self._resolve(self.pending_since, allow_hover=False, new_dots=dots)
        self.ocr_done_sig = sig
        g = Group(frame, dots, now, self.pending_since)
        self.cur_offer, self.cur_dots = g, dots
        self._submit(g)

    # ---- OCR 排队：主循环只截图，识别在后台按顺序完成后再入库 ----
    def _ocr_frame(self, frame):
        """纯识别，不碰状态（可在后台线程跑）。"""
        cards = []
        for nb, db in zip(V.CARD_NAME, V.CARD_DESC):
            name = V.clean_name(self.ocr.text(V.prep_name(self._crop(frame, nb))))
            desc = self.ocr.text(self._crop(frame, db))
            cards.append((name, desc))
        timer = self._crop(frame, V.TIMER)
        text = self.ocr.text(timer)
        if V.parse_timer(text) is None:
            text = self.ocr.text(V.prep_name(timer))
        return cards, text

    def _submit(self, g):
        if self.pool is None:
            self._finalize(g, *self._ocr_frame(g.frame))
        else:
            self.jobs.append((g, self.pool.submit(self._ocr_frame, g.frame)))

    def _drain(self, wait=False):
        """把识别完的组按出现顺序入库；wait=True 时等全部识别完（结算/结束/弹窗前）。"""
        while self.jobs and (wait or self.jobs[0][1].done()):
            g, fut = self.jobs.popleft()
            try:
                self._finalize(g, *fut.result())
            except Exception:
                log.exception("识别三选一出错（已跳过这一组）")

    def _finalize(self, g, cards, timer_text):
        frame, dots, now = g.frame, g.dots, g.t
        g.frame = None
        if sum(1 for n, _ in cards if n) < 2:
            log.debug("像三选一但没认出名字，忽略：%s", cards)
            if self.cur_offer is g:
                self.cur_offer = None
            return
        gt = V.parse_timer(timer_text)
        # 选卡截图也可能漏掉分钟十位。它可以校准时间，但不单独触发重开。
        if gt is not None and not self._accept_timer(now, gt):
            gt = None
        if self.run_id is None:
            self._start_run(joined_late=(gt or 0) > 90)
        names = [self.store.canonical(n, d) for n, d in cards]
        key = frozenset(names)
        old = self.run_offers.get(key)
        # 还没定下来的同一组（翻页回来 / 稍后选择后再打开）不重复计数；已经选掉、重掷掉、刷新掉的再出现算新的一组
        if old is not None and self.offer_status.get(old) in ("unknown", "deferred"):
            oid = old
            log.info("再次看到同一组（不重复计数）：%s", " / ".join(names))
        else:
            self.seq += 1
            if gt is None and self.timer_last_ok:
                gt = self.timer_last_ok[1]
            oid, names = self.store.add_offer(self.run_id, self.seq, gt, cards)
            self.run_offers[key] = oid
            self.offer_status[oid] = "unknown"
            log.info("第 %d 组增益：%s（排队 %s 组，当前第 %s 组）", self.seq, " / ".join(names),
                     dots[0] or "?", (dots[1] + 1) if dots[1] is not None else "?")
            self._save_shot(frame, f"offer{self.seq}")
        g.oid, g.names = oid, names
        self._apply(g)   # 识别完之前就已经判断出结果的（手快），现在补记

    def _on_panel_closed(self, now):
        if self.cur_offer is not None:
            self._resolve(now, allow_hover=True)
        self.panel_visible = False
        self.panel_sig = self.pending_sig = self.ocr_done_sig = None
        self.unsettled_since = None
        self.cur_offer = None

    def _resolve(self, now, allow_hover, new_dots=None):
        """判断上一组的结果。
        面板关闭时（allow_hover=True）：点了卡=选了；点了“选择稍后”=稍后；没点击就看悬停边框。
        面板没关、内容换了时（new_dots 有值）：
          点了卡 / 圆点少了一个 → 选了，自动跳到下一组（连续三选一）
          点了“重掷”           → 重掷
          圆点数和当前位置都没变 → 被刷新（不是手动重掷，整组被换掉）
          圆点位置变了         → 只是翻页，不改状态
        """
        g = self.cur_offer
        status, slot = None, None
        recent = [c for c in self.clicks if g.visible_since <= c[0] and 0 < now - c[0] <= self.CLICK_WINDOW]
        for t, x, y in reversed(recent):
            hit = next((i for i, b in enumerate(V.CARD_CLICK) if in_box(x, y, b)), None)
            if hit is not None:
                status, slot = "chosen", hit
            elif in_box(x, y, V.BTN_REROLL):
                status = "rerolled"
            elif in_box(x, y, V.BTN_LATER):
                status = "deferred"
            else:
                continue
            self.clicks.remove((t, x, y))
            break
        hv = [s for t, s in self.hover if g.visible_since <= t and 0 < now - t <= self.HOVER_WINDOW]
        if status is None and allow_hover and hv:
            status, slot = "chosen", hv[-1]
        if status is None and new_dots is not None:
            (pc, ps), (nc, ns) = self.cur_dots, new_dots
            if pc and nc == pc - 1:
                status, slot = "chosen", (hv[-1] if hv else None)
            elif pc and nc == pc and ns is not None and ps is not None and ns != ps:
                return  # 翻页
            elif pc and nc == pc:
                status = "reset"
            elif not pc and not nc:
                status = "reset"   # 没有圆点（只有一组）时内容被整组换掉
        if status is None:
            status = "deferred" if allow_hover else None
        if status is None:
            return
        g.status, g.slot = status, slot
        if status == "chosen":
            self.run_chosen = True
        self._apply(g)

    def _apply(self, g):
        """把一组的结果写库。结果和 OCR 谁先完成都行，两样都齐了才写。"""
        if g.oid is None or g.status is None:
            return
        oid, status, slot = g.oid, g.status, g.slot
        prev = self.offer_status.get(oid)
        if prev in ("chosen", "rerolled", "reset"):
            return
        name = g.names[slot] if slot is not None else None
        self.store.set_offer_status(oid, status, slot, name)
        self.offer_status[oid] = status
        label = {"chosen": f"选了【{name or '?'}】", "rerolled": "重置（抓到点击）", "reset": "重置（没抓到点击）",
                 "deferred": "稍后选择/关闭"}[status]
        log.info("  → %s", label)

    # ---- 计时器 / 开局 / 结算 ----
    def _accept_timer(self, now, value):
        """周期采样和选卡共用同一条时间线。误读不能拉低基准，否则后续正确读数都会被当成跳变。"""
        if value < self.timer_max:
            return False
        if self.timer_last_ok is not None:
            last_time, last_value = self.timer_last_ok
            if value > last_value + (now - last_time) + 20:
                return False
        self.restart_sample = None
        self.last_timer_seen = now
        self.timer_last_ok = (now, value)
        self.timer_max = value
        return True

    def _confirm_restart(self, now, value, img):
        """只用相邻两次周期采样判断归零。暂停时钟、漏读分钟和单帧倒退都不足以拆局。"""
        previous, self.restart_sample = self.restart_sample, None
        if self.timer_max < 15:
            return False
        advancing = False
        if previous is not None:
            t, start = previous
            elapsed = now - t
            # 允许读秒取整、截屏和调度误差，不跨长时间遮挡拼接两个读数。
            advancing = (self.TIMER_EVERY <= elapsed <= 2 * self.TIMER_EVERY
                         and abs((value - start) - elapsed) <= 2)
        if value > 5 and not advancing:
            return False
        # 两帧各用反色留白再读一次。只有原图和处理后的数字一致，才采信这次归零。
        if V.parse_timer(self.ocr.text(V.prep_name(img))) != value:
            return False
        if advancing:
            return True
        self.restart_sample = (now, value)
        return False

    def _read_timer(self, now):
        if self.result_shown:
            self.restart_sample = None
            return
        img = self.src.grab(V.TIMER)
        v = V.parse_timer(self.ocr.text(img))
        if v is None:
            self.restart_sample = None
            if self.run_id is not None:
                # 只补读已确认的对局。仅反色能读出的时间可以向前校准，不能作为重开证据。
                retry = V.parse_timer(self.ocr.text(V.prep_name(img)))
                if retry is not None:
                    self._accept_timer(now, retry)
            return
        self.last_timer_seen = now
        if v < self.timer_max:
            if not self._confirm_restart(now, v, img):
                log.debug("忽略计时器倒退 %s → %s", fmt(self.timer_max), fmt(v))
                return
            log.info("计时器从 %s 归零并恢复走秒，确认重开", fmt(self.timer_max))
            self._finish_by_timer("restart")
        if not self._accept_timer(now, v):
            self.restart_sample = None
            return
        if self.run_id is None and self.pending_start is None:
            self.pending_start = (time.time(), v > 90)

    def _start_run(self, joined_late=False):
        civ, mission = self.read_ini()
        try:
            ver = self.game_version()
        except Exception:
            ver = None
        started_at = None
        if self.pending_start is not None:
            started_at, joined_late = self.pending_start
            self.pending_start = None
        self.run_id = self.store.new_run(civ, mission, joined_late, ver, started_at=started_at)
        self.run_joined_late = joined_late
        self.last_timer_seen = self.clock()
        log.info("===== 新的一局（#%d）%s =====", self.run_id, "（中途开始记录）" if joined_late else "")

    def _finish_by_timer(self, note):
        if self.run_id is None:
            self._reset_run()
            return
        # 没看到结算、计时器还不到 1 分钟就结束的局直接丢掉：开了马上退、关游戏、开局选完增益就重开等。
        # 重开后游戏常常给一模一样的开局三选一，留着会重复计数
        # 中途才开始记录、又没看到结算的局：开头结尾都缺，也不保存
        if self.timer_max < self.EMPTY_RUN_MAX or self.run_joined_late:
            self.store.delete_run(self.run_id)
            log.info("本局（#%d）没结算、%s（%s），不保存", self.run_id,
                     "中途才开始记录" if self.run_joined_late else f"计时器只到 {fmt(self.timer_max)}",
                     {"restart": "重开", "program_exit": "游戏关闭/程序退出", "timeout": "超时"}.get(note, note))
            self._reset_run()
            return
        self.store.finish_run(self.run_id, duration_s=self.timer_max, duration_source="timer", note=note)
        log.info("本局结束（#%d）：计时器最大 %s", self.run_id, fmt(self.timer_max))
        self._reset_run()

    def _on_result(self, force=False, read=True):
        """读结算画面。内容出齐（胜负 + 奖牌 + 时长）或 force 时入库并返回 True，否则返回 False 等下次重读。"""
        self._drain(wait=True)
        if self.run_id is None and self.pending_start is None:
            return True
        best = self.result_best
        if read:
            f = self.src.full()
            mission_lines = self.ocr.lines(self._crop(f, V.RESULT_MISSION))
            cur = {
                "outcome": self.ocr.text(self._crop(f, V.RESULT_OUTCOME)),
                "medal": self.ocr.text(self._crop(f, V.RESULT_MEDAL)),
                "diff": "".join(x for x in self.ocr.lines(self._crop(f, V.RESULT_DIFF)) if "难度" not in x),
                "mode": mission_lines[0] if len(mission_lines) > 1 else "",
                "mission": mission_lines[-1] if mission_lines else "",
            }
            time_img = self._crop(f, V.RESULT_TIME)
            if V.score_result(cur["mode"], cur["medal"]):
                cur["tstr"] = self.ocr.text(time_img, sep=" ")
            else:
                # 直接识别金字常把“45 分 2 秒”读成“45”。先提取亮字，再尝试原图。
                for img in (V.prep_name(time_img), time_img):
                    text = self.ocr.text(img, sep=" ")
                    if V.parse_result_time(text) is not None:
                        cur["tstr"] = text
                        break
            for k, v in cur.items():   # 每一项保留读到过的非空值
                if v:
                    best[k] = v
            best["frame"] = f
        complete = all(best.get(k) for k in ("outcome", "medal", "tstr"))
        if not complete and not force:
            return False
        g = lambda k: best.get(k, "")
        outcome, medal, tstr, diff, mode, mission = (g(k) for k in ("outcome", "medal", "tstr", "diff", "mode", "mission"))
        if self.run_id is None:
            # 漏看增益时，要求“再玩一次”之外还有炼狱结算的模式和奖牌。
            if mode.strip() not in ("标准", "自定义") or not medal.strip().startswith(
                    ("无奖牌", "铜牌", "银牌", "金牌", "青铜", "白银", "黄金")):
                if force:
                    self._reset_run()
                return force
            self._start_run()
        f = best.get("frame")
        # 自定义结算在存活时间的位置显示得分，OCR 可能把“3033 分”拆成“303 033”。
        dur = None if V.score_result(mode, medal) else V.parse_result_time(tstr)
        src = "result"
        if dur is None or (self.timer_max and abs(dur - self.timer_max) > 180 and dur < self.timer_max):
            dur, src = self.timer_max, "timer"
        self.store.finish_run(self.run_id, mission=mission, difficulty=diff, outcome=outcome, medal=medal,
                              duration_s=dur, duration_source=src,
                              note=f"mode={mode}; result_text={tstr}; timer_max={self.timer_max}")
        if f is not None:
            self._save_shot(f, "result")
        log.info("本局结束（#%d）：%s %s %s，存活 %s，%s", self.run_id, mission, diff, outcome, fmt(dur), medal)
        self._pop_summary(f"—— 最终结果：{outcome} 存活 {fmt(dur)}")   # 44 分钟弹过也再弹一份最终结果
        self._reset_run()
        return True

    def _pop_summary(self, reason):
        self.summary_popped = True
        self._drain(wait=True)
        import popup
        text = popup.format_summary(self.store.run_summary(self.run_id), reason)
        log.info("本局增益统计：\n%s", text)
        if self.notify and (self.notify is not popup.show or not popup.talent_loop_active()):
            self.notify(text)

    # ---- 工具 ----
    @staticmethod
    def _crop(img, box):
        x0, y0, x1, y1 = box
        return img[y0:y1, x0:x1]

    def _save_shot(self, frame, tag):
        if not self.shots_dir:
            return
        os.makedirs(self.shots_dir, exist_ok=True)
        fn = datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + f"-run{self.run_id}-{tag}.jpg"
        cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])[1].tofile(os.path.join(self.shots_dir, fn))

    def shutdown(self):
        if self.panel_visible and self.cur_offer:
            self._resolve(self.clock(), allow_hover=True)
        self._drain(wait=True)
        if self.pool:
            self.pool.shutdown()
        self._finish_by_timer("program_exit")


def fmt(s):
    if s is None:
        return "?"
    return f"{int(s) // 60} 分 {int(s) % 60} 秒"


def main():
    ap = argparse.ArgumentParser(description="帝国时代4 炼狱增益统计")
    ap.add_argument("--db", default=os.path.join(HERE, "crucible.db"))
    ap.add_argument("--monitor", type=int, default=None,
                    help="游戏所在显示器编号（看日志里的“显示器 N”）；不填就自动选主显示器/16:9 的那块")
    ap.add_argument("--shots", action="store_true", help="保存每次三选一和结算画面的截图到 shots 文件夹")
    ap.add_argument("--no-popup", action="store_true", help="44 分钟/结算时不弹出本局增益统计窗口")
    ap.add_argument("--wait-game", action="store_true",
                    help="后台常驻：等帝国时代4启动才开始识别，游戏关了就停下继续等（开机自启用这个）")
    ap.add_argument("--debug", action="store_true")
    a = ap.parse_args()

    handlers = [logging.FileHandler(os.path.join(HERE, "tracker.log"), encoding="utf-8")]
    if sys.stdout is not None:            # pythonw 后台运行时没有控制台
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(level=logging.DEBUG if a.debug else logging.INFO, format="%(asctime)s %(message)s",
                        datefmt="%H:%M:%S", handlers=handlers)
    if sys.platform == "win32":
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)   # 用物理像素坐标
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
        if not single_instance():
            log.info("已经有一个记录程序在运行（可能是开机自启的后台那个），这个就不再启动了。")
            return

    ocr = None
    try:
        if not a.wait_game:
            ocr = load_ocr()
            run_session(a, ocr, stop_on_game_exit=False)
            return
        log.info("后台等待帝国时代4启动…")
        while True:
            if not game_running():
                time.sleep(GAME_POLL)
                continue
            log.info("检测到帝国时代4已启动")
            ocr = ocr or load_ocr()   # 第一次用到才加载，之后一直留着
            run_session(a, ocr, stop_on_game_exit=True)
            log.info("帝国时代4已关闭，继续在后台等待")
    except KeyboardInterrupt:
        pass
    except Exception:
        log.exception("程序出错退出")
        raise


GAME_EXE = "RelicCardinal.exe"   # 帝国时代4（Steam 版）的进程名
GAME_POLL = 5.0                  # 等游戏时每 5 秒看一次进程
_MUTEX = None


def single_instance():
    """同一时间只允许一个记录程序（避免后台常驻的和手动双击的同时写数据库）。"""
    global _MUTEX
    import ctypes
    _MUTEX = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\CrucibleTracker")
    return ctypes.windll.kernel32.GetLastError() != 183   # 183 = ERROR_ALREADY_EXISTS


def game_running():
    import subprocess
    try:
        out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {GAME_EXE}", "/NH"], capture_output=True,
                             text=True, errors="ignore", creationflags=0x08000000).stdout   # 不弹黑窗
        return GAME_EXE.lower() in out.lower()
    except Exception:
        return True   # 查不了就当游戏开着，宁可多跑


def game_version():
    """正在运行的帝国时代4的版本号（exe 文件版本，如 17.1.12465.0）；游戏没开或读不到返回 None。"""
    import ctypes
    import subprocess
    from ctypes import wintypes
    out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {GAME_EXE}", "/NH", "/FO", "CSV"], capture_output=True,
                         text=True, errors="ignore", creationflags=0x08000000).stdout
    line = next((l for l in out.splitlines() if GAME_EXE.lower() in l.lower()), None)
    if not line:
        return None
    pid = int(line.split('","')[1])
    k32, ver = ctypes.windll.kernel32, ctypes.windll.version
    h = k32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        buf, n = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
        if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            return None
        path = buf.value
    finally:
        k32.CloseHandle(h)
    size = ver.GetFileVersionInfoSizeW(path, None)
    if not size:
        return None
    data = ctypes.create_string_buffer(size)
    ver.GetFileVersionInfoW(path, 0, size, data)
    p, ln = ctypes.c_void_p(), wintypes.UINT()
    if not ver.VerQueryValueW(data, "\\", ctypes.byref(p), ctypes.byref(ln)):
        return None
    ms, ls = ctypes.cast(p, ctypes.POINTER(wintypes.DWORD * 4)).contents[2:4]   # dwFileVersionMS / LS
    return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"


_NAME_CACHE = {}
OWN_EXES = {"python.exe", "pythonw.exe"}   # 我们自己的统计弹窗


def _process_name(pid):
    import ctypes
    from ctypes import wintypes
    if pid not in _NAME_CACHE:
        if len(_NAME_CACHE) > 200:
            _NAME_CACHE.clear()
        name, k32 = "", ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)
        if h:
            buf, n = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
            if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                name = os.path.basename(buf.value).lower()
            k32.CloseHandle(h)
        _NAME_CACHE[pid] = name
    return _NAME_CACHE[pid]


def make_game_visible(mon):
    """返回一个函数：游戏画面现在有没有被别的窗口挡住（没挡住 = True）。
    前台是游戏 / 我们自己的弹窗 / 在另一块屏幕上的窗口（比如开着的日志）→ 没挡住；
    前台窗口压在游戏那块屏幕上（Alt+Tab 切到别的程序、Win 键开始菜单）→ 挡住了。查不了就当没挡住。"""
    import ctypes
    from ctypes import wintypes
    u32 = ctypes.windll.user32
    def visible():
        try:
            hwnd = u32.GetForegroundWindow()
            if not hwnd:
                return True
            pid = wintypes.DWORD()
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            name = _process_name(pid.value)
            if not name or name == GAME_EXE.lower() or name in OWN_EXES:
                return True
            r = wintypes.RECT()
            u32.GetWindowRect(hwnd, ctypes.byref(r))
            return not covers_game((r.left, r.top, r.right, r.bottom), mon)
        except Exception:
            return True

    return visible


def covers_game(rect, mon):
    """窗口矩形 (左, 上, 右, 下) 和游戏屏重叠超过 2% 才算挡住（排除贴边阴影、1 像素重叠）。"""
    gx0, gy0 = mon["left"], mon["top"]
    gx1, gy1 = gx0 + mon["width"], gy0 + mon["height"]
    ix = max(0, min(rect[2], gx1) - max(rect[0], gx0))
    iy = max(0, min(rect[3], gy1) - max(rect[1], gy0))
    return ix * iy >= 0.02 * mon["width"] * mon["height"]


def load_ocr():
    log.info("加载 OCR 模型…")
    ocr = V.OCR()
    ocr.text(np.full((60, 300, 3), 255, np.uint8))   # 预热：第一次识别特别慢，别让它落在第一组三选一上
    return ocr


def run_session(a, ocr, stop_on_game_exit):
    """跑一段识别；stop_on_game_exit 时游戏进程没了就收尾返回。"""
    import popup
    src = ScreenSource(a.monitor)
    tr = Tracker(src, Store(a.db), ocr, shots_dir=os.path.join(HERE, "shots") if a.shots else None,
                 notify=None if a.no_popup else popup.show, async_ocr=True, game_version=game_version,
                 foreground=make_game_visible(src.mon))

    from pynput import mouse

    def on_click(x, y, button, pressed):
        if pressed and button == mouse.Button.left:
            tr.on_click(x, y)

    listener = mouse.Listener(on_click=on_click)
    listener.start()
    log.info("开始运行（%dx%d）。去打炼狱吧%s", src.mon["width"], src.mon["height"],
             "" if stop_on_game_exit else "，Ctrl+C 退出。")
    next_check = time.monotonic() + GAME_POLL
    try:
        while True:
            t0 = time.monotonic()
            if stop_on_game_exit and t0 >= next_check:
                next_check = t0 + GAME_POLL
                if not game_running():
                    break
            try:
                wait = tr.step()
            except Exception:
                log.exception("识别出错（已跳过这一帧）")
                wait = 1.0
            time.sleep(max(0.0, wait - (time.monotonic() - t0)))
    finally:
        tr.shutdown()
        listener.stop()
        log.info("本次记录结束。双击 3_查看统计.bat 看统计。")


if __name__ == "__main__":
    main()

"""离线流程测试：用 fixtures 里的真实截图（2560x1440）模拟对局，检查识别和记录逻辑。

运行：python tests/test_flow.py
"""
import logging
import os
import sys
import tempfile

from pathlib import Path
from unittest.mock import patch
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import vision as V  # noqa: E402
from store import Store  # noqa: E402
from tracker import Group, ImageSource, Tracker  # noqa: E402


def load_frame(name):
    """仅还原测试必需的区域，未采集的区域留黑。不读取任何个人游戏记录。"""
    frame = np.zeros((1440, 2560, 3), np.uint8)
    with np.load(Path(__file__).parent / "fixtures" / f"{name}.npz", allow_pickle=False) as regions:
        for key, pixels in regions.items():
            x, y = map(int, key[1:].split("_"))
            h, w = pixels.shape[:2]
            frame[y:y+h, x:x+w] = pixels
    return frame


IMG = {k: load_frame(k)
       for k in ("start", "boon", "ingame", "result",
                 # 以下是 2026-12-12 实测截图：开局二连选（第一组弹出动画中 / 动画放完 / 选完跳到第二组）和结算淡入中
                 "boon_anim", "boon2", "boon3", "result_fadein",
                 "boon_stone",    # 2026-12-12 第二次实测：“一批石料”的“一”曾被认成“-”
                 "menu_mastery",  # 2026-12-13：主菜单的文明精通面板，曾被误认成三选一
                 "restart_open")} # 2026-12-13：重开后的开局三选一（圈在第 1 个点）
A = IMG["boon"]   # 原始三选一：基岩地基 / 错误持端 / 炮灰，6 个圆点、当前第 1 个，鼠标悬停在中间
_OCR = None


def ocr():
    global _OCR
    if _OCR is None:
        _OCR = V.OCR()
    return _OCR


# ---- 用原图拼出其它画面 ----
def swap(img, a, b):
    """把第 b 张卡的名字+描述复制到第 a 张 → 一组不同的增益"""
    o = img.copy()
    xa, xb = V.CARD_NAME[a][0], V.CARD_NAME[b][0]
    o[585:860, xa:xa + 325] = img[585:860, xb:xb + 325]
    return o


def drop_last_dot(img):
    o = img.copy()
    o[308:346, 1392:1430] = A[308:346, 1060:1098]
    return o


def move_ring_to_second(img):
    o = img.copy()
    o[308:346, 1136:1174] = A[308:346, 1238:1276]   # 第 1 个位置放普通圆点
    o[308:346, 1187:1225] = A[308:346, 1136:1174]   # 圈移到第 2 个
    return o


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Sim:
    def __init__(self):
        self.clock, self.src = Clock(), ImageSource()
        db = os.path.join(tempfile.mkdtemp(), "t.db")
        self.popups = []
        self.tr = Tracker(self.src, Store(db), ocr(), clock=self.clock, read_ini=lambda: ("9005920", "9007933"),
                          notify=self.popups.append)

    def play(self, img, seconds, click=None, click_after=0.6):
        self.src.set(img)
        start, end, done = self.clock.t, self.clock.t + seconds, False
        while self.clock.t < end:
            if click and not done and self.clock.t >= start + click_after:
                self.tr.on_click(*click)
                done = True
            self.clock.t += self.tr.step()

    def data(self):
        return self.tr.store.export()


def test_full_run():
    s = Sim()
    s.play(IMG["start"], 3)                          # 选关界面：不开局
    s.play(A, 3)                                     # 三选一 → 开局 + 识别
    s.play(A, 2, click=(1280, 800))                  # 点中间
    s.play(IMG["ingame"], 3)                         # 关闭 → 选了中间
    s.play(IMG["result"], 3)                         # 结算
    d = s.data()
    run = d["runs"][0]
    assert len(d["runs"]) == 1
    assert (run["duration_s"], run["duration_source"]) == (42, "result"), run
    assert (run["mission"], run["difficulty"], run["outcome"], run["medal"]) == ("地峡入侵", "疯狂", "失败", "无奖牌"), run
    assert [a["name"] for a in d["appearances"]] == ["基岩地基", "错误持端", "炮灰"]
    o = d["offers"][0]
    assert (o["status"], o["chosen_slot"], o["chosen_name"]) == ("chosen", 1, "错误持端"), o
    # 没到 44 分钟 → 结算时弹一次统计
    assert len(s.popups) == 1, s.popups
    p = s.popups[0]
    assert "最终结果" in p and "【选了】错误持端" in p and "基岩地基" in p and "炮灰" in p, p
    assert "重置 0" in p and "重掷" not in p and "刷新" not in p, p


def test_summary_popup_at_44min():
    """打到 44 分钟弹出本局统计（只弹一次），结算时再弹一份最终结果。"""
    s = Sim()
    B = swap(A, 0, 2)
    C = swap(A, 1, 0)
    t0, start = s.clock.t, 43 * 60 + 40
    real_parse = V.parse_timer
    # 假装计时器从 43:40 开始跟着（模拟的）墙钟走
    V.parse_timer = lambda txt: int(start + s.clock.t - t0) if real_parse(txt) is not None else None
    try:
        s.play(A, 1.5)
        s.play(A, 1.0, click=(1370, 1130))           # 重掷
        s.play(B, 1.5)                               # 同样圆点、没点击 → 被刷新
        s.play(C, 1.5)
        s.play(C, 1.0, click=(820, 800))             # C = 基岩地基/基岩地基/炮灰，选第 1 张
        s.play(IMG["ingame"], 3)
        assert s.popups == [] and s.tr.timer_max < 44 * 60, (s.popups, s.tr.timer_max)   # 不到 44 分钟不弹
        s.play(IMG["ingame"], 30)                    # 走过 44:00
        assert len(s.popups) == 1, (s.popups, s.tr.timer_max)
        s.play(IMG["ingame"], 6)
        s.play(IMG["result"], 3)
    finally:
        V.parse_timer = real_parse
    assert len(s.popups) == 2, s.popups              # 结算再弹一份最终结果
    assert "最终结果" in s.popups[1] and "已到 44 分" not in s.popups[1], s.popups[1]
    assert "共 3 组" in s.popups[1] and "重置 2" in s.popups[1], s.popups[1]
    p = s.popups[0]
    st = [(o["status"], o["chosen_name"]) for o in s.data()["offers"]]
    assert st == [("rerolled", None), ("reset", None), ("chosen", "基岩地基")], st
    # 点了按钮的和没抓到点击的都算“重置”
    assert "已到 44 分" in p and "共 3 组" in p and "重置 2" in p and "重掷" not in p and "刷新" not in p, p
    assert "【选了】基岩地基" in p and "基岩地基×3" in p and "错误持端×2" in p and "炮灰×4" in p, p
    assert p.count("→ 重置") == 2 and "→ 选了【基岩地基】" in p, p


def test_reroll_defer_revisit():
    s = Sim()
    B = swap(A, 0, 2)
    s.play(A, 1.5)
    s.play(A, 1.0, click=(1370, 1130))               # 点“重掷”
    s.play(B, 1.5)
    s.play(B, 1.0, click=(1190, 1130))               # 点“选择稍后”
    s.play(IMG["ingame"], 1.0)
    s.play(B, 1.5, click=(820, 800))                 # 重新打开同一组（不重复计数），点第 1 张
    s.play(IMG["ingame"], 1.0)
    st = [(o["status"], o["chosen_name"]) for o in s.data()["offers"]]
    assert st == [("rerolled", None), ("chosen", "炮灰")], st


def test_consecutive_refresh_browse():
    s = Sim()
    B = swap(A, 0, 2)                                # 同样 6 个圆点 → 没点击就被换掉 = 被刷新
    C5 = drop_last_dot(swap(A, 1, 0))                # 圆点少一个 → 上一组被选（悬停在中间）
    D5 = move_ring_to_second(drop_last_dot(swap(A, 2, 1)))  # 圈移到第 2 个 → 只是翻页
    s.play(A, 1.5)
    s.play(B, 1.5)
    s.play(C5, 1.5)
    s.play(D5, 1.5)
    s.play(IMG["ingame"], 1.0)                       # 关闭 → 按悬停算选了中间
    st = [(o["status"], o["chosen_name"]) for o in s.data()["offers"]]
    assert st == [("reset", None), ("chosen", "错误持端"), ("unknown", None), ("chosen", "错误持端")], st


def test_fast_double_pick_realtime():
    """开局连续两次三选一，每组只看 0.5 秒就点（比 OCR 一组还快）。按真实时间跑，后台识别不能漏组。"""
    import time
    G2 = drop_last_dot(swap(A, 1, 0))                # 选完第一组自动跳出第二组（圆点少一个）
    src = ImageSource()
    tr = Tracker(src, Store(os.path.join(tempfile.mkdtemp(), "t.db")), ocr(),
                 read_ini=lambda: ("9005920", "9007933"), async_ocr=True)
    t0 = time.monotonic()
    c1, c2 = t0 + 0.5, t0 + 1.0
    timeline = [(t0, A), (c1 + 0.15, G2), (c2 + 0.15, IMG["ingame"])]
    clicks = [(c1, 820, 800), (c2, 1740, 800)]       # 第一组点第 1 张，第二组点第 3 张
    while time.monotonic() < c2 + 3:
        now = time.monotonic()
        src.set([im for t, im in timeline if t <= now][-1])
        while clicks and clicks[0][0] <= now:
            tr.clicks.append(clicks.pop(0))
        wait = tr.step()
        time.sleep(max(0.0, wait - (time.monotonic() - now)))
    tr._drain(wait=True)                             # 等后台识别完再看（不调 shutdown：不到 1 分钟的局退出时不保存）
    st = [(o["status"], o["chosen_name"]) for o in tr.store.export()["offers"]]
    tr.pool.shutdown()
    assert st == [("chosen", "基岩地基"), ("chosen", "炮灰")], st


def test_name_ocr():
    """实测截图里的增益名要一字不差（以前会把“唯一幸存者”认成“幸存者”、“温顺者”认成“显顺者”）。"""
    names = lambda im: [V.clean_name(ocr().text(V.prep_name(im[y0:y1, x0:x1]))) for x0, y0, x1, y1 in V.CARD_NAME]
    assert names(IMG["boon2"]) == ["唯一幸存者", "全副武装", "重装弩手"], names(IMG["boon2"])
    assert names(IMG["boon3"]) == ["沼泽地", "温顺者", "升级轮盘"], names(IMG["boon3"])
    assert names(A) == ["基岩地基", "错误持端", "炮灰"], names(A)
    assert names(IMG["boon_stone"]) == ["重装弩手", "一批石料", "基岩地基"], names(IMG["boon_stone"])
    assert V.clean_name("温)顺者") == "温顺者" and V.clean_name("-批石料") == "一批石料"


def test_opening_double_pick_real_shots():
    """实测开局：第一组先放弹出动画（卡片发金光），动画中不能识别成单独一组；选完跳到第二组（圈移到第 2 个点）。"""
    s = Sim()
    s.play(IMG["boon_anim"], 1.0)                    # 弹出动画
    s.play(IMG["boon2"], 1.5)
    s.play(IMG["boon2"], 0.8, click=(1280, 800), click_after=0.3)   # 选中间“全副武装”
    s.play(IMG["boon3"], 1.5)
    s.play(IMG["boon3"], 0.8, click=(1280, 800), click_after=0.3)   # 选中间“温顺者”
    s.play(IMG["ingame"], 1.0)
    d = s.data()
    st = [(o["status"], o["chosen_name"]) for o in d["offers"]]
    assert st == [("chosen", "全副武装"), ("chosen", "温顺者")], st
    assert [a["name"] for a in d["appearances"]] == ["唯一幸存者", "全副武装", "重装弩手", "沼泽地", "温顺者", "升级轮盘"]


def test_result_fade_in():
    """结算面板淡入时胜负/奖牌/时长还没显示，要等出齐再读，不能直接退回计时器时长。"""
    s = Sim()
    s.play(A, 1.5)
    s.play(A, 1.0, click=(1280, 800))
    s.play(IMG["ingame"], 1.0)
    s.play(IMG["result_fadein"], 3)                  # 淡入中：先不入库
    assert s.data()["runs"][0]["ended_at"] is None and s.popups == []
    s.play(IMG["result"], 3)                         # 出齐了
    run = s.data()["runs"][0]
    assert (run["outcome"], run["medal"], run["duration_s"], run["duration_source"]) == ("失败", "无奖牌", 42, "result"), run
    assert len(s.popups) == 1 and "失败" in s.popups[0], s.popups

    s2 = Sim()                                       # 一直出不齐：等满 8 秒照样入库，用计时器时长
    s2.play(A, 1.5)
    s2.play(IMG["result_fadein"], 10)
    run = s2.data()["runs"][0]
    assert run["ended_at"] and run["duration_source"] == "timer", run
    assert len(s2.popups) == 1, s2.popups


def test_custom_score_not_duration():
    """自定义速刷实测，3033 是分数，约 5 分钟的对局不能混进长局统计。"""
    s = Sim()
    s.tr._start_run()
    s.tr.timer_max = 295
    s.play(load_frame("custom_result"), 10)
    run = s.data()["runs"][0]
    assert (run["duration_s"], run["duration_source"], run["outcome"]) == (295, "timer", "胜利"), run
    assert V.score_result("自定义", "") and V.score_result("", "青铜 II")
    for raw in ("3033 分", "303 033", "2,506 分"):
        assert V.parse_result_time(raw) is None


def test_panel_input_window():
    """上一画面的点击、悬停不能算作当前组。稳定之前点卡仍有效。"""
    s = Sim()
    for clicked in (False, True):
        group = Group(None, (6, 0), 1001.3, visible_since=1001.0)
        s.tr.cur_offer = group
        s.tr.clicks.append((1000.8, 820, 800))
        s.tr.hover.append((1000.9, 0))
        if clicked:
            s.tr.clicks.append((1001.1, 1740, 800))
        s.tr._resolve(1001.5, allow_hover=True)
        assert (group.status, group.slot) == (("chosen", 2) if clicked else ("deferred", None))


def sample_timer(s, elapsed, text, second=None):
    s.clock.t += elapsed
    s.src.set(IMG["ingame"])
    with patch.object(s.tr.ocr, "text", side_effect=[text, text if second is None else second]):
        s.tr._read_timer(s.clock.t)


def test_long_game_not_split():
    """实测曾把 20:27 后的时钟读成 00:33，随后 30:00 和 40:00 都进不了同一局。"""
    s = Sim()
    s.tr._start_run()
    rid = s.tr.run_id
    cards = [("甲", ""), ("乙", ""), ("丙", "")]
    s.tr._finalize(Group(A, (6, 3), s.clock.t), cards, "20:00")
    sample_timer(s, 27, "20:27")
    sample_timer(s, 6, "00:33")
    sample_timer(s, 5, "00:38")
    sample_timer(s, 5, "19:43")  # 轻微倒退同样不能污染下一次读数的基准
    assert s.tr.run_id == rid and s.tr.timer_last_ok == (1027, 1227)
    sample_timer(s, 5, "20:48")
    assert s.tr.timer_max == 1248
    # 真实选卡计时器和结算金字样本，未采集整张画面。
    long_time = load_frame("long_time")
    s.clock.t = 1600
    t = s.tr.ocr.text(s.tr._crop(long_time, V.TIMER))
    s.tr._finalize(Group(A, (6, 4), s.clock.t), [("丁", ""), *cards[1:]], t)
    s.clock.t += 600
    s.src.set(load_frame("timer_dim"))
    s.tr._read_timer(s.clock.t)
    assert s.tr.timer_max == 2400
    sample_timer(s, 300, "45:00")
    result = IMG["result"].copy()
    x, y, x1, y1 = V.RESULT_TIME
    result[y:y1, x:x1] = long_time[y:y1, x:x1]
    s.play(result, 3)
    run, = s.data()["runs"]
    assert run["id"] == rid and run["duration_source"] == "result" and run["duration_s"] == 2702, run
    assert [o["game_time_s"] for o in s.data()["offers"]] == [1200, 1800]


def test_dim_timer_on_card():
    s = Sim()
    frame = A.copy()
    x, y, x1, y1 = V.TIMER
    frame[y:y1, x:x1] = load_frame("timer_dim")[y:y1, x:x1]
    s.tr._submit(Group(frame, (6, 5), s.clock.t))
    assert s.data()["offers"][0]["game_time_s"] == 2400


def test_restart_requires_confirmation():
    s = Sim()
    s.tr._start_run()
    sample_timer(s, 0, "20:00")
    sample_timer(s, 5, "00:01")
    sample_timer(s, 5, "20:10")
    sample_timer(s, 5, "00:01", "20:15")  # 原图和反色结果不一致
    sample_timer(s, 5, "00:06")
    sample_timer(s, 5, "00:02")
    sample_timer(s, 5, "00:02")  # 停在原位
    sample_timer(s, 5, "", "00:07")  # 补读不能作为重开证据
    sample_timer(s, 5, "00:07")
    sample_timer(s, 5, "00:02")
    sample_timer(s, 60, "00:07")  # 隔太久
    assert s.tr.timer_max == 1210 and s.tr.run_id and not s.data()["runs"][0]["ended_at"]
    sample_timer(s, 5, "00:01")
    sample_timer(s, 5, "00:06")
    assert s.tr.timer_max == 6 and s.tr.run_id is None and s.tr.pending_start
    run, = s.data()["runs"]
    assert run["duration_s"] == 1210 and run["note"] == "restart"


def test_result_without_units():
    assert V.parse_result_time(" 45 ") is None
    s = Sim()
    s.tr._start_run()
    sample_timer(s, 0, "45:01")
    s.tr.result_best = dict(mode="标准", outcome="胜利", medal="金牌", tstr="45")
    assert s.tr._on_result(force=True, read=False)
    run, = s.data()["runs"]
    assert (run["duration_s"], run["duration_source"]) == (2701, "timer")


def test_card_timer_jump():
    s = Sim()
    s.tr._start_run()
    s.tr.timer_last_ok, s.tr.timer_max = (1000, 10), 10
    s.tr._finalize(Group(A, (6, 0), 1003), [("甲", ""), ("乙", ""), ("丙", "")], "44:10")
    assert s.tr.timer_max == 10 and s.data()["offers"][0]["game_time_s"] == 10


def test_talent_popup_guard():
    """用独立名称测试互斥量，测试期间不影响真实速刷会话。"""
    import popup
    if sys.platform != "win32":
        return
    import ctypes
    import uuid
    name = "Local\\CrucibleTest" + uuid.uuid4().hex
    kernel = ctypes.windll.kernel32
    kernel.CreateMutexW.restype = ctypes.c_void_p
    with patch.object(popup, "TALENT_MUTEX", name):
        assert not popup.talent_loop_active()
        handle = kernel.CreateMutexW(None, False, name)
        assert handle
        try:
            assert popup.talent_loop_active()
        finally:
            kernel.CloseHandle(ctypes.c_void_p(handle))
        assert not popup.talent_loop_active()


def test_export_history():
    """导出的两张表：每局一行（带游戏版本），每组三选一一行。"""
    import csv
    import export
    s = Sim()
    s.tr.game_version = lambda: "17.1.12465.0"
    s.play(A, 1.5)
    s.play(A, 1.0, click=(1370, 1130))               # 重置
    s.play(swap(A, 0, 2), 1.5)
    s.play(swap(A, 0, 2), 1.0, click=(820, 800))     # 选第 1 张“炮灰”
    s.play(IMG["ingame"], 1.0)
    s.play(IMG["result"], 3)
    out = tempfile.mkdtemp()
    files, nr, no = export.export(s.tr.store.db.execute("PRAGMA database_list").fetchone()[2], out)
    assert (nr, no) == (1, 2), (nr, no)
    rows = list(csv.DictReader(open(os.path.join(out, "历史记录_对局.csv"), encoding="utf-8-sig")))
    r = rows[0]
    assert (r["游戏版本"], r["任务"], r["结果"], r["存活"], r["重置"], r["选了的增益"]) == \
        ("17.1.12465.0", "地峡入侵", "失败", "0:42", "1", "炮灰"), r
    offers = list(csv.DictReader(open(os.path.join(out, "历史记录_三选一.csv"), encoding="utf-8-sig")))
    assert [(o["结果"], o["选了"]) for o in offers] == [("重置", ""), ("选了", "炮灰")], offers


def test_read_local_ini():
    """游戏的 local.ini 第一行是“[]”，以前用 configparser 会整个读失败。"""
    import tracker
    p = os.path.join(tempfile.mkdtemp(), "local.ini")
    with open(p, "w", encoding="utf-8") as f:
        f.write("[]\nactiveprofileid=0\nrogue_mode_selected_mission_key=9000911\nrogue_mode_selected_race_key=9005920\n")
    old, tracker.LOCAL_INI = tracker.LOCAL_INI, p
    try:
        assert tracker.read_local_ini() == ("9005920", "9000911")
    finally:
        tracker.LOCAL_INI = old


def test_empty_run_discarded():
    """没看到结算、计时器不到 1 分钟就结束的局不保存（不管有没有三选一）；打过 1 分钟的照样保存。"""
    s = Sim()
    s.play(IMG["ingame"], 3)                         # 只看到计时器，等确认模式
    assert s.tr.run_id is None and s.tr.pending_start and s.tr.timer_max < 60, (s.tr.run_id, s.tr.timer_max)
    s.tr.shutdown()                                  # 关游戏
    assert s.data()["runs"] == [], s.data()["runs"]

    s2 = Sim()                                       # 开局选了增益，没打满 1 分钟就关游戏：也不保存
    s2.play(A, 1.5)
    s2.play(IMG["ingame"], 1.0)
    s2.tr.shutdown()
    assert s2.data()["runs"] == [], s2.data()["runs"]

    s3 = Sim()                                       # 打了 2 分钟再关游戏：保存（按计时器结束）
    s3.play(A, 1.5)
    s3.play(IMG["ingame"], 1.0)
    s3.tr.timer_max = 120
    s3.tr.shutdown()
    d = s3.data()
    assert len(d["runs"]) == 1 and d["runs"][0]["note"] == "program_exit" and len(d["offers"]) == 1, d["runs"]

    s4 = Sim()                                       # 打到一半才开始记录、没结算就重开/关游戏：也不保存
    s4.tr._start_run(joined_late=True)
    s4.tr.timer_max = 600
    s4.tr.shutdown()
    assert s4.data()["runs"] == [], s4.data()["runs"]


def test_other_modes():
    s = Sim()
    # 即使未确认模式，计时器也必须在近零后继续走秒才切换时间线。
    for elapsed, seconds, expected in ((0, 0, 0), (2700, 2700, 2700), (5, 1, 2700), (5, 6, 6), (1800, 1800, 1800)):
        s.clock.t += elapsed
        with patch.object(V, "parse_timer", return_value=seconds):
            s.play(IMG["ingame"], 1)
        assert s.tr.timer_max == expected, (seconds, s.tr.timer_max)
        assert not s.data()["runs"] and not s.popups
    s.tr.result_best = dict(outcome="胜利", mode="标准", tstr="30 分 00 秒")
    assert s.tr._on_result(force=True, read=False)
    assert not s.data()["runs"] and not s.popups and s.tr.pending_start is None
    s.play(IMG["ingame"], 4)
    s.tr.timer_max = 2700
    s.tr.shutdown()
    assert not s.data()["runs"] and not s.popups


def test_single_and_result_only():
    s = Sim()
    s.play(load_frame("single"), 1.5)
    s.tr.timer_max = 269
    s.tr.shutdown()
    assert len(s.data()["runs"]) == 1 and not s.data()["offers"]
    for name in ("result", "custom_result"):
        s = Sim()
        s.play(IMG["ingame"], 3)
        start, late = s.tr.pending_start
        s.play(load_frame(name), 10)
        run, = s.data()["runs"]
        assert run["started_at"] == start and run["joined_late"] == late and run["ended_at"]


def test_excluded_history():
    s = Sim()
    s.play(A, 1.5)
    store = s.tr.store
    before = store.export()
    assert before["offers"] and before["appearances"]
    store.db.execute("INSERT INTO excluded_runs VALUES (?, ?)", (s.tr.run_id, "其他模式"))
    assert all(not store.export()[k] for k in ("runs", "offers", "appearances"))
    store.db.rollback()
    assert store.export() == before


def test_menu_not_panel():
    """主菜单文明精通面板的深蓝色块像卡片，但没有“选择一项增益”金字，不能当成三选一（也不能因此开局）。"""
    s = Sim()
    s.play(IMG["menu_mastery"], 3)
    d = s.data()
    assert d["runs"] == [] and d["offers"] == [], d


def test_restart_after_pick():
    """开局选完增益就重开：新的一局又从第 1 组开始（圈回到第 1 个点），而且常常还是同样三张卡。
    要切成新的一局；被重开的那局没结算、计时器不到 1 分钟，不保存。"""
    R = IMG["restart_open"]                          # 重装长枪兵 / 全副武装 / 一批食物，圈在第 1 个点
    s = Sim()
    s.play(R, 1.5)
    s.play(R, 0.8, click=(820, 800), click_after=0.3)   # 选“重装长枪兵”
    s.play(IMG["start"], 3)                          # 重开 → 读图
    s.play(R, 1.5)                                   # 新的一局，还是同样三张
    s.play(R, 0.8, click=(1280, 800), click_after=0.3)  # 这次选“全副武装”
    s.play(IMG["ingame"], 1.0)
    s.play(IMG["result"], 3)
    d = s.data()
    assert len(d["runs"]) == 1, d["runs"]            # 被重开的那局没留下
    st = [(o["status"], o["chosen_name"]) for o in d["offers"]]
    assert st == [("chosen", "全副武装")], st


def test_alt_tab_ignored():
    """三选一开着时 Alt+Tab 切走：别的窗口挡住画面不算面板关闭，在别的窗口里的点击也不算点卡片。"""
    s = Sim()
    fg = [True]
    s.tr.foreground = lambda: fg[0]
    s.play(A, 1.5)
    fg[0] = False                                    # 切到别的窗口
    s.play(IMG["start"], 3, click=(820, 800))        # 在别的窗口里点到了第 1 张卡的位置
    fg[0] = True                                     # 切回游戏
    s.play(A, 1.5)
    s.play(A, 0.8, click=(1740, 800), click_after=0.3)  # 真正选第 3 张“炮灰”
    s.play(IMG["ingame"], 1.0)
    st = [(o["status"], o["chosen_name"]) for o in s.data()["offers"]]
    assert st == [("chosen", "炮灰")], st


def test_covers_game():
    """只有压在游戏那块屏上的窗口才算挡住；另一块屏上开着的日志、贴边的阴影不算。"""
    from tracker import covers_game
    game = {"left": 0, "top": 0, "width": 2560, "height": 1440}
    assert not covers_game((-1080, -200, 0, 1720), game)       # 左边竖屏上的日志窗口，正好贴边
    assert not covers_game((-1090, 100, 8, 900), game)         # 跨过来 8 像素的阴影
    assert covers_game((0, 0, 2560, 1400), game)               # 最大化在游戏屏上的浏览器
    assert covers_game((0, 840, 800, 1440), game)              # Win 键开始菜单
    assert not covers_game((3000, 0, 4000, 800), game)


def test_dots():
    assert V.dots_state(A[300:352, 900:1660]) == (6, 0)
    assert V.dots_state(drop_last_dot(A)[300:352, 900:1660]) == (5, 0)
    assert V.dots_state(move_ring_to_second(A)[300:352, 900:1660]) == (6, 1)


def test_screen_detectors():
    title = lambda im: V.title_score(im[370:465, 1135:1425])
    retry = lambda im: V.result_score(im[1266:1358, 140:506])
    assert title(A) > 0.7 and all(title(IMG[k]) < 0.3 for k in ("start", "ingame", "result"))
    assert retry(IMG["result"]) > 0.7 and all(retry(IMG[k]) < 0.3 for k in ("start", "ingame", "boon"))


def test_parsers():
    assert V.parse_timer("00:27") == 27 and V.parse_timer("1:02:03") == 3723 and V.parse_timer("0O:27") == 27
    assert V.parse_result_time("42 秒") == 42 and V.parse_result_time("42 #") == 42
    assert V.parse_result_time("25 分 3 秒") == 1503 and V.parse_result_time("45分0秒") == 2700


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    tests = [v for k, v in dict(globals()).items() if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print("✅", t.__name__)
        except AssertionError as e:
            failed += 1
            print("❌", t.__name__, e)
    sys.exit(1 if failed else 0)

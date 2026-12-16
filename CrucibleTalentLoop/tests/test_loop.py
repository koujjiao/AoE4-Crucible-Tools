"""离线测试。真实截图检查识别，模拟时钟与输入检查操作顺序，不发送键鼠事件。"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import vision as V
from screen import ImageSource
from talent_loop import Hotkeys, wake_loop, TalentLoop, StopLoop, GameControls, FocusLost


def load_frame(name):
    """仅还原测试必需的区域，未采集的区域留黑。不读取任何个人游戏记录。"""
    frame = np.zeros((1440, 2560, 3), np.uint8)
    with np.load(Path(__file__).parent / "fixtures" / f"{name}.npz", allow_pickle=False) as regions:
        for key, pixels in regions.items():
            x, y = map(int, key[1:].split("_"))
            h, w = pixels.shape[:2]
            frame[y:y+h, x:x+w] = pixels
    return frame


class Frames(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ocr = V.OCR()

    def frame(self, name):
        src = ImageSource()
        src.set(load_frame(name))
        return src

    def test_start(self):
        for name, expected in [("lobby", (2266, 1156)), ("loaded", (313, 928)), ("start", (314, 1133))]:
            pos = V.start_button(self.frame(name), self.ocr)
            self.assertLess(max(abs(a-b) for a, b in zip(pos, expected)), 5)

    def test_cards(self):
        for name, count in [("single", 1), ("restart_open", 3), ("menu_mastery", 0),
                            ("ingame", 0), ("result", 0), ("garrison", 0)]:
            src = self.frame(name)
            self.assertEqual(V.card_count(src, self.ocr), count)
            self.assertIsNone(V.start_button(src, self.ocr))

    def test_purple_hover(self):
        for name, slot in [("single", 1), ("restart_open", 0),
                              ("restart_open", 1), ("restart_open", 2)]:
            src = self.frame(name)
            left, top, right, bottom = V.CARD_BODY[slot]
            src.img[top:bottom, left:right] = (63, 35, 41)
            src.img[bottom-12:bottom, left:right] = (80, 180, 245)
            n = V.card_count(src, self.ocr)
            self.assertEqual(n, 1 if name == "single" else 3)
            if name == "single":
                src.img[1075:1170, 1180:1380] = 0
                self.assertEqual(V.card_count(src, self.ocr), 1)
                src.img[585:655, 1118:1445] = 0
                self.assertEqual(V.card_count(src, self.ocr), 0)

    def test_single_purple_then_two_groups(self):
        src, g = self.frame("single"), FakeGame()
        src.img[850:1000, 1140:1420] = (63, 35, 41)
        panels = iter(["restart_open", "restart_open", "garrison"])
        def click(pos, right=False):
            FakeGame.click(g, pos, right)
            if not right:
                src.set(self.frame(next(panels)).img)
                src.img[850:1000, 680:960] = (56, 32, 36)
        g.click = click
        loop = TalentLoop(src, self.ocr, g, lambda: g.time)
        with patch.object(V, "grants_choices", side_effect=[True, False, False]):
            loop.opening()
        self.assertEqual(g.events, [("左键", (1280, 825))] * 3 +
                         [("框选", *V.UNIT_BOX), ("右键", V.TOWN_CENTER)])

    def test_garrison(self):
        src = self.frame("garrison")
        self.assertIn("7/15", self.ocr.text(src.grab(V.GARRISON)))
        self.assertFalse(V.bronze_reached("", self.ocr.text(src.grab(V.BRONZE_TASKS))))

    def test_result(self):
        self.assertGreater(V.result_score(self.frame("result").grab(V.RESULT_BTN_SEARCH)), 0.6)
        self.assertLess(V.result_score(self.frame("ingame").grab(V.RESULT_BTN_SEARCH)), 0.3)

    def test_medal_and_menu(self):
        notice = self.ocr.text(self.frame("bronze").grab(V.BRONZE_NOTICE))
        self.assertTrue(V.bronze_reached(notice, ""))
        for name in ("bronze_tasks", "bronze_ii"):
            tasks = self.ocr.text(self.frame(name).grab(V.BRONZE_TASKS))
            self.assertTrue(V.bronze_reached("", tasks))
        self.assertIn("结束游戏", self.ocr.text(self.frame("menu").grab(V.END_BUTTON)))
        self.assertIn("结束游戏", self.ocr.text(self.frame("confirm").grab(V.END_QUESTION)))
        victory = self.frame("custom_result")
        self.assertIn("胜利", self.ocr.text(victory.grab(V.RESULT_OUTCOME)))
        self.assertGreater(V.result_score(victory.grab(V.RESULT_BTN_SEARCH)), 0.6)

    def test_replay_two_rounds(self):
        """按真实截图走两次完整流程。模拟第二局直接读条且错过中央铜牌提示。"""
        src = self.frame("lobby")
        game = FakeGame()
        screens = iter(["loaded", "single", "garrison", "bronze", "menu", "confirm", "custom_result",
                        "loaded", "single", "garrison", "bronze_tasks", "menu", "confirm", "custom_result"])

        def advance():
            src.set(self.frame(next(screens)).img)

        def click(pos, right=False):
            FakeGame.click(game, pos, right)
            advance()

        game.click = click
        game.escape = advance
        TalentLoop(src, self.ocr, game, lambda: game.time).run(2)
        self.assertIsNone(next(screens, None))
        self.assertEqual(game.events.count(("左键", (323, 1312))), 1)
        self.assertEqual(game.events.count(("右键", V.TOWN_CENTER)), 2)
        self.assertEqual(game.events.count(("左键", V.END_YES)), 2)


class FakeGame:
    def __init__(self):
        self.time = 0
        self.events = []

    def check(self):
        pass

    def sleep(self, t):
        self.time += t

    def click(self, pos, right=False):
        self.events.append(("右键" if right else "左键", pos))

    def drag(self, start, end):
        self.events.append(("框选", start, end))

    def escape(self):
        self.events.append("暂停")

    def grab(self, area):
        return area

    def text(self, area):
        return self.data.get(area, "")


class Flow(unittest.TestCase):
    def setUp(self):
        self.game = g = FakeGame()
        self.loop = TalentLoop(g, g, g, lambda: g.time)
        g.data = {V.TIMER: "04:29", V.BRONZE_NOTICE: "青铜I：2400",
                  V.END_BUTTON: "结束游戏", V.END_QUESTION: "确定要结束游戏吗？",
                  V.RESULT_OUTCOME: "胜利"}

    def test_two_rounds(self):
        # 首局点两次开始、单卡接三选一。下一局直接进单卡，完成后停在结算页。
        with patch.object(V, "card_count", side_effect=[0, 0, 1, 1, 3, 3, 1, 1]), \
             patch.object(V, "start_button", side_effect=[(2266, 1156), (313, 928)]), \
             patch.object(V, "title_score", side_effect=[1, 0, 0, 0, 0]), \
             patch.object(self.loop, "result", side_effect=[False, True, True, False, False, True, True]), \
             patch.object(self.loop, "read", side_effect=lambda area: next(times) if area == V.TIMER else self.game.text(area)):
            times = iter(["00:02", "04:29", "00:03", "04:33"])
            self.loop.run(2)
        pick = ("左键", (1280, 825))
        tail = [("框选", *V.UNIT_BOX), ("右键", V.TOWN_CENTER), "暂停",
                ("左键", (1280, 884)), ("左键", V.END_YES)]
        self.assertEqual(self.game.events, [("左键", (2266, 1156)), ("左键", (313, 928)), pick, pick]
                         + tail + [("左键", (323, 1312)), pick] + tail)

    def test_extra_two(self):
        g = self.game
        g.data[V.TIMER] = "00:01"
        g.data[(1120, 690, 1440, 780)] = "立即获得 2 次增益选择。"
        self.assertFalse(V.grants_choices("立即获得2个随机增益。"))
        def click(pos):
            FakeGame.click(g, pos)
            g.data.pop((1120, 690, 1440, 780), None)
        g.click = click
        def title(_):
            return float((len(g.events) == 1 and g.time >= 3) or
                         (len(g.events) == 2 and g.time >= 6))
        with patch.object(V, "title_score", side_effect=title), \
                patch.object(V, "card_count", return_value=3):
            self.loop.choose_cards(1)
        self.assertEqual(g.events, [("左键", (1280, 825))] * 3)
        self.assertEqual(self.loop.extra, 0)

    def test_no_medal(self):
        self.game.data[V.BRONZE_NOTICE] = ""
        self.game.data[V.BRONZE_TASKS] = "青铜 I：2400"
        with patch.object(self.loop, "result", return_value=False), self.assertRaises(StopLoop):
            self.loop.finish()
        self.assertEqual(self.game.events, [])
        self.assertTrue(V.bronze_reached("", "青铜I:2,400 青铜II:2,800"))

    def test_deselect_then_escape(self):
        # 选中奇观时第一次 Esc 只取消选中。
        self.game.data[V.END_BUTTON] = ""
        def key():
            self.game.events.append("暂停")
            if len(self.game.events) == 2:
                self.game.data[V.END_BUTTON] = "结束游戏"
        self.game.escape = key
        with patch.object(self.loop, "result", side_effect=[False, True, True]):
            self.loop.finish()
        self.assertEqual(self.game.events, ["暂停", "暂停", ("左键", (1280, 884)), ("左键", V.END_YES)])

    def test_resume_only_after_medal(self):
        self.game.data[V.BRONZE_TASKS] = "青铜 I：2400"
        with self.assertRaises(StopLoop):
            self.loop.run(1, resume=True)
        self.assertEqual(self.game.events, [])
        self.game.data[V.BRONZE_TASKS] = "青铜 II：2800 青铜 III：3400"
        with patch.object(self.loop, "result", return_value=True):
            self.loop.run(1, resume=True)
        self.assertEqual(self.game.events, [("左键", (1280, 884)), ("左键", V.END_YES)])

    def test_other_dialog(self):
        self.game.data[V.END_QUESTION] = "确定要重新开始吗？"
        with patch.object(self.loop, "result", return_value=False), self.assertRaises(StopLoop):
            self.loop.finish()
        self.assertNotIn(("左键", V.END_YES), self.game.events)

    def test_loss(self):
        self.game.data[V.RESULT_OUTCOME] = "失败"
        with patch.object(self.loop, "result", return_value=True), self.assertRaises(StopLoop):
            self.loop.finish()
        self.assertEqual(self.game.events, [])

    def test_focus_result(self):
        # 游戏在后台结算，恢复时不再按 Esc，也不重复驻扎。
        with patch.object(self.loop, "opening") as opening, patch.object(
                self.loop, "result", side_effect=[FocusLost(), True, True, True]):
            self.game.wait_foreground = lambda: self.game.sleep(900)
            self.loop.run(1)
        opening.assert_called_once()
        self.assertEqual(self.game.events, [])
        self.assertGreater(self.game.time, 900)

    def test_focus_replay(self):
        # 再玩一次已生效，切回时不向读条界面重复点击。
        self.game.wait_foreground = lambda: None
        def replay(pos):
            self.game.events.append(pos)
            raise FocusLost
        self.game.click = replay
        with patch.object(self.loop, "play") as play, patch.object(self.loop, "result", return_value=False):
            self.loop.run(2)
        self.assertEqual(play.call_count, 2)
        self.assertEqual(self.game.events, [(323, 1312)])

    def test_settlement_resume(self):
        self.loop.result_since = 0
        self.game.time = 8
        with patch.object(self.loop, "result", return_value=True):
            self.loop.settlement()
        self.assertEqual(self.game.time, 9)

    def test_return_to_custom_lobby(self):
        self.game.data[V.START_AREAS[0]] = "自定义 开始游戏"
        self.game.wait_foreground = lambda: None
        with patch.object(self.loop, "opening", side_effect=[None, StopLoop("新开局")]) as opening, \
                patch.object(self.loop, "result", side_effect=[True, True, FocusLost(), False]), \
                patch.object(V, "start_button", return_value=(2266, 1156)), \
                self.assertRaisesRegex(StopLoop, "新开局"):
            self.loop.run(0)
        self.assertEqual(opening.call_count, 2)
        self.assertEqual(self.game.events, [])

    def test_resident_keys(self):
        keys = Hotkeys()
        keys.wake(10)
        self.assertEqual(keys.take(), 10)
        keys.wake(10)
        self.assertFalse(keys.start.is_set())
        keys.down = False
        keys.cancel()
        self.assertTrue(keys.stop.is_set())
        self.assertFalse(keys.quit.is_set())
        keys.wake(12)
        self.assertEqual(keys.take(), 12)
        self.assertFalse(keys.stop.is_set())
        keys.cancel(True)
        self.assertTrue(keys.quit.is_set())
        self.assertIsNone(keys.take())

    def test_wake_result(self):
        from types import SimpleNamespace
        with patch.object(self.loop, "result", side_effect=[True, True, True, False]), patch.object(self.loop, "run") as run:
            wake_loop(self.loop, SimpleNamespace(rounds=0, resume=False))
        self.assertEqual(self.game.events, [("左键", (323, 1312))])
        run.assert_called_once_with(0)

    def test_wake_ingame(self):
        from types import SimpleNamespace
        self.game.data[V.BRONZE_TASKS] = "青铜 I：2400"
        with patch.object(self.loop, "result", return_value=False), patch.object(V, "start_button", return_value=None), \
                patch.object(V, "card_count", return_value=0), patch.object(self.loop, "run") as run:
            wake_loop(self.loop, SimpleNamespace(rounds=0, resume=False))
        run.assert_called_once_with(0, True)

    def test_sleep_gap(self):
        from unittest.mock import Mock
        g = self.game
        g.stop = Mock()
        g.stop.is_set.return_value = False
        g.last_check = 1
        with patch("talent_loop.time.monotonic", return_value=601), self.assertRaises(FocusLost):
            GameControls.check(g)

    def test_cursor_shift(self):
        from unittest.mock import Mock, PropertyMock
        g = self.game
        g.src = Mock(mon={"left": 0, "top": 0}, sx=1, sy=1)
        g.win = Mock()
        g.win.WindowFromPoint.return_value = g.hwnd = 1
        g.mouse = Mock()
        type(g.mouse).position = PropertyMock(return_value=(10, 20))
        with self.assertRaises(FocusLost):
            GameControls.move(g, (323, 1312))
        g.mouse.press.assert_not_called()

    def test_focus_stop(self):
        import threading
        self.game.stop = threading.Event()
        self.game.stop.set()
        with self.assertRaisesRegex(StopLoop, "F10"):
            GameControls.wait_foreground(self.game)

    def test_focus_return(self):
        from unittest.mock import Mock
        import ctypes
        self.game.mouse = Mock(position=(100, 200))
        self.game.hwnd, self.game.pid = 2, 3
        self.game.win = win = Mock()
        self.game.stop = Mock()
        self.game.stop.wait.return_value = False
        win.GetForegroundWindow.side_effect = [1, 2, 1] + [2] * 6
        win.IsIconic.return_value = False
        def process(hwnd, pid):
            ctypes.cast(pid, ctypes.POINTER(ctypes.wintypes.DWORD))[0] = 3
        win.GetWindowThreadProcessId.side_effect = process
        GameControls.wait_foreground(self.game)
        self.assertEqual(self.game.stop.wait.call_count, 9)

    def test_release_on_focus_loss(self):
        events = []
        self.game.press, self.game.release = events.append, events.append
        with self.assertRaises(FocusLost), GameControls.held(self.game, self.game, "鼠标左键"):
            raise FocusLost
        self.assertEqual(events, ["鼠标左键", "鼠标左键"])

    def test_release_on_stop(self):
        events = []
        self.game.press, self.game.release = events.append, events.append
        with self.assertRaises(StopLoop), GameControls.held(self.game, self.game, "鼠标左键"):
            raise StopLoop("切出")
        self.assertEqual(events, ["鼠标左键", "鼠标左键"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

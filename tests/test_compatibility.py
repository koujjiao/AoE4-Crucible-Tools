"""联用测试。只使用临时互斥量、内存数据库和脱敏后的测试区域。"""
import sys
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
TRACK = ROOT / "CrucibleTracker"
LOOP = ROOT / "CrucibleTalentLoop"
sys.path[:0] = [str(TRACK), str(TRACK / "tests")]
import popup
import test_flow
import tracker
from store import Store

# 实际使用时两个程序有独立的 Python 进程，测试里也隔离同名的 vision。
with patch.dict(sys.modules), patch.object(sys, "path", [str(LOOP), *sys.path]):
    del sys.modules["vision"]
    import talent_loop as loop


class Compatibility(unittest.TestCase):
    def test_interfaces(self):
        self.assertIsNot(tracker.V, loop.V)
        self.assertEqual(popup.TALENT_MUTEX, loop.TALENT_MUTEX)
        self.assertEqual((TRACK / "requirements.txt").read_text(), (LOOP / "requirements.txt").read_text())
        for key in ("BASE_W", "BASE_H", "TITLE_SEARCH", "TIMER", "RESULT_BTN_SEARCH", "CARD_BODY"):
            self.assertEqual(getattr(tracker.V, key), getattr(loop.V, key))
        self.assertEqual((TRACK / "templates/masks.npz").read_bytes(), (LOOP / "templates/masks.npz").read_bytes())
        for bat in [*TRACK.glob("*.bat"), *LOOP.glob("*.bat")]:
            self.assertTrue(bat.read_bytes().isascii(), bat.name)

    @unittest.skipUnless(sys.platform == "win32", "命名互斥量需要 Windows")
    def test_record_and_suppress_only_while_active(self):
        mutex = "Local\\TestCrucible" + uuid.uuid4().hex
        clock = test_flow.Clock()
        src = tracker.ImageSource()
        store = Store(":memory:")
        ocr = test_flow.ocr()
        with patch.object(loop, "TALENT_MUTEX", mutex), patch.object(popup, "TALENT_MUTEX", mutex), \
                patch.object(popup, "show") as show:
            tr = tracker.Tracker(src, store, ocr, clock=clock, notify=show, read_ini=lambda: (None, None))

            def play(name, duration, click=False):
                src.set(test_flow.load_frame(name))
                start = clock.t
                while clock.t < start + duration:
                    if click and clock.t >= start + 0.8:
                        tr.on_click(1280, 825)
                        click = False
                    clock.t += tr.step()

            self.assertFalse(popup.talent_loop_active())
            with loop.active_session():
                self.assertTrue(popup.talent_loop_active())
                with self.assertRaises(loop.StopLoop), loop.active_session():
                    self.fail("重复启动没有被拦截")
                play("single", 1.2, click=True)
                play("ingame", 1.2)
                tr.timer_max = 267
                play("custom_result", 10)
                show.assert_not_called()
                data = store.export()
                self.assertEqual(len(data["runs"]), 1)
                self.assertEqual(data["runs"][0]["duration_s"], 267)
                self.assertEqual(data["offers"], [])
                play("start", 2)
                play("restart_open", 1.3, click=True)
                play("ingame", 1.2)
                tr.timer_max = 269
                play("custom_result", 10)
                show.assert_not_called()
                data = store.export()
                self.assertEqual([r["duration_s"] for r in data["runs"]], [267, 269])
                self.assertEqual([(o["chosen_slot"], o["status"]) for o in data["offers"]], [(1, "chosen")])
            self.assertFalse(popup.talent_loop_active())
            play("start", 2)
            play("ingame", 6)
            play("result", 4)
            show.assert_called_once()
            self.assertEqual(len(store.export()["runs"]), 3)
            tr.shutdown()
            store.db.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)

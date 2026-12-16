"""单人自定义炼狱天赋点循环。沿用已选的游戏设定，只操作前台游戏。"""
import argparse
import ctypes
from ctypes import wintypes
import logging
import os
import threading
import time
from contextlib import contextmanager

from screen import ScreenSource
import vision as V

log = logging.getLogger("talent")
TALENT_MUTEX = "Local\\CrucibleTalentLoop"


class StopLoop(Exception):
    """无法确认下一步时停止，不靠延时盲点。"""


class LobbyReturned(Exception):
    """上一局结算已离开，不能将其计为胜利。"""


class FocusLost(Exception):
    """中断当前动作，先释放按键，恢复后重新识别。"""


def is_game(pid):
    kernel = ctypes.windll.kernel32
    kernel.OpenProcess.restype = wintypes.HANDLE
    process = kernel.OpenProcess(0x1000, False, pid)
    if not process:
        return False
    try:
        path = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(path))
        return bool(kernel.QueryFullProcessImageNameW(wintypes.HANDLE(process), 0, path, ctypes.byref(size))
                    and os.path.basename(path.value).lower() == "reliccardinal.exe")
    finally:
        kernel.CloseHandle(wintypes.HANDLE(process))


class TalentLoop:
    def __init__(self, src, ocr, controls, clock=time.monotonic, samples=False):
        self.src, self.ocr, self.controls, self.clock = src, ocr, controls, clock
        self.samples = samples
        self.extra = 0
        self.result_since = None
        self.continuous = False
        self.stage = "开局"

    def sample(self, name):
        if self.samples:
            import cv2
            from pathlib import Path
            self.controls.check()
            img = self.src.full()
            self.controls.check()
            folder = Path(__file__).parent / "samples"
            folder.mkdir(exist_ok=True)
            cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 95])[1].tofile(str(folder / f"{name}.jpg"))

    def read(self, area):
        return V.clean_name(self.ocr.text(self.src.grab(area)))

    def wait(self, label, timeout, detect, interval=0.4):
        log.info("等待%s", label)
        deadline = self.clock() + timeout
        while self.clock() < deadline:
            self.controls.check()
            found = detect()
            self.controls.check()
            if found:
                return found
            self.controls.sleep(interval)
        self.controls.check()
        self.sample("timeout")
        raise StopLoop(f"等待{label}超时，请检查当前画面和游戏设定")

    def result(self):
        return V.result_score(self.src.grab(V.RESULT_BTN_SEARCH)) > 0.6

    def opening(self, recovering=False):
        # “再玩一次”后可能回大厅，也可能直接读条。每种开始按钮每局只点一次。
        clicked = set()

        def ready():
            if recovering and self.result():
                return "结算"
            count = V.card_count(self.src, self.ocr)
            if count:
                return count
            if recovering and self.stage == "选卡":
                if self.extra or V.title_score(self.src.grab(V.TITLE_SEARCH)) > 0.3:
                    return None
                seconds = V.parse_timer(self.read(V.TIMER))
                if seconds is not None:
                    return "驻扎" if seconds <= 45 else "对局"
            pos = V.start_button(self.src, self.ocr)
            if pos:
                side = "大厅" if pos[0] > V.BASE_W // 2 else "读条"
                if side not in clicked:
                    log.info("%s界面，点击开始游戏", side)
                    self.sample("lobby" if side == "大厅" else "loaded")
                    self.controls.click(pos)
                    clicked.add(side)
                    self.controls.sleep(0.7)
            return None

        count = self.wait("开始游戏、载入和开局增益", 180, ready)

        if count in ("结算", "对局"):
            return
        if count != "驻扎":
            self.choose_cards(count)
        log.info("框选村民和侦察兵，右键驻扎到城镇中心")
        self.controls.drag(*V.UNIT_BOX)
        self.controls.click(V.TOWN_CENTER, right=True)
        self.stage = "对局"
        self.controls.sleep(6)
        self.sample("garrison")
        log.info("城镇中心驻扎人数 %s", self.read(V.GARRISON) or "未识别，继续等青铜")

    def choose_cards(self, count):
        """每次只点击已确认的面板，追加选择之间可能短暂露出计时器。"""
        def next_panel():
            if V.title_score(self.src.grab(V.TITLE_SEARCH)) > 0.3:
                return V.card_count(self.src, self.ocr)
            if self.extra and self.clock() - clicked_at < 7:
                return None
            seconds = V.parse_timer(self.read(V.TIMER))
            if seconds is not None and seconds <= 45:
                self.controls.sleep(0.55)
                if V.title_score(self.src.grab(V.TITLE_SEARCH)) <= 0.3:
                    return "局内"

        self.stage = "选卡"
        for _ in range(16):
            self.sample("single" if count == 1 else "triple")
            if count == 3:
                self.controls.sleep(0.75)
            x = V.pick_x(self.src, count)
            bonus = V.grants_choices(self.read((x-160, 690, x+160, 780)))
            if V.card_count(self.src, self.ocr) != count or V.pick_x(self.src, count) != x:
                count = self.wait("增益面板稳定", 10, lambda: V.card_count(self.src, self.ocr))
                continue
            log.info("选择%s，%s", "单张增益" if count == 1 else "三选一", {820:"左",1280:"中",1740:"右"}[x])
            self.controls.click((x, 825))
            self.extra = max(0, self.extra - 1) + (2 if bonus else 0)
            if self.extra:
                log.info("等待追加选择，预计剩余 %d 次", self.extra)
            clicked_at = self.clock()
            self.controls.sleep(0.9)
            count = self.wait("下一组增益或开局计时器", 15, next_panel)
            if count == "局内":
                self.extra = 0
                return
        raise StopLoop("开局增益面板持续未关闭")

    def finish(self, paused=False):
        # 时钟只用来减少 OCR 频率。到点仍须看到青铜提示或下一档目标。
        def target():
            if self.result():
                return "结算"
            seconds = V.parse_timer(self.read(V.TIMER))
            if seconds is not None and seconds <= 45 and V.title_score(self.src.grab(V.TITLE_SEARCH)) > 0.6:
                count = V.card_count(self.src, self.ocr)
                if count:
                    self.choose_cards(count)
                    self.stage = "对局"
                return None
            if seconds is None or seconds < 220:
                self.controls.sleep(2)
                return None
            notice = self.read(V.BRONZE_NOTICE)
            if V.bronze_reached(notice, "") or V.bronze_reached("", self.read(V.BRONZE_TASKS)):
                self.sample("bronze")
                return "青铜"

        if paused or self.wait("青铜 I（2400 分）", 480, target) == "青铜":
            self.stage = "菜单"
            log.info("已识别青铜目标，核对暂停菜单")
            def end_visible():
                return "结束游戏" in self.read(V.END_BUTTON)

            if not paused:
                self.controls.escape()
                self.controls.sleep(0.5)
                # 选中建筑或单位时第一次 Esc 只会取消选中。确认仍在局内才再按一次。
                if not end_visible() and V.parse_timer(self.read(V.TIMER)) is not None and not end_visible():
                    self.controls.escape()
            self.wait("结束游戏按钮", 10, end_visible)
            self.sample("menu")
            self.stage = "确认"
            self.controls.click((1280, 884))
            self.wait("结束游戏确认框", 10, lambda: "结束游戏" in self.read(V.END_QUESTION))
            self.sample("confirm")
            self.controls.click(V.END_YES)
        self.settlement()

    def settlement(self):
        self.stage = "结算"
        def check_page():
            if self.result():
                return "结算"
            if self.continuous and self.custom_lobby():
                return "大厅"
        if self.wait("结算画面", 90, check_page) == "大厅":
            raise LobbyReturned
        # 按钮先于结算明细出现，给奖励动画和后台统计留足时间。
        if self.result_since is None:
            self.result_since = self.clock()
        self.controls.sleep(max(0, 9 - (self.clock() - self.result_since)))
        self.sample("result")
        if not self.result() or "胜利" not in self.read(V.RESULT_OUTCOME):
            raise StopLoop("结算未能确认胜利，已停止连开")

    def custom_lobby(self):
        pos = V.start_button(self.src, self.ocr)
        return bool(pos and pos[0] > V.BASE_W // 2 and "自定义" in self.read(V.START_AREAS[0]))

    def play(self, resume, recovering):
        self.controls.check()
        if self.stage == "结算" or (recovering and self.result()):
            return self.settlement()
        if recovering and self.continuous and self.stage != "开局" and self.custom_lobby():
            raise LobbyReturned
        if self.stage in ("菜单", "确认"):
            # 仅在本局已确认青铜且点击过结束按钮后，才允许接手确认框。
            if self.stage == "确认" and "结束游戏" in self.read(V.END_QUESTION):
                self.controls.click(V.END_YES)
                return self.settlement()
            return self.finish("结束游戏" in self.read(V.END_BUTTON))
        if self.stage == "对局":
            return self.finish()
        paused = False
        if resume:
            tasks = self.read(V.BRONZE_TASKS).replace(",", "")
            if "青铜" not in tasks or ("2400" not in tasks and not V.bronze_reached("", tasks)):
                raise StopLoop("当前没有识别到自定义青铜任务，不能中途接手")
            paused = "结束游戏" in self.read(V.END_BUTTON)
            if paused and not V.bronze_reached("", tasks):
                raise StopLoop("请先继续游戏，再接手尚未达到青铜的对局")
            log.info("从已驻扎的当前对局继续")
        else:
            self.opening(recovering)
        self.stage = "对局"
        self.finish(paused)

    def run(self, rounds, resume=False):
        self.continuous = rounds == 0
        done = 0
        while not rounds or done < rounds:
            self.extra = 0
            self.result_since = None
            log.info("第 %d 局", done + 1)
            self.stage = "开局"
            recovering = False
            while True:
                try:
                    if self.stage != "再玩一次":
                        self.play(resume and done == 0, recovering)
                        if done + 1 == rounds:
                            break
                        self.stage = "再玩一次"
                        recovering = False
                    if not recovering or self.result():
                        if recovering and "胜利" not in self.read(V.RESULT_OUTCOME):
                            raise StopLoop("恢复后未确认胜利")
                        self.controls.click((323, 1312))
                        self.controls.sleep(1)
                        self.wait("离开上一局结算页", 30, lambda: not self.result())
                    break
                except LobbyReturned:
                    log.info("已回自定义大厅，上一局胜负未核实，重新识别开局")
                    self.stage = "开局"
                    self.result_since = None
                    resume = recovering = False
                except FocusLost:
                    self.controls.wait_foreground()
                    recovering = True
            done += 1
            log.info("已完成 %d 局", done)


@contextmanager
def active_session(resident=False):
    """防止两个脚本同时操作。"""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    name = TALENT_MUTEX + "Resident" if resident else TALENT_MUTEX
    handle = kernel.CreateMutexW(None, False, name)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if ctypes.get_last_error() == 183:
            raise StopLoop("速刷已常驻，请回游戏按 F8。要换模式请先按 Ctrl+F10 退出" if resident else "已有速刷脚本运行中")
        yield
    finally:
        kernel.CloseHandle(wintypes.HANDLE(handle))


class GameControls:
    """仅在启动时绑定的游戏窗口中发送输入。切走暂停，F10 停止。"""
    def __init__(self, src, stop):
        from pynput import keyboard, mouse
        self.src, self.stop = src, stop
        self.mouse, self.buttons = mouse.Controller(), mouse.Button
        self.keyboard, self.esc = keyboard.Controller(), keyboard.Key.esc
        self.win = ctypes.windll.user32
        self.win.GetForegroundWindow.restype = wintypes.HWND
        self.win.WindowFromPoint.restype = wintypes.HWND
        self.hwnd = self.win.GetForegroundWindow()
        pid = wintypes.DWORD()
        self.win.GetWindowThreadProcessId(self.hwnd, ctypes.byref(pid))
        if not self.hwnd or not is_game(pid.value):
            raise StopLoop("请切到帝国时代4再按 F8")
        self.pid = pid.value
        self.last_check = time.monotonic()

    def wait_foreground(self):
        log.info("暂停操作，等待游戏回到前台且鼠标静止，F10 停止")
        last = None
        stable = 0
        while not self.stop.wait(0.1):
            pid = wintypes.DWORD()
            self.win.GetWindowThreadProcessId(self.hwnd, ctypes.byref(pid))
            if pid.value != self.pid:
                raise StopLoop("原游戏窗口已关闭或更换")
            if self.win.GetForegroundWindow() != self.hwnd or self.win.IsIconic(self.hwnd):
                stable = 0
                continue
            pos = self.mouse.position
            if pos != last:
                stable = 0
                last = pos
            stable += 1
            if stable >= 6:
                self.last_check = time.monotonic()
                log.info("游戏恢复前台，重新识别当前画面")
                return
        raise StopLoop("已按 F10 停止")

    def check(self):
        if self.stop.is_set():
            raise StopLoop("已按 F10 停止")
        now = time.monotonic()
        if now - self.last_check > 10:
            log.info("检测到长时间中断，重新核对游戏画面")
            raise FocusLost
        self.last_check = now
        if self.hwnd != self.win.GetForegroundWindow() or self.win.IsIconic(self.hwnd):
            raise FocusLost
        origin, rect = wintypes.POINT(), wintypes.RECT()
        m = self.src.mon
        if (not self.win.ClientToScreen(self.hwnd, ctypes.byref(origin))
                or not self.win.GetClientRect(self.hwnd, ctypes.byref(rect))
                or (origin.x, origin.y, rect.right, rect.bottom)
                != (m["left"], m["top"], m["width"], m["height"])
                or abs(m["width"] / m["height"] - 16/9) > 0.02):
            raise StopLoop("游戏需铺满选定的 16:9 屏幕，请检查无边框模式或 --monitor 参数")

    def sleep(self, seconds):
        end = time.monotonic() + seconds
        self.check()
        while (remaining := end - time.monotonic()) > 0:
            self.stop.wait(min(0.1, remaining))
            self.check()

    def move(self, pos):
        self.check()
        x = self.src.mon["left"] + round(pos[0] * self.src.sx)
        y = self.src.mon["top"] + round(pos[1] * self.src.sy)
        if self.win.WindowFromPoint(wintypes.POINT(x, y)) != self.hwnd:
            raise StopLoop("操作位置被其他窗口遮挡")
        self.mouse.position = (x, y)
        self.sleep(0.04)
        if self.mouse.position != (x, y):
            log.info("鼠标位置发生变化，取消本次操作")
            raise FocusLost

    @contextmanager
    def held(self, device, key):
        self.check()
        device.press(key)
        try:
            yield
        finally:
            device.release(key)

    def click(self, pos, right=False):
        self.move(pos)
        with self.held(self.mouse, self.buttons.right if right else self.buttons.left):
            self.sleep(0.08)
        self.sleep(0.15)

    def drag(self, start, end):
        self.move(start)
        with self.held(self.mouse, self.buttons.left):
            for i in range(1, 9):
                self.move(tuple(a + (b-a)*i/8 for a, b in zip(start, end)))
        self.sleep(0.15)

    def escape(self):
        with self.held(self.keyboard, self.esc):
            self.sleep(0.08)
        self.sleep(0.4)


class Hotkeys:
    """按键线程只发送信号，主线程串行执行每一轮。"""
    def __init__(self):
        self.start = threading.Event()
        self.stop = threading.Event()
        self.quit = threading.Event()
        self.lock = threading.Lock()
        self.down = False
        self.pending = None

    def wake(self, hwnd):
        with self.lock:
            if self.down or self.quit.is_set():
                return
            self.down = True
            self.pending = hwnd
            self.stop.set()
            self.start.set()

    def cancel(self, exit_all=False):
        with self.lock:
            self.stop.set()
            self.pending = None
            self.start.clear()
            if exit_all:
                self.quit.set()
                self.start.set()

    def take(self):
        with self.lock:
            hwnd = self.pending
            self.pending = None
            self.start.clear()
            if hwnd:
                self.stop.clear()
            return hwnd


def wake_loop(loop, args):
    loop.controls.check()
    if args.rounds or args.resume:
        return loop.run(args.rounds, args.resume)
    if loop.result():
        loop.settlement()
        loop.controls.click((323, 1312))
        loop.controls.sleep(1)
        loop.wait("离开上一局结算页", 30, lambda: not loop.result())
    elif not V.start_button(loop.src, loop.ocr) and not V.card_count(loop.src, loop.ocr):
        tasks = loop.read(V.BRONZE_TASKS).replace(",", "")
        if "青铜" in tasks and ("2400" in tasks or V.bronze_reached("", tasks)):
            return loop.run(0, True)
    loop.run(0)


def serve(args, keyboard):
    keys = Hotkeys()
    win = ctypes.windll.user32
    win.GetForegroundWindow.restype = wintypes.HWND

    def press(key):
        if key == keyboard.Key.f10:
            keys.cancel(bool(win.GetAsyncKeyState(0x11) & 0x8000) or bool(args.rounds or args.resume))
        elif key == keyboard.Key.f8 and not keys.down:
            hwnd = win.GetForegroundWindow()
            pid = wintypes.DWORD()
            win.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if hwnd and is_game(pid.value):
                keys.wake(hwnd)

    def release(key):
        if key == keyboard.Key.f8:
            keys.down = False

    ocr = None
    with keyboard.Listener(on_press=press, on_release=release):
        while not keys.quit.is_set():
            log.info("待命。游戏前台 F8 唤醒，F10 停止本轮，Ctrl+F10 退出程序。")
            while not keys.start.wait(0.2):
                pass
            hwnd = keys.take()
            if not hwnd:
                continue
            try:
                with active_session():
                    src = ScreenSource(args.monitor)
                    try:
                        if ocr is None:
                            ocr = V.OCR()
                        controls = GameControls(src, keys.stop)
                        if controls.hwnd != hwnd:
                            raise StopLoop("游戏窗口已更换，请重新按 F8")
                        wake_loop(TalentLoop(src, ocr, controls, samples=args.samples), args)
                    finally:
                        src.sct.close()
            except (StopLoop, FocusLost) as exc:
                log.info("本轮停止。%s", exc or "唤醒时前台已变化")
            except Exception:
                log.exception("本轮异常，已停止操作")
            if args.rounds or args.resume:
                break


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=0, help="胜利局数，0 为持续循环")
    parser.add_argument("--monitor", type=int, help="游戏显示器编号，从 1 开始")
    parser.add_argument("--samples", action="store_true", help="保存关键游戏画面以便校准")
    parser.add_argument("--resume", action="store_true", help="接手已经驻扎、可见青铜任务的本局")
    args = parser.parse_args()
    if args.rounds < 0 or (args.monitor is not None and args.monitor < 1):
        parser.error("局数不能小于 0，显示器编号从 1 开始")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
    from pynput import keyboard
    with active_session(resident=True):
        serve(args, keyboard)


if __name__ == "__main__":
    try:
        main()
    except (StopLoop, KeyboardInterrupt) as exc:
        log.info("已停止。%s", exc)

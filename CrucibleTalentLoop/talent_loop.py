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
            if found:
                return found
            self.controls.sleep(interval)
        self.sample("timeout")
        raise StopLoop(f"等待{label}超时，请检查当前画面和游戏设定")

    def result(self):
        return V.result_score(self.src.grab(V.RESULT_BTN_SEARCH)) > 0.6

    def opening(self):
        # “再玩一次”后可能回大厅，也可能直接读条。每种开始按钮每局只点一次。
        clicked = set()

        def ready():
            count = V.card_count(self.src, self.ocr)
            if count:
                return count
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

        def next_panel():
            if V.title_score(self.src.grab(V.TITLE_SEARCH)) > 0.3:
                return V.card_count(self.src, self.ocr)
            seconds = V.parse_timer(self.read(V.TIMER))
            if seconds is not None and seconds <= 45:
                return "局内"

        for _ in range(8):
            log.info("选择开局单张增益" if count == 1 else "三选一，选中间的增益")
            self.sample("single" if count == 1 else "triple")
            if count == 3:
                # 让同时运行的统计程序有机会抓到稳定的三张卡，复核后再点。
                self.controls.sleep(0.75)
                if V.card_count(self.src, self.ocr) != 3:
                    raise StopLoop("三选一面板已变化")
            self.controls.click((1280, 825))
            self.controls.sleep(0.9)
            count = self.wait("下一组增益或开局计时器", 15, next_panel)
            if count == "局内":
                break
        else:
            raise StopLoop("开局增益面板持续未关闭")
        log.info("框选村民和侦察兵，右键驻扎到城镇中心")
        self.controls.drag(*V.UNIT_BOX)
        self.controls.click(V.TOWN_CENTER, right=True)
        self.controls.sleep(6)
        self.sample("garrison")
        log.info("城镇中心驻扎人数 %s", self.read(V.GARRISON) or "未识别，继续等青铜")

    def finish(self, paused=False):
        # 时钟只用来减少 OCR 频率。到点仍须看到青铜提示或下一档目标。
        def target():
            if self.result():
                return "结算"
            seconds = V.parse_timer(self.read(V.TIMER))
            if seconds is None or seconds < 220:
                self.controls.sleep(2)
                return None
            notice = self.read(V.BRONZE_NOTICE)
            if V.bronze_reached(notice, "") or V.bronze_reached("", self.read(V.BRONZE_TASKS)):
                self.sample("bronze")
                return "青铜"

        if paused or self.wait("青铜 I（2400 分）", 480, target) == "青铜":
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
            self.controls.click((1280, 884))
            self.wait("结束游戏确认框", 10, lambda: "结束游戏" in self.read(V.END_QUESTION))
            self.sample("confirm")
            self.controls.click(V.END_YES)
        self.wait("结算画面", 90, self.result)
        # 按钮先于结算明细出现，给奖励动画和后台统计留足时间。
        self.controls.sleep(9)
        self.sample("result")
        if not self.result() or "胜利" not in self.read(V.RESULT_OUTCOME):
            raise StopLoop("结算未能确认胜利，已停止连开")

    def run(self, rounds, resume=False):
        done = 0
        while not rounds or done < rounds:
            log.info("第 %d 局", done + 1)
            paused = False
            if resume and done == 0:
                tasks = self.read(V.BRONZE_TASKS).replace(",", "")
                if "青铜" not in tasks or ("2400" not in tasks and not V.bronze_reached("", tasks)):
                    raise StopLoop("当前没有识别到自定义青铜任务，不能中途接手")
                paused = "结束游戏" in self.read(V.END_BUTTON)
                if paused and not V.bronze_reached("", tasks):
                    raise StopLoop("请先继续游戏，再接手尚未达到青铜的对局")
                log.info("从已驻扎的当前对局继续")
            else:
                self.opening()
            self.finish(paused)
            done += 1
            log.info("已完成 %d 局", done)
            if done != rounds:
                self.controls.click((323, 1312))
                self.controls.sleep(1)
                self.wait("离开上一局结算页", 30, lambda: not self.result())


@contextmanager
def active_session():
    """防止两个脚本同时操作。"""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    handle = kernel.CreateMutexW(None, False, TALENT_MUTEX)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if ctypes.get_last_error() == 183:
            raise StopLoop("已有速刷脚本运行中")
        yield
    finally:
        kernel.CloseHandle(wintypes.HANDLE(handle))


class GameControls:
    """仅在启动时绑定的游戏窗口中发送输入。切走或按 F10 立即停止。"""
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
        self.check()

    def check(self):
        if self.stop.is_set():
            raise StopLoop("已按 F10 停止")
        if self.hwnd != self.win.GetForegroundWindow():
            raise StopLoop("游戏已离开前台")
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
            raise StopLoop("鼠标位置发生变化")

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
    src = ScreenSource(args.monitor)
    ocr = V.OCR()
    start, stop = threading.Event(), threading.Event()

    def on_press(key):
        if key == keyboard.Key.f10:
            stop.set()
            start.set()
        elif key == keyboard.Key.f8:
            start.set()

    with keyboard.Listener(on_press=on_press):
        page = "已驻扎的自定义炼狱局内" if args.resume else "已设好的单人自定义炼狱「开始游戏」页面"
        log.info("请停在%s，按 F8 启动。F10 停止，切出游戏也会停止。", page)
        while not start.wait(0.2):
            pass
        if stop.is_set():
            return
        with active_session():
            controls = GameControls(src, stop)
            TalentLoop(src, ocr, controls, samples=args.samples).run(args.rounds, args.resume)


if __name__ == "__main__":
    try:
        main()
    except (StopLoop, KeyboardInterrupt) as exc:
        log.info("已停止。%s", exc)

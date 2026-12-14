"""本局增益统计弹窗。

tracker 在对局到 44 分钟或出现结算画面时调用 show()。弹窗在独立进程里用 tkinter 显示，
不会卡住截屏识别；窗口置顶，游戏需要是无边框窗口才能盖在上面。
"""
import json
import subprocess
import sys

# 游戏里只有点按钮才会整组换卡：rerolled（抓到点击）和 reset（没抓到点击）都是“重置”
STATUS_LABEL = {"chosen": "选了", "rerolled": "重置", "reset": "重置", "deferred": "稍后/关闭", "unknown": "未决定"}


TALENT_MUTEX = "Local\\CrucibleTalentLoop"


def talent_loop_active():
    """在弹窗子进程中检测，避免置顶窗口挡住速刷。无需改变自启命令。"""
    if sys.platform != "win32":
        return False
    import ctypes
    kernel = ctypes.windll.kernel32
    kernel.OpenMutexW.restype = ctypes.c_void_p
    handle = kernel.OpenMutexW(0x100000, False, TALENT_MUTEX)
    if not handle:
        return False
    kernel.CloseHandle(ctypes.c_void_p(handle))
    return True


def mmss(s):
    if s is None:
        return "--:--"
    return f"{int(s) // 60:02d}:{int(s) % 60:02d}"


def format_summary(summary, reason=""):
    c = summary["counts"]
    lines = [f"本局增益统计（#{summary['run_id']}）{reason}", ""]
    lines.append(f"共 {len(summary['offers'])} 组三选一：选了 {c['chosen']}，重置 {c['rerolled'] + c['reset']}，"
                 f"稍后/关闭 {c['deferred']}，未决定 {c['unknown']}")
    lines.append("")
    lines.append("【选了】" + ("、".join(summary["chosen"]) if summary["chosen"] else "（无）"))
    lines.append("")
    lines.append(f"【出现过的增益】{len(summary['appeared'])} 种")
    lines.append("、".join(f"{n}×{k}" if k > 1 else n for n, k in summary["appeared"].items()) or "（无）")
    lines.append("")
    lines.append("【每组明细】（可对照游戏里的已选增益核对）")
    for o in summary["offers"]:
        res = STATUS_LABEL.get(o["status"], o["status"])
        if o["status"] == "chosen":
            res += f"【{o['chosen_name'] or '?'}】"
        lines.append(f"第{o['seq']}组 {mmss(o['game_time_s'])}  {' / '.join(n or '?' for n in o['names'])}  → {res}")
    return "\n".join(lines)


def show(text, title="炼狱增益统计"):
    """开一个独立进程显示弹窗，立即返回。"""
    try:
        p = subprocess.Popen([sys.executable, __file__], stdin=subprocess.PIPE)
        p.stdin.write(json.dumps({"title": title, "text": text}, ensure_ascii=False).encode("utf-8"))
        p.stdin.close()
    except Exception:
        import logging
        logging.getLogger("tracker").exception("弹窗失败")


def _window(title, text):
    import tkinter as tk
    root = tk.Tk()
    root.title(title)
    root.attributes("-topmost", True)
    frm = tk.Frame(root)
    frm.pack(fill="both", expand=True, padx=8, pady=8)
    sb = tk.Scrollbar(frm)
    sb.pack(side="right", fill="y")
    t = tk.Text(frm, wrap="word", width=70, height=min(32, text.count("\n") + 3),
                font=("Microsoft YaHei", 11), yscrollcommand=sb.set)
    t.insert("1.0", text)
    t.configure(state="disabled")
    t.pack(side="left", fill="both", expand=True)
    sb.config(command=t.yview)
    tk.Button(root, text="关闭", width=10, command=root.destroy).pack(pady=(0, 8))
    _no_activate(root)
    root.mainloop()


def _no_activate(root):
    """弹出时不抢焦点：44 分钟时还在打，焦点被抢走游戏就收不到键鼠了。点它的时候照样能用。"""
    if sys.platform != "win32":
        return
    import ctypes
    u32 = ctypes.windll.user32
    prev = u32.GetForegroundWindow()   # 弹窗之前的前台窗口（一般是游戏）
    # Tk 显示窗口时还是会抢焦点，所以显示后再把焦点还回去
    for ms in (100, 400):
        root.after(ms, lambda: prev and u32.GetForegroundWindow() != prev and u32.SetForegroundWindow(prev))
    root.withdraw()
    root.update_idletasks()
    hwnd = u32.GetParent(root.winfo_id()) or root.winfo_id()
    GWL_EXSTYLE, WS_EX_NOACTIVATE, WS_EX_TOPMOST = -20, 0x08000000, 0x00000008
    u32.SetWindowLongW(hwnd, GWL_EXSTYLE, u32.GetWindowLongW(hwnd, GWL_EXSTYLE) | WS_EX_NOACTIVATE | WS_EX_TOPMOST)
    u32.ShowWindow(hwnd, 4)   # SW_SHOWNOACTIVATE
    u32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)   # HWND_TOPMOST，不移动不缩放不激活


if __name__ == "__main__":
    d = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    if not talent_loop_active():
        _window(d["title"], d["text"])

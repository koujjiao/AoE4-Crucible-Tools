"""开机自动记录的设置 / 取消（给 4_、5_ 两个 bat 调用；bat 里不放中文，cmd 解析 UTF-8 中文会错位）。

python autostart.py install     在“启动”文件夹放快捷方式，并马上在后台启动
python autostart.py uninstall   删掉快捷方式，停掉后台程序
python autostart.py status      看看有没有设置、后台在不在跑
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
LNK_NAME = "CrucibleTracker.lnk"
ARGS = ["tracker.py", "--wait-game", "--shots"]
NO_WINDOW = 0x08000000


def ps(cmd):
    return subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, text=True,
                          encoding="utf-8", errors="ignore", creationflags=NO_WINDOW)


def startup_dir():
    r = ps("[Console]::OutputEncoding=[Text.Encoding]::UTF8; [Environment]::GetFolderPath('Startup')")
    return r.stdout.strip()


def pythonw():
    p = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return p if os.path.exists(p) else sys.executable


def background_pids():
    r = ps("Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | "
           "Where-Object { $_.CommandLine -like '*tracker.py*--wait-game*' } | ForEach-Object { $_.ProcessId }")
    return [int(x) for x in r.stdout.split() if x.isdigit()]


def install():
    lnk = os.path.join(startup_dir(), LNK_NAME)
    q = lambda s: s.replace("'", "''")
    r = ps(f"$s=(New-Object -ComObject WScript.Shell).CreateShortcut('{q(lnk)}'); "
           f"$s.TargetPath='{q(pythonw())}'; $s.Arguments='{' '.join(ARGS)}'; "
           f"$s.WorkingDirectory='{q(HERE)}'; $s.Description='CrucibleTracker'; $s.Save()")
    if r.returncode != 0 or not os.path.exists(lnk):
        print("设置失败：", r.stderr.strip())
        return 1
    print("已设置开机自动记录：", lnk)
    if background_pids():
        print("后台已经在运行了。")
    else:
        subprocess.Popen([pythonw()] + ARGS, cwd=HERE, creationflags=0x00000008 | 0x00000200)  # 脱离这个窗口独立运行
        print("已经在后台启动（没有窗口）。如果 2_开始记录.bat 的窗口还开着，后台这个会自动让出，关掉那个窗口后下次开机生效。")
    print("以后直接打开帝国时代4玩就行，记录情况看 tracker.log。不想要了双击 5_取消开机自动记录.bat")
    return 0


def uninstall():
    lnk = os.path.join(startup_dir(), LNK_NAME)
    if os.path.exists(lnk):
        os.remove(lnk)
    pids = background_pids()
    for pid in pids:
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, creationflags=NO_WINDOW)
    print("已取消开机自动记录" + (f"，停掉了 {len(pids)} 个后台程序" if pids else "") + "。")
    print("想手动记录还是可以双击 2_开始记录.bat")
    return 0


def status():
    lnk = os.path.join(startup_dir(), LNK_NAME)
    print("开机自动记录：", "已设置" if os.path.exists(lnk) else "未设置", f"（{lnk}）")
    pids = background_pids()
    print("后台程序：", f"运行中（PID {', '.join(map(str, pids))}）" if pids else "没在运行")
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    sys.exit({"install": install, "uninstall": uninstall, "status": status}[cmd]())

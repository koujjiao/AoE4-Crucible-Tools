"""按项目隔离模块，依次执行离线测试。"""
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
TESTS = ("tools/build_masks.py",
         "CrucibleTracker/tests/test_flow.py",
         "CrucibleTalentLoop/tests/test_loop.py",
         "tests/test_compatibility.py")


def main():
    failed = []
    for test in TESTS:
        print(f"\n正在检查 {test}", flush=True)
        if subprocess.run([sys.executable, "-B", "-X", "utf8", test], cwd=ROOT).returncode:
            failed.append(test)
    if failed:
        print("以下测试未通过", *failed, sep="\n")
        return 1
    print("统计、速刷与联用检查均已通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""仅从已公开的测试区域重建二值匹配模板，默认只验证。"""
import argparse
from pathlib import Path
import numpy as np

ROOT = Path(__file__).resolve().parents[1]


def build(folder):
    source = folder / "tests" / "fixtures"
    with np.load(source / "restart_open.npz", allow_pickle=False) as cards:
        b, g, r = cards["p1135_370"][22:69, 27:263].astype(np.int16).transpose(2, 0, 1)
        title = (r > 150) & (g > 100) & (r - b > 60)
    with np.load(source / "result.npz", allow_pickle=False) as results:
        b, _, r = results["p140_1266"][21:73, 20:346].astype(np.int16).transpose(2, 0, 1)
        retry = (b > 90) & (b - r > 40)
    return {"title": title.astype(np.uint8) * 255, "retry": retry.astype(np.uint8) * 255}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="重建两个目录里的模板")
    args = parser.parse_args()
    for name in ("CrucibleTracker", "CrucibleTalentLoop"):
        folder = ROOT / name
        path = folder / "templates" / "masks.npz"
        expected = build(folder)
        if args.write:
            path.parent.mkdir(exist_ok=True)
            np.savez_compressed(path, **expected)
        with np.load(path, allow_pickle=False) as masks:
            for key, data in expected.items():
                np.testing.assert_array_equal(masks[key], data)
        print(name, "模板已核对")

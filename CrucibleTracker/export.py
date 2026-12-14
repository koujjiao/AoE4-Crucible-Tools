"""把数据库里的全部历史导出成两张表格（CSV，Excel 可直接打开）：

- 历史记录_对局.csv    每局一行：时间、游戏版本、文明、任务、难度、结果、奖牌、存活、选了哪些、出现过哪些、重置次数…
- 历史记录_三选一.csv  每组三选一一行：哪局、第几组、游戏时间、三个增益、结果

用法：python export.py [--db crucible.db] [--out 文件夹]
"""
import argparse
import csv
import datetime
import json
import os

from store import Store

HERE = os.path.dirname(os.path.abspath(__file__))
STATUS = {"chosen": "选了", "rerolled": "重置", "reset": "重置", "deferred": "稍后/关闭", "unknown": "未决定"}


def civ_names():
    from dashboard import CIV_NAMES
    civ = dict(CIV_NAMES)
    extra = os.path.join(HERE, "civ_names.json")
    if os.path.exists(extra):
        civ.update(json.load(open(extra, encoding="utf-8")))
    return civ


def fmt_dur(s):
    if s is None:
        return ""
    s = int(s)
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def fmt_time(ts):
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""


def export(db, out_dir):
    store = Store(db)
    d = store.export()
    civ = civ_names()
    runs = {r["id"]: r for r in d["runs"]}
    civ_of = lambda r: civ.get(r["civ_key"], f"文明 {r['civ_key']}") if r["civ_key"] else ""

    run_rows = []
    for r in d["runs"]:
        s = store.run_summary(r["id"])
        c = s["counts"]
        run_rows.append({
            "对局编号": r["id"],
            "开始时间": fmt_time(r["started_at"]),
            "游戏版本": r.get("game_version") or "",
            "文明": civ_of(r),
            "任务": r["mission"] or "",
            "难度": r["difficulty"] or "",
            "结果": r["outcome"] or ("（未结束）" if not r["ended_at"] else ""),
            "奖牌": r["medal"] or "",
            "存活": fmt_dur(r["duration_s"]),
            "存活秒数": r["duration_s"] if r["duration_s"] is not None else "",
            "时长来源": {"result": "结算画面", "timer": "计时器"}.get(r["duration_source"], r["duration_source"] or ""),
            "满25分钟": "是" if (r["duration_s"] or 0) >= 25 * 60 else "否",
            "三选一组数": len(s["offers"]),
            "选了": c["chosen"],
            "重置": c["rerolled"] + c["reset"],
            "稍后/未决定": c["deferred"] + c["unknown"],
            "选了的增益": "、".join(s["chosen"]),
            "出现过的增益": "、".join(f"{n}×{k}" if k > 1 else n for n, k in s["appeared"].items()),
            "中途开始记录": "是" if r["joined_late"] else "",
        })

    names = {}
    for a in d["appearances"]:
        names.setdefault(a["offer_id"], {})[a["slot"]] = a["name"]
    offer_rows = []
    for o in d["offers"]:
        r = runs.get(o["run_id"], {})
        n = names.get(o["id"], {})
        offer_rows.append({
            "对局编号": o["run_id"],
            "开始时间": fmt_time(r.get("started_at")),
            "游戏版本": r.get("game_version") or "",
            "文明": civ_of(r) if r else "",
            "第几组": o["seq"],
            "游戏时间": fmt_dur(o["game_time_s"]),
            "增益1": n.get(0, ""), "增益2": n.get(1, ""), "增益3": n.get(2, ""),
            "结果": STATUS.get(o["status"], o["status"] or ""),
            "选了": o["chosen_name"] or "",
        })

    os.makedirs(out_dir, exist_ok=True)
    files = []
    for fn, rows in (("历史记录_对局.csv", run_rows), ("历史记录_三选一.csv", offer_rows)):
        path = os.path.join(out_dir, fn)
        if not rows:
            continue
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:   # 带 BOM，Excel 打开不乱码
                w = csv.DictWriter(f, fieldnames=list(rows[0]))
                w.writeheader()
                w.writerows(rows)
        except PermissionError:
            raise SystemExit(f"写不进 {fn}：是不是在 Excel 里开着？关掉再导出。")
        files.append(path)
    return files, len(run_rows), len(offer_rows)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="导出炼狱历史记录表格")
    ap.add_argument("--db", default=os.path.join(HERE, "crucible.db"))
    ap.add_argument("--out", default=HERE)
    ap.add_argument("--open", action="store_true", help="导出后用 Excel 打开对局表")
    a = ap.parse_args()
    files, nr, no = export(a.db, a.out)
    print(f"已导出 {nr} 局、{no} 组三选一：")
    for f in files:
        print("  " + f)
    if a.open and files:
        os.startfile(files[0])

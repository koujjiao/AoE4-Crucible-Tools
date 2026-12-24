"""SQLite 存储。只记录确认过的炼狱局，统计时只算时长达标（默认 ≥25 分钟）的局。"""
import difflib
import json
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  started_at REAL, ended_at REAL,
  mission TEXT, difficulty TEXT, outcome TEXT, medal TEXT,
  duration_s INTEGER,          -- 存活时长（秒），优先取结算画面，否则取计时器最大值
  duration_source TEXT,        -- result / timer
  civ_key TEXT, mission_key TEXT,
  joined_late INTEGER DEFAULT 0,
  note TEXT,
  game_version TEXT            -- 帝国时代4 版本号（RelicCardinal.exe 的文件版本，如 17.1.12465.0）
);
CREATE TABLE IF NOT EXISTS excluded_runs (run_id INTEGER PRIMARY KEY, reason TEXT);
CREATE TABLE IF NOT EXISTS offers (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER, seq INTEGER, game_time_s INTEGER,
  status TEXT,                 -- chosen 选了 / rerolled 手动重掷 / reset 被整组刷新 / deferred 稍后选择 / unknown
  chosen_slot INTEGER, chosen_name TEXT,
  created_at REAL
);
CREATE TABLE IF NOT EXISTS appearances (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  offer_id INTEGER, run_id INTEGER, slot INTEGER,
  name TEXT, raw_name TEXT, description TEXT
);
CREATE TABLE IF NOT EXISTS boons (
  name TEXT PRIMARY KEY, description TEXT, first_seen REAL
);
"""


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(runs)")}
        if "game_version" not in cols:   # 老数据库补列
            self.db.execute("ALTER TABLE runs ADD COLUMN game_version TEXT")
        self.db.commit()
        self._known = {r[0]: r[1] or "" for r in self.db.execute("SELECT name, description FROM boons")}

    # ---- 增益名归一：OCR 偶尔错一两个字，名字+描述都很像就并到已有名字 ----
    def canonical(self, raw, desc):
        if not raw:
            return raw
        if raw in self._known:
            return raw
        best, best_score = None, 0.0
        for name, d in self._known.items():
            n = difflib.SequenceMatcher(None, raw, name).ratio()
            dd = difflib.SequenceMatcher(None, desc or "", d).ratio() if (desc and d) else 0.0
            score = n * 0.5 + dd * 0.5
            if len(raw) == len(name) and n >= 0.75 and dd >= 0.85 and score > best_score:
                best, best_score = name, score
        if best:
            return best
        self._known[raw] = desc or ""
        self.db.execute("INSERT OR IGNORE INTO boons(name, description, first_seen) VALUES (?,?,?)",
                        (raw, desc, time.time()))
        self.db.commit()
        return raw

    def new_run(self, civ_key=None, mission_key=None, joined_late=False, game_version=None, started_at=None):
        cur = self.db.execute("INSERT INTO runs(started_at, civ_key, mission_key, joined_late, game_version) "
                              "VALUES (?,?,?,?,?)", (time.time() if started_at is None else started_at, civ_key, mission_key, int(joined_late), game_version))
        self.db.commit()
        return cur.lastrowid

    def finish_run(self, run_id, **kw):
        kw["ended_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in kw)
        self.db.execute(f"UPDATE runs SET {cols} WHERE id=?", (*kw.values(), run_id))
        self.db.commit()

    def delete_run(self, run_id):
        """整局删掉（连同三选一和出现记录）。"""
        self.db.execute("DELETE FROM appearances WHERE run_id=?", (run_id,))
        self.db.execute("DELETE FROM offers WHERE run_id=?", (run_id,))
        self.db.execute("DELETE FROM runs WHERE id=?", (run_id,))
        self.db.commit()

    def add_offer(self, run_id, seq, game_time_s, cards):
        """cards: [(raw_name, desc), ...]，返回 (offer_id, [规范名...])"""
        cur = self.db.execute("INSERT INTO offers(run_id, seq, game_time_s, status, created_at) VALUES (?,?,?,?,?)",
                              (run_id, seq, game_time_s, "unknown", time.time()))
        oid = cur.lastrowid
        names = []
        for slot, (raw, desc) in enumerate(cards):
            name = self.canonical(raw, desc)
            names.append(name)
            self.db.execute("INSERT INTO appearances(offer_id, run_id, slot, name, raw_name, description) "
                            "VALUES (?,?,?,?,?,?)", (oid, run_id, slot, name, raw, desc))
        self.db.commit()
        return oid, names

    def set_offer_status(self, offer_id, status, slot=None, name=None):
        self.db.execute("UPDATE offers SET status=?, chosen_slot=?, chosen_name=? WHERE id=?",
                        (status, slot, name, offer_id))
        self.db.commit()

    def run_summary(self, run_id):
        """一局的增益汇总：每组明细、出现过的增益（含次数）、选了哪些、各状态次数。"""
        offers = []
        for oid, seq, gt, status, cname in self.db.execute(
                "SELECT id, seq, game_time_s, status, chosen_name FROM offers WHERE run_id=? ORDER BY seq, id",
                (run_id,)).fetchall():
            names = [r[0] for r in self.db.execute(
                "SELECT name FROM appearances WHERE offer_id=? ORDER BY slot", (oid,))]
            offers.append({"seq": seq, "game_time_s": gt, "status": status, "chosen_name": cname, "names": names})
        seen = {}
        for o in offers:
            for n in o["names"]:
                if n:
                    seen[n] = seen.get(n, 0) + 1
        counts = {k: sum(1 for o in offers if o["status"] == k)
                  for k in ("chosen", "rerolled", "reset", "deferred", "unknown")}
        return {
            "run_id": run_id,
            "offers": offers,
            "appeared": seen,                                   # 名字 -> 出现次数（按出现顺序）
            "chosen": [o["chosen_name"] or "?" for o in offers if o["status"] == "chosen"],
            "counts": counts,
        }

    def export(self):
        q = lambda sql: [dict(zip([c[0] for c in cur.description], row)) for cur in [self.db.execute(sql)] for row in cur.fetchall()]
        return {
            "runs": q("SELECT * FROM runs WHERE id NOT IN (SELECT run_id FROM excluded_runs) ORDER BY id"),
            "offers": q("SELECT * FROM offers WHERE run_id NOT IN (SELECT run_id FROM excluded_runs) ORDER BY id"),
            "appearances": q("SELECT * FROM appearances WHERE run_id NOT IN (SELECT run_id FROM excluded_runs) ORDER BY id"),
            "boons": q("SELECT * FROM boons ORDER BY name"),
        }


if __name__ == "__main__":
    import sys
    print(json.dumps(Store(sys.argv[1]).export(), ensure_ascii=False, indent=1))

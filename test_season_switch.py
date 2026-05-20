"""
季末資料庫切換邏輯 — 完整測試腳本
====================================
測試四個面向：
  A. 季末最後一筆（寫入時剛好跨越換季時間）
  B. 重啟後正確判斷應使用哪個季度 DB
  C. 跨季查詢能自動合併兩個 DB 的資料
  E. 5年保留政策（超過 20 季自動刪除最舊的）

不需要真實等到季末，全部用假時間模擬。
用法：
  python -X utf8 test_season_switch.py
"""

import sqlite3
import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from typing import Optional

# ──────────────────────────────────────────────────────────
# 被測模組：換季邏輯（可注入假時間）
# ──────────────────────────────────────────────────────────

TZ_TW = timezone(timedelta(hours=8))
TEST_DB_DIR = "./test_dbs"   # 測試用 DB 放在這個資料夾，不污染正式 DB

# ── 保留政策 ──────────────────────────────────────────────
MAX_SEASONS = 20            # 保留最近 20 季（5 年）
                            # 第 21 季建立時自動刪除第 1 季

# 季度定義：key = 季度代碼，value = (起始月份, 結束月份)
SEASONS = {
    'Q1': (1,  3),   # 1–3 月
    'Q2': (4,  6),   # 4–6 月
    'Q3': (7,  9),   # 7–9 月
    'Q4': (10, 12),  # 10–12 月
}

def get_season(dt: datetime) -> str:
    """根據 datetime 回傳季度代碼，例如 'Q1'"""
    month = dt.month
    for code, (start, end) in SEASONS.items():
        if start <= month <= end:
            return code
    raise ValueError(f"無法判斷季度：month={month}")

def get_db_path(dt: datetime, db_dir: str = TEST_DB_DIR) -> str:
    """根據 datetime 回傳對應的 DB 檔案路徑"""
    season = get_season(dt)
    year   = dt.year
    return os.path.join(db_dir, f"temperature_{year}_{season}.db")

def _parse_db_sort_key(filename: str):
    """
    從檔名 temperature_YYYY_QN.db 解析出可排序的 tuple (year, quarter_num)。
    用於找出最舊/最新的 DB。
    """
    import re
    m = re.match(r'temperature_(\d{4})_Q(\d)\.db$', os.path.basename(filename))
    if m:
        return (int(m.group(1)), int(m.group(2)))
    return (9999, 9)   # 無法解析的放最後

def list_season_dbs(db_dir: str):
    """列出目錄中所有季度 DB，依時間由舊到新排序。"""
    import glob
    pattern = os.path.join(db_dir, 'temperature_????_Q?.db')
    files = glob.glob(pattern)
    files.sort(key=_parse_db_sort_key)
    return files

def cleanup_old_seasons(db_dir: str, max_seasons: int = MAX_SEASONS):
    """
    保留政策：若季度 DB 數量超過 max_seasons，
    從最舊的開始刪除，直到剩下 max_seasons 個。
    回傳被刪除的檔案清單（方便記錄 log）。
    """
    import logging
    dbs = list_season_dbs(db_dir)
    deleted = []
    while len(dbs) > max_seasons:
        oldest = dbs.pop(0)          # 最舊的第一個
        try:
            os.remove(oldest)
            deleted.append(oldest)
            logging.warning(f"[保留政策] 已刪除最舊季度 DB：{os.path.basename(oldest)}")
        except OSError as e:
            logging.error(f"[保留政策] 刪除失敗：{oldest} — {e}")
    return deleted

def init_season_db(db_path: str, db_dir: str = None):
    """
    確保季度 DB 存在且有正確的 table。
    db_dir 不為 None 時，建立完畢後自動執行保留政策清除。
    """
    os.makedirs(os.path.dirname(db_path) or '.', exist_ok=True)
    is_new = not os.path.exists(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute('''
        CREATE TABLE IF NOT EXISTS temperatures (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            channel   TEXT,
            name      TEXT,
            value     REAL,
            status    TEXT DEFAULT 'NORMAL'
        )
    ''')
    conn.commit()
    conn.close()
    # 新建 DB 時才觸發清理，避免每次寫入都掃目錄
    if is_new and db_dir:
        cleanup_old_seasons(db_dir)

def save_reading(channel: str, value: float, fake_now: Optional[datetime] = None,
                 db_dir: str = TEST_DB_DIR):
    """
    寫入一筆溫度資料到對應季度的 DB。
    fake_now: 注入假時間（測試用）；None 代表使用真實台灣時間。
    新建 DB 時自動觸發保留政策清除。
    """
    now = fake_now if fake_now is not None else datetime.now(TZ_TW)
    db_path = get_db_path(now, db_dir)
    init_season_db(db_path, db_dir=db_dir)   # 傳入 db_dir 啟用自動清除
    ts = now.strftime('%Y-%m-%d %H:%M:%S')
    conn = sqlite3.connect(db_path)
    conn.execute(
        'INSERT INTO temperatures (timestamp, channel, name, value) VALUES (?, ?, ?, ?)',
        (ts, channel, channel, value)
    )
    conn.commit()
    conn.close()
    return db_path, ts

def query_range(date_from: datetime, date_to: datetime,
                channel: Optional[str] = None, db_dir: str = TEST_DB_DIR):
    """
    跨季查詢：自動找出時間範圍內涉及的所有季度 DB，合併回傳。
    """
    # 找出所有涉及的季度
    involved_dbs = set()
    cursor = date_from.replace(day=1)
    while cursor <= date_to:
        db_path = get_db_path(cursor, db_dir)
        if os.path.exists(db_path):
            involved_dbs.add(db_path)
        # 跳到下個月
        if cursor.month == 12:
            cursor = cursor.replace(year=cursor.year + 1, month=1)
        else:
            cursor = cursor.replace(month=cursor.month + 1)

    from_str = date_from.strftime('%Y-%m-%d %H:%M:%S')
    to_str   = date_to.strftime('%Y-%m-%d %H:%M:%S')

    all_rows = []
    for db_path in sorted(involved_dbs):
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        q = 'SELECT * FROM temperatures WHERE timestamp BETWEEN ? AND ?'
        params = [from_str, to_str]
        if channel:
            q += ' AND channel = ?'
            params.append(channel)
        rows = conn.execute(q, params).fetchall()
        all_rows.extend([dict(r) for r in rows])
        conn.close()

    # 依時間排序
    all_rows.sort(key=lambda r: r['timestamp'])
    return all_rows


# ──────────────────────────────────────────────────────────
# 測試案例
# ──────────────────────────────────────────────────────────

class TestSeasonSwitch(unittest.TestCase):

    def setUp(self):
        """每個測試前清空測試 DB 目錄"""
        import shutil
        if os.path.exists(TEST_DB_DIR):
            shutil.rmtree(TEST_DB_DIR)
        os.makedirs(TEST_DB_DIR, exist_ok=True)

    # ── 測試 A：季末最後一筆 / 跨越換季時間點 ──────────────

    def test_A1_last_write_goes_to_old_db(self):
        """12月31日 23:59:55 寫入 → 應進入 Q4 DB"""
        fake_time = datetime(2024, 12, 31, 23, 59, 55, tzinfo=TZ_TW)
        db_path, ts = save_reading('ch01', -18.5, fake_now=fake_time)
        self.assertIn('2024_Q4', db_path, f"應寫入 Q4 DB，實際: {db_path}")
        conn = sqlite3.connect(db_path)
        row = conn.execute('SELECT * FROM temperatures WHERE channel="ch01"').fetchone()
        conn.close()
        self.assertIsNotNone(row, "Q4 DB 應有資料")
        self.assertEqual(row[1], ts, "timestamp 應正確")

    def test_A2_first_write_goes_to_new_db(self):
        """1月1日 00:00:05 寫入 → 應進入下一年 Q1 DB"""
        fake_time = datetime(2025, 1, 1, 0, 0, 5, tzinfo=TZ_TW)
        db_path, _ = save_reading('ch01', -20.0, fake_now=fake_time)
        self.assertIn('2025_Q1', db_path, f"應寫入 2025_Q1 DB，實際: {db_path}")

    def test_A3_no_data_loss_across_boundary(self):
        """
        跨越 12月31日→1月1日 連續寫入 10 筆，
        確認舊 DB 和新 DB 各有正確筆數，無遺漏。
        """
        base = datetime(2024, 12, 31, 23, 59, 55, tzinfo=TZ_TW)
        written = []
        for i in range(10):
            t = base + timedelta(seconds=5 * i)  # 每 5 秒一筆
            db_path, ts = save_reading('ch01', -18.0 - i * 0.1, fake_now=t)
            written.append((t, db_path))

        # 哪些在 Q4、哪些在 Q1
        q4_count = sum(1 for t, _ in written if t.year == 2024 and t.month == 12)
        q1_count = sum(1 for t, _ in written if t.year == 2025 and t.month == 1)

        db_q4 = os.path.join(TEST_DB_DIR, 'temperature_2024_Q4.db')
        db_q1 = os.path.join(TEST_DB_DIR, 'temperature_2025_Q1.db')

        # 驗證 Q4 DB
        conn = sqlite3.connect(db_q4)
        actual_q4 = conn.execute('SELECT COUNT(*) FROM temperatures').fetchone()[0]
        conn.close()

        # 驗證 Q1 DB
        conn = sqlite3.connect(db_q1)
        actual_q1 = conn.execute('SELECT COUNT(*) FROM temperatures').fetchone()[0]
        conn.close()

        print(f"\n  [A3] 寫入 10 筆：Q4={q4_count} 筆期望，實際={actual_q4}；Q1={q1_count} 筆期望，實際={actual_q1}")
        self.assertEqual(actual_q4, q4_count, "Q4 DB 筆數不符")
        self.assertEqual(actual_q1, q1_count, "Q1 DB 筆數不符")
        self.assertEqual(actual_q4 + actual_q1, 10, "總筆數應為 10，無遺漏也無重複")

    def test_A4_no_duplicate_write(self):
        """邊界時間點只寫一次，不能同時寫進兩個 DB"""
        boundary = datetime(2025, 1, 1, 0, 0, 0, tzinfo=TZ_TW)
        save_reading('ch01', -19.0, fake_now=boundary)

        db_q4 = os.path.join(TEST_DB_DIR, 'temperature_2024_Q4.db')
        db_q1 = os.path.join(TEST_DB_DIR, 'temperature_2025_Q1.db')

        q4_count = 0
        if os.path.exists(db_q4):
            conn = sqlite3.connect(db_q4)
            q4_count = conn.execute('SELECT COUNT(*) FROM temperatures').fetchone()[0]
            conn.close()

        q1_count = 0
        if os.path.exists(db_q1):
            conn = sqlite3.connect(db_q1)
            q1_count = conn.execute('SELECT COUNT(*) FROM temperatures').fetchone()[0]
            conn.close()

        total = q4_count + q1_count
        print(f"\n  [A4] 邊界寫入：Q4={q4_count}，Q1={q1_count}，合計={total}")
        self.assertEqual(total, 1, f"邊界時間點只能寫一次，實際合計 {total} 筆")

    # ── 測試 B：系統重啟後正確判斷應使用哪個季度 DB ────────

    def test_B1_restart_uses_correct_db_in_q1(self):
        """重啟後，2月應使用 Q1 DB"""
        fake_now = datetime(2025, 2, 15, 10, 0, 0, tzinfo=TZ_TW)
        db_path = get_db_path(fake_now)
        self.assertIn('2025_Q1', db_path)

    def test_B2_restart_uses_correct_db_in_q4(self):
        """重啟後，11月應使用 Q4 DB"""
        fake_now = datetime(2025, 11, 1, 0, 0, 0, tzinfo=TZ_TW)
        db_path = get_db_path(fake_now)
        self.assertIn('2025_Q4', db_path)

    def test_B3_restart_after_season_change(self):
        """
        模擬：Q4 寫了幾筆 → 程式重啟（模擬 Q1 時間）→ 繼續寫入 Q1 DB，
        確認重啟後不會繼續寫入舊 Q4 DB。
        """
        # 季末寫 3 筆
        for i in range(3):
            t = datetime(2024, 12, 31, 23, 59, 0, tzinfo=TZ_TW) + timedelta(seconds=i * 10)
            save_reading('ch02', -5.0, fake_now=t)

        # 重啟後（1月1日）寫 2 筆
        for i in range(2):
            t = datetime(2025, 1, 1, 0, 0, 5, tzinfo=TZ_TW) + timedelta(seconds=i * 5)
            save_reading('ch02', -6.0, fake_now=t)

        db_q4 = os.path.join(TEST_DB_DIR, 'temperature_2024_Q4.db')
        db_q1 = os.path.join(TEST_DB_DIR, 'temperature_2025_Q1.db')

        conn_q4 = sqlite3.connect(db_q4)
        q4_count = conn_q4.execute('SELECT COUNT(*) FROM temperatures WHERE channel="ch02"').fetchone()[0]
        conn_q4.close()

        conn_q1 = sqlite3.connect(db_q1)
        q1_count = conn_q1.execute('SELECT COUNT(*) FROM temperatures WHERE channel="ch02"').fetchone()[0]
        conn_q1.close()

        print(f"\n  [B3] 重啟測試：Q4(3 筆)={q4_count}，Q1(2 筆)={q1_count}")
        self.assertEqual(q4_count, 3, "Q4 應有 3 筆（重啟前）")
        self.assertEqual(q1_count, 2, "Q1 應有 2 筆（重啟後），不應流入舊 DB")

    # ── 測試 C：跨季查詢自動合併兩個 DB ────────────────────

    def test_C1_cross_season_query_merges_dbs(self):
        """查詢 2024-Q4 到 2025-Q1 跨季區間，應自動合併兩個 DB 的資料"""
        # 在 Q4 寫 4 筆
        for i in range(4):
            t = datetime(2024, 12, 30, 10, i, 0, tzinfo=TZ_TW)
            save_reading('ch03', -10.0 - i, fake_now=t)

        # 在 Q1 寫 3 筆
        for i in range(3):
            t = datetime(2025, 1, 2, 10, i, 0, tzinfo=TZ_TW)
            save_reading('ch03', -12.0 - i, fake_now=t)

        # 跨季查詢
        from_dt = datetime(2024, 12, 30, 0, 0, 0, tzinfo=TZ_TW)
        to_dt   = datetime(2025, 1,  2, 23, 59, 59, tzinfo=TZ_TW)
        rows = query_range(from_dt, to_dt, channel='ch03')

        print(f"\n  [C1] 跨季合併查詢：回傳 {len(rows)} 筆（預期 7）")
        self.assertEqual(len(rows), 7, "跨季查詢應合併兩個 DB 共 7 筆")

    def test_C2_cross_season_query_ordered_by_time(self):
        """跨季查詢回傳的資料應依時間排序"""
        times_q4 = [
            datetime(2024, 12, 31, 22, 0, 0, tzinfo=TZ_TW),
            datetime(2024, 12, 31, 23, 0, 0, tzinfo=TZ_TW),
        ]
        times_q1 = [
            datetime(2025, 1, 1, 1, 0, 0, tzinfo=TZ_TW),
            datetime(2025, 1, 1, 2, 0, 0, tzinfo=TZ_TW),
        ]
        for t in times_q4 + times_q1:
            save_reading('ch04', -15.0, fake_now=t)

        from_dt = datetime(2024, 12, 31, 0, 0, 0, tzinfo=TZ_TW)
        to_dt   = datetime(2025, 1,  1, 23, 59, 59, tzinfo=TZ_TW)
        rows = query_range(from_dt, to_dt, channel='ch04')

        timestamps = [r['timestamp'] for r in rows]
        self.assertEqual(timestamps, sorted(timestamps), "跨季查詢結果應依時間升序排列")
        print(f"\n  [C2] 時間排序正確: {timestamps}")

    def test_C3_cross_season_no_leakage(self):
        """跨季查詢不應撈出範圍外的資料"""
        # 寫範圍外（Q3）
        save_reading('ch05', -8.0, fake_now=datetime(2024, 9, 1, 12, 0, 0, tzinfo=TZ_TW))
        # 寫範圍內（Q4）
        save_reading('ch05', -9.0, fake_now=datetime(2024, 11, 1, 12, 0, 0, tzinfo=TZ_TW))
        # 寫範圍內（Q1）
        save_reading('ch05', -10.0, fake_now=datetime(2025, 2, 1, 12, 0, 0, tzinfo=TZ_TW))
        # 寫範圍外（Q2）
        save_reading('ch05', -11.0, fake_now=datetime(2025, 5, 1, 12, 0, 0, tzinfo=TZ_TW))

        from_dt = datetime(2024, 10, 1, 0, 0, 0, tzinfo=TZ_TW)
        to_dt   = datetime(2025, 3, 31, 23, 59, 59, tzinfo=TZ_TW)
        rows = query_range(from_dt, to_dt, channel='ch05')

        print(f"\n  [C3] 範圍查詢筆數={len(rows)}（預期 2，不含範圍外的 Q3/Q2）")
        self.assertEqual(len(rows), 2, "不應撈出查詢範圍以外的資料")

    def test_C4_single_season_query_still_works(self):
        """查詢只在一個季度內，應正常運作不出錯"""
        for i in range(5):
            t = datetime(2025, 3, i + 1, 10, 0, 0, tzinfo=TZ_TW)
            save_reading('ch06', -7.0 + i * 0.5, fake_now=t)

        from_dt = datetime(2025, 3, 1, 0, 0, 0, tzinfo=TZ_TW)
        to_dt   = datetime(2025, 3, 31, 23, 59, 59, tzinfo=TZ_TW)
        rows = query_range(from_dt, to_dt, channel='ch06')

        print(f"\n  [C4] 單季查詢：{len(rows)} 筆（預期 5）")
        self.assertEqual(len(rows), 5)

    # ── 測試 D：輔助函數正確性 ──────────────────────────────

    def test_D1_get_season_coverage(self):
        """確認 12 個月都能正確對應季度"""
        expected = {
            1:'Q1', 2:'Q1', 3:'Q1',
            4:'Q2', 5:'Q2', 6:'Q2',
            7:'Q3', 8:'Q3', 9:'Q3',
            10:'Q4',11:'Q4',12:'Q4',
        }
        for month, expected_q in expected.items():
            dt = datetime(2025, month, 15, tzinfo=TZ_TW)
            self.assertEqual(get_season(dt), expected_q,
                             f"{month}月應是 {expected_q}")

    def test_D2_db_path_format(self):
        """確認 DB 路徑格式正確"""
        dt = datetime(2025, 4, 1, tzinfo=TZ_TW)
        path = get_db_path(dt, db_dir='./dbs')
        expected = os.path.join('./dbs', 'temperature_2025_Q2.db')
        self.assertEqual(path, expected)

    # ── 測試 E：5 年保留政策（MAX_SEASONS = 20）────────────

    def _make_n_seasons(self, n: int, start_year: int = 2020, start_q: int = 1):
        """快速建立 n 個季度 DB（每個各寫 1 筆），回傳建立順序的檔名清單"""
        q_map = {1: 1, 2: 4, 3: 7, 4: 10}  # Q -> 代表月份
        year, q = start_year, start_q
        created = []
        for _ in range(n):
            month = q_map[q]
            t = datetime(year, month, 15, 10, 0, 0, tzinfo=TZ_TW)
            db_path, _ = save_reading('ch01', -5.0, fake_now=t)
            created.append(os.path.basename(db_path))
            q += 1
            if q > 4:
                q = 1
                year += 1
        return created

    def test_E1_under_limit_no_deletion(self):
        """建立 20 個季度 DB（剛好達到上限），不應刪除任何檔案"""
        self._make_n_seasons(20)
        remaining = list_season_dbs(TEST_DB_DIR)
        print(f"\n  [E1] 建立 20 季，現有 {len(remaining)} 個 DB（預期 20，不刪除）")
        self.assertEqual(len(remaining), 20)

    def test_E2_21st_triggers_deletion_of_1st(self):
        """建立第 21 個季度 DB 時，應自動刪除最舊的第 1 季"""
        self._make_n_seasons(20)   # 建立 2020-Q1 ~ 2024-Q4
        oldest_before = os.path.basename(list_season_dbs(TEST_DB_DIR)[0])

        # 建立第 21 季（2025-Q1）
        t21 = datetime(2025, 1, 15, 10, 0, 0, tzinfo=TZ_TW)
        save_reading('ch01', -5.0, fake_now=t21)

        remaining = list_season_dbs(TEST_DB_DIR)
        names = [os.path.basename(f) for f in remaining]
        print(f"\n  [E2] 第21季建立後：剩 {len(remaining)} 個 DB，最舊={names[0]}，最新={names[-1]}")
        print(f"       被刪除的舊 DB：{oldest_before}")

        self.assertEqual(len(remaining), 20, "仍應保留 20 個（不多不少）")
        self.assertNotIn(oldest_before, names, f"最舊的 {oldest_before} 應被刪除")
        self.assertIn('temperature_2025_Q1.db', names, "最新季應存在")
        self.assertNotIn('temperature_2020_Q1.db', names, "2020-Q1 應已被刪除")

    def test_E3_continuous_deletion_over_time(self):
        """連續建立 25 季，始終只保留最新 20 季"""
        self._make_n_seasons(25)   # 2020-Q1 ~ 2026-Q1
        remaining = list_season_dbs(TEST_DB_DIR)
        names = [os.path.basename(f) for f in remaining]
        print(f"\n  [E3] 建立 25 季後：剩 {len(remaining)} 個 DB")
        print(f"       最舊={names[0]}，最新={names[-1]}")

        self.assertEqual(len(remaining), 20, "應始終只保留 20 個")
        # 25 季 = 6年1季，最舊應從 2020-Q1 前進到 2021-Q2
        self.assertNotIn('temperature_2020_Q1.db', names)
        self.assertNotIn('temperature_2020_Q2.db', names)
        self.assertNotIn('temperature_2020_Q3.db', names)
        self.assertNotIn('temperature_2020_Q4.db', names)
        self.assertNotIn('temperature_2021_Q1.db', names)

    def test_E4_deleted_db_is_truly_gone(self):
        """被刪除的 DB 檔案確實不存在於磁碟"""
        self._make_n_seasons(21)
        deleted_path = os.path.join(TEST_DB_DIR, 'temperature_2020_Q1.db')
        print(f"\n  [E4] 檔案是否確實刪除：{not os.path.exists(deleted_path)}")
        self.assertFalse(os.path.exists(deleted_path), "被刪除的 DB 不應存在於磁碟")

    def test_E5_new_season_data_intact_after_cleanup(self):
        """清理舊檔後，新季度的資料應完整保留"""
        self._make_n_seasons(20)
        t = datetime(2025, 1, 15, 10, 0, 0, tzinfo=TZ_TW)
        for i in range(5):
            save_reading('ch07', -10.0 - i, fake_now=t + timedelta(minutes=i))

        db_new = os.path.join(TEST_DB_DIR, 'temperature_2025_Q1.db')
        conn = sqlite3.connect(db_new)
        cnt = conn.execute('SELECT COUNT(*) FROM temperatures WHERE channel="ch07"').fetchone()[0]
        conn.close()
        print(f"\n  [E5] 清理後新季資料筆數={cnt}（預期 5）")
        self.assertEqual(cnt, 5, "新季資料不應受清理影響")


# ──────────────────────────────────────────────────────────
# 互動式模擬：連續模擬跨季寫入（可視化結果）
# ──────────────────────────────────────────────────────────

def run_visual_simulation():
    """
    模擬 1：季末換季（12/31 → 1/1 連續寫入 15 筆，觀察 DB 切換）
    模擬 2：5 年保留政策（連續建立 22 季，觀察自動刪除）
    """
    import shutil
    SIM_DIR = "./sim_dbs"
    if os.path.exists(SIM_DIR):
        shutil.rmtree(SIM_DIR)
    os.makedirs(SIM_DIR)

    # ── 模擬 1：季末換季 ──
    base = datetime(2024, 12, 31, 23, 59, 40, tzinfo=TZ_TW)
    print("\n" + "="*60)
    print("[模擬1] 季末換季：連續寫入 15 筆（每 5 秒）")
    print("="*60)
    for i in range(15):
        t = base + timedelta(seconds=5 * i)
        db_path, ts = save_reading('ch01', -18.0 - i*0.1, fake_now=t, db_dir=SIM_DIR)
        db_name = os.path.basename(db_path)
        marker = " <-- 切換!" if i > 0 and get_season(t) != get_season(base + timedelta(seconds=5*(i-1))) else ""
        print(f"  [{i+1:02d}] {ts}  ->  {db_name}{marker}")

    print("\n各 DB 筆數：")
    for fn in sorted(os.listdir(SIM_DIR)):
        fp = os.path.join(SIM_DIR, fn)
        conn = sqlite3.connect(fp)
        cnt = conn.execute('SELECT COUNT(*) FROM temperatures').fetchone()[0]
        conn.close()
        print(f"  {fn}: {cnt} 筆")

    from_dt = datetime(2024, 12, 31, 23, 59, 0, tzinfo=TZ_TW)
    to_dt   = datetime(2025,  1,  1,  0,  1, 0, tzinfo=TZ_TW)
    rows = query_range(from_dt, to_dt, db_dir=SIM_DIR)
    print(f"  跨季合併查詢回傳 {len(rows)} 筆")
    shutil.rmtree(SIM_DIR)

    # ── 模擬 2：5 年保留政策 ──
    if os.path.exists(SIM_DIR):
        shutil.rmtree(SIM_DIR)
    os.makedirs(SIM_DIR)

    print("\n" + "="*60)
    print(f"[模擬2] 5年保留政策：連續建立 22 季（上限 MAX_SEASONS={MAX_SEASONS}）")
    print("="*60)
    q_map = {1: 1, 2: 4, 3: 7, 4: 10}
    year, q = 2020, 1
    for i in range(22):
        month = q_map[q]
        t = datetime(year, month, 15, 10, 0, 0, tzinfo=TZ_TW)
        db_path, _ = save_reading('ch01', -5.0, fake_now=t, db_dir=SIM_DIR)
        all_dbs = list_season_dbs(SIM_DIR)
        db_name = os.path.basename(db_path)
        deleted_mark = " (已刪最舊)" if len(all_dbs) < i + 1 else ""
        print(f"  第{i+1:02d}季 {db_name}  -> 現有 {len(all_dbs)} 個 DB{deleted_mark}")
        q += 1
        if q > 4:
            q = 1
            year += 1

    all_dbs = list_season_dbs(SIM_DIR)
    names = [os.path.basename(f) for f in all_dbs]
    print(f"\n  最終保留：{names[0]} ~ {names[-1]}，共 {len(all_dbs)} 個")
    shutil.rmtree(SIM_DIR)
    print("="*60)


# ──────────────────────────────────────────────────────────
# 主入口
# ──────────────────────────────────────────────────────────

if __name__ == '__main__':
    print("\n" + "="*60)
    print("  溫度系統 — 季末換季邏輯 單元測試")
    print("="*60)

    # 執行視覺化模擬
    run_visual_simulation()

    # 執行所有 unit tests
    print("\n🧪 執行 Unit Tests...\n")
    loader = unittest.TestLoader()
    suite  = loader.loadTestsFromTestCase(TestSeasonSwitch)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)

    # 結論
    print("\n" + "="*60)
    if result.wasSuccessful():
        print("✅ 所有測試通過！換季邏輯正確。")
    else:
        print(f"❌ 有 {len(result.failures)} 個失敗、{len(result.errors)} 個錯誤")
    print("="*60)

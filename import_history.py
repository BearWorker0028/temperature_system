"""
業主歷史數據匯入腳本
====================
來源：業主數據紀錄.xlsx
格式：每月一個工作表，欄位 = [日, 時間, 通道1, 通道2, ..., 通道N]
間隔：原始約每分鐘一筆

轉換規則：
  - 每一筆原始資料 → 展開為 12 筆（每 5 秒一筆：00, 05, 10, ... 55 秒）
  - 各筆值相同（因為原始只有分鐘精度，沒有秒內的變化資料）
  - 寫入對應季度 DB（透過現有 modbus_reader 的換季邏輯）

用法：
  python import_history.py [--dry-run]
  --dry-run: 只統計，不真正寫入
"""

import sys
import sqlite3
import os
import re
import glob
import openpyxl
from datetime import datetime, timedelta, timezone
from collections import defaultdict

# ─── 設定（與 modbus_reader.py 一致）──────────────────────────────
XLSX_PATH   = '業主數據紀錄.xlsx'
DB_DIR      = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
MAX_SEASONS = 20
TZ_TW       = timezone(timedelta(hours=8))
DRY_RUN     = '--dry-run' in sys.argv

# 每分鐘展開為 12 筆（0, 5, 10, ... 55 秒）
EXPAND_SECONDS = list(range(0, 60, 5))   # [0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55]

# 欄位對應：C(index2)→ch01 ... H(index7)→ch06
# 對應 modbus_reader.py 的 CHANNEL_CONFIG
COLUMN_MAP = {
    2: ('ch01', '成品庫'),
    3: ('ch02', '急速庫16HP'),
    4: ('ch03', '冷藏庫(小)'),
    5: ('ch04', '冷藏庫(大)'),
    6: ('ch05', '原料庫'),
    7: ('ch06', '急速庫10HP'),
}

# ─── 季度 DB 函數（複製自 modbus_reader.py）─────────────────────
SEASONS = {'Q1':(1,3),'Q2':(4,6),'Q3':(7,9),'Q4':(10,12)}

def get_season(dt):
    for code, (s, e) in SEASONS.items():
        if s <= dt.month <= e:
            return code

def get_db_path(dt):
    return os.path.join(DB_DIR, f"temperature_{dt.year}_{get_season(dt)}.db")

def _parse_key(fn):
    m = re.match(r'temperature_(\d{4})_Q(\d)\.db$', os.path.basename(fn))
    return (int(m.group(1)), int(m.group(2))) if m else (9999, 9)

def list_season_dbs():
    files = glob.glob(os.path.join(DB_DIR, 'temperature_????_Q?.db'))
    files.sort(key=_parse_key)
    return files

def cleanup_old_seasons():
    dbs = list_season_dbs()
    while len(dbs) > MAX_SEASONS:
        oldest = dbs.pop(0)
        try:
            os.remove(oldest)
            print(f"  [保留政策] 已刪除最舊季度 DB：{os.path.basename(oldest)}")
        except OSError as e:
            print(f"  [保留政策] 刪除失敗：{e}")

def init_season_db(db_path):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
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
    if is_new:
        cleanup_old_seasons()

# ─── 批次寫入（使用 executemany 加速）────────────────────────────
def batch_insert(db_path, rows):
    """rows: list of (timestamp, channel, name, value)"""
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executemany(
        'INSERT INTO temperatures (timestamp, channel, name, value, status) VALUES (?, ?, ?, ?, ?)',
        [(ts, ch, name, val, 'NORMAL') for ts, ch, name, val in rows]
    )
    conn.commit()
    conn.close()

# ─── 主匯入邏輯 ──────────────────────────────────────────────────
def parse_datetime(date_val, time_val):
    """
    合併日欄與時間欄。
    「忽略時間」= 只取時:分，秒統一補 0（去除資料記錄器啟動時的秒數偏移）。
    """
    if isinstance(date_val, datetime):
        base_date = date_val.date()
    else:
        return None

    if hasattr(time_val, 'hour'):
        # datetime.time 物件
        h, m = time_val.hour, time_val.minute
    elif isinstance(time_val, timedelta):
        total = int(time_val.total_seconds())
        h, m  = divmod(total // 60, 60)
    else:
        return None

    # 秒數統一為 0（忽略原始的秒數偏移）
    return datetime(base_date.year, base_date.month, base_date.day, h, m, 0)

def import_xlsx():
    print(f"\n{'='*60}")
    print(f"  業主歷史數據匯入")
    print(f"  來源：{XLSX_PATH}")
    print(f"  模式：{'模擬（不寫入）' if DRY_RUN else '正式寫入'}")
    print(f"  展開：每分鐘 → {len(EXPAND_SECONDS)} 筆（每 5 秒）")
    print(f"{'='*60}\n")

    wb = openpyxl.load_workbook(XLSX_PATH, read_only=True, data_only=True)
    sheets = wb.sheetnames
    print(f"工作表（共 {len(sheets)} 個）：{sheets}\n")

    # 按 DB 分組暫存，最後批次寫入
    db_batches = defaultdict(list)
    total_source_rows = 0
    total_expanded    = 0
    skip_count        = 0

    for sheet_name in sheets:
        ws = wb[sheet_name]
        print(f"讀取工作表：{sheet_name}（{ws.max_row} 列）")

        sheet_rows = 0
        for row_idx, row in enumerate(ws.iter_rows(values_only=True)):
            if row_idx == 0:
                # 標題列，印出確認
                print(f"  欄位：{row}")
                continue

            date_val = row[0]
            time_val = row[1]
            dt = parse_datetime(date_val, time_val)
            if dt is None:
                skip_count += 1
                continue

            # 每分鐘展開為 12 筆
            for sec in EXPAND_SECONDS:
                expanded_dt = dt.replace(second=sec)
                ts = expanded_dt.strftime('%Y-%m-%d %H:%M:%S')
                db_path = get_db_path(expanded_dt)

                for col_idx, (ch, name) in COLUMN_MAP.items():
                    val = row[col_idx]
                    if val is None:
                        continue
                    try:
                        val = round(float(val), 4)
                    except (TypeError, ValueError):
                        continue
                    db_batches[db_path].append((ts, ch, name, val))

            sheet_rows += 1
            total_source_rows += 1

        total_expanded += sheet_rows * len(EXPAND_SECONDS)
        print(f"  有效資料列：{sheet_rows}，展開後：{sheet_rows * len(EXPAND_SECONDS)} 筆")

    wb.close()

    # 統計
    print(f"\n{'─'*60}")
    print(f"  原始合計：{total_source_rows} 筆")
    print(f"  展開合計：{total_expanded} 筆（x{len(EXPAND_SECONDS)}）")
    print(f"  跳過資料：{skip_count} 筆（日期格式異常）")
    print(f"\n  各季度 DB 預計寫入筆數：")
    total_writes = 0
    for db_path in sorted(db_batches.keys(), key=_parse_key):
        cnt = len(db_batches[db_path])
        total_writes += cnt
        print(f"    {os.path.basename(db_path)}: {cnt:,} 筆")
    print(f"    合計：{total_writes:,} 筆")

    if DRY_RUN:
        print("\n  [模擬模式] 未寫入任何資料。移除 --dry-run 參數後重新執行即可正式匯入。")
        return

    # 正式寫入（先清空再寫，避免重複）
    print("\nWriting to DBs...")
    for db_path in sorted(db_batches.keys(), key=_parse_key):
        rows = db_batches[db_path]
        init_season_db(db_path)
        conn = sqlite3.connect(db_path)
        conn.execute("DELETE FROM temperatures")
        conn.commit()
        conn.close()
        batch_insert(db_path, rows)
        print(f"  [OK] {os.path.basename(db_path)}: {len(rows):,} 筆")

    print(f"\n{'='*60}")
    print(f"  匯入完成！共 {total_writes:,} 筆")
    print(f"{'='*60}\n")


if __name__ == '__main__':
    import_xlsx()

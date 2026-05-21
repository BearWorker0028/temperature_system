import sqlite3
import time
import logging
import requests
import os
import re
import glob
from datetime import datetime, timezone, timedelta
from pymodbus.client import ModbusTcpClient
from pymodbus.framer import FramerType

try:
    import psycopg
except ImportError:
    psycopg = None

DATABASE_URL = os.getenv('DATABASE_URL', '').strip()
USE_POSTGRES = bool(DATABASE_URL)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s'
)

CHANNEL_CONFIG = {
    'ch01': {'reg': 0, 'slave': 1, 'name': '成品庫',      'enabled': True},
    'ch02': {'reg': 1, 'slave': 1, 'name': '急速庫16HP',  'enabled': True},
    'ch03': {'reg': 2, 'slave': 1, 'name': '冷藏庫(小)',  'enabled': True},
    'ch04': {'reg': 3, 'slave': 1, 'name': '冷藏庫(大)',  'enabled': True},
    'ch05': {'reg': 4, 'slave': 1, 'name': '原料庫',      'enabled': True},
    'ch06': {'reg': 5, 'slave': 1, 'name': '急速庫10HP',  'enabled': True},
    'ch07': {'reg': 0, 'slave': 2, 'name': '處理廠',      'enabled': True},
    'ch08': {'reg': 1, 'slave': 2, 'name': '儲冰桶',      'enabled': True},
    'ch09': {'reg': 2, 'slave': 2, 'name': '熱水桶',      'enabled': True},
    'ch10': {'reg': 3, 'slave': 2, 'name': '機房',        'enabled': True},
    'ch11': {'reg': 4, 'slave': 2, 'name': '電器室',      'enabled': True},
    'ch12': {'reg': 5, 'slave': 2, 'name': '電腦室',      'enabled': True},
}

API_BASE      = os.getenv('API_BASE', 'http://127.0.0.1:5000').rstrip('/')
PUBLISH_TO_API = os.getenv('PUBLISH_TO_API', '0').lower() in ('1', 'true', 'yes', 'on')
ALARM_COOLDOWN = 600  # 秒，同通道同類型間隔 10 分鐘才再次記錄

# Pushover 設定
PUSHOVER_TOKEN = "ad3gj3cr3r9sj8rbhco4dtc18sg9pp"
PUSHOVER_USER  = "uebufgy7v4hb7gy3tmd6pdnqqtwjbp"

def send_pushover(title, message):
    if not PUSHOVER_TOKEN or not PUSHOVER_USER:
        logging.warning("Pushover Token/User 未設定，跳過推播")
        return
    try:
        resp = requests.post("https://api.pushover.net/1/messages.json", data={
            "token":   PUSHOVER_TOKEN,
            "user":    PUSHOVER_USER,
            "title":   title,
            "message": message
        }, timeout=5)
        if resp.status_code == 200:
            logging.info(f"Pushover 推播發送成功: {title}")
        else:
            logging.error(f"Pushover 回應異常 HTTP {resp.status_code}: {resp.text}")
    except Exception as e:
        logging.error(f"Pushover 發送失敗: {e}")
last_alarm_time = {}
violation_start_time = {}

TZ_TW = timezone(timedelta(hours=8))

# ── 季度資料庫設定 ────────────────────────────────────────────
DB_DIR      = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
MAX_SEASONS = 20   # 保留最近 20 季（5 年），第 21 季建立時自動刪除第 1 季

SEASONS = {
    'Q1': (1,  3),
    'Q2': (4,  6),
    'Q3': (7,  9),
    'Q4': (10, 12),
}

def get_season(dt: datetime) -> str:
    """依 datetime 回傳季度代碼，例如 'Q1'"""
    for code, (start, end) in SEASONS.items():
        if start <= dt.month <= end:
            return code
    raise ValueError(f"無法判斷季度：month={dt.month}")

def get_db_path(dt: datetime = None) -> str:
    """依 datetime 回傳對應的季度 DB 路徑"""
    if dt is None:
        dt = datetime.now(TZ_TW)
    return os.path.join(DB_DIR, f"temperature_{dt.year}_{get_season(dt)}.db")

def _parse_db_sort_key(filename: str):
    """從檔名解析 (year, quarter) 排序 key"""
    m = re.match(r'temperature_(\d{4})_Q(\d)\.db$', os.path.basename(filename))
    return (int(m.group(1)), int(m.group(2))) if m else (9999, 9)

def list_season_dbs() -> list:
    """列出所有季度 DB，依時間由舊到新排序"""
    files = glob.glob(os.path.join(DB_DIR, 'temperature_????_Q?.db'))
    files.sort(key=_parse_db_sort_key)
    return files

def cleanup_old_seasons():
    """
    保留政策：DB 數超過 MAX_SEASONS 時，從最舊的開始刪除。
    每次刪除都以 WARNING 等級寫入 log，方便日後稽核。
    """
    dbs = list_season_dbs()
    while len(dbs) > MAX_SEASONS:
        oldest = dbs.pop(0)
        try:
            os.remove(oldest)
            logging.warning(f"[保留政策] 已刪除最舊季度 DB：{os.path.basename(oldest)}")
        except OSError as e:
            logging.error(f"[保留政策] 刪除失敗：{oldest} — {e}")

def init_season_db(db_path: str):
    """確保季度 DB 存在且有正確的 table；新建時觸發保留政策清除"""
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
        cleanup_old_seasons()   # 新 DB 才掃目錄，避免每筆寫入都觸發

# ─────────────────────────────────────────────────────────────

def tw_now():
    """取得台灣時間字串"""
    return datetime.now(TZ_TW).strftime('%Y-%m-%d %H:%M:%S')

def raw_to_temp(raw):
    if raw > 32767:
        raw = raw - 65536
    temp = raw / 10.0
    if temp <= -199.0:
        return None
    return temp

def get_alarm_settings():
    try:
        r = requests.get(f'{API_BASE}/api/alarm_settings', timeout=3)
        return r.json()
    except Exception as e:
        logging.error(f"取得警報設定失敗: {e}")
        return {}

def check_and_log_alarm(ch, name, value, settings):
    s = settings.get(ch)
    if not s:
        return 'NORMAL'

    # 警報總開關：關閉時完全跳過，不發聲、不推播、不標紅
    if not int(s.get('alarm_enabled', 1)):
        if ch in violation_start_time:
            del violation_start_time[ch]
        return 'NORMAL'

    hi = s.get('hi')
    lo = s.get('lo')
    delay_minutes = s.get('delay', 0)
    alarm_type = None


    if hi is not None and value > hi:
        alarm_type = 'HIGH'
    elif lo is not None and value < lo:
        alarm_type = 'LOW'

    if not alarm_type:
        if ch in violation_start_time:
            del violation_start_time[ch]
            # 溫度回到正常，清除冷卻記錄，讓下次超標可以重新發報
            for key in [f'{ch}_HIGH', f'{ch}_LOW']:
                if key in last_alarm_time:
                    del last_alarm_time[key]
            logging.info(f"{ch} ({name}) 溫度恢復正常，警報狀態已重置")
        return 'NORMAL'

    now = time.time()
    if ch not in violation_start_time:
        violation_start_time[ch] = now

    elapsed_minutes = (now - violation_start_time[ch]) / 60.0
    if elapsed_minutes < delay_minutes:
        return 'DELAYING'

    key      = f'{ch}_{alarm_type}'
    last_t   = last_alarm_time.get(key, 0)

    if now - last_t < ALARM_COOLDOWN:
        return 'TRIGGERED'

    try:
        requests.post(f'{API_BASE}/api/alarm_history', json={
            'channel':    ch,
            'name':       name,
            'value':      value,
            'alarm_type': alarm_type,
            'hi':         hi,
            'lo':         lo
        }, timeout=3)
        
        # 發送 Pushover 推播
        msg = f"通道: {name} ({ch.upper()})\n目前溫度: {value}°C\n警報類型: {'🔴 高溫超標' if alarm_type=='HIGH' else '🔵 低溫超標'}"
        send_pushover("⚠️ 溫度預警通知", msg)

        last_alarm_time[key] = now
        logging.warning(
            f"警報記錄! {ch} {name}: {value}C "
            f"({'超過上限 hi='+str(hi) if alarm_type=='HIGH' else '低於下限 lo='+str(lo)})"
        )
    except Exception as e:
        logging.error(f"寫入警報歷史失敗: {e}")

    return 'TRIGGERED'

def init_db():
    """初始化當前季度的溫度 DB（舊名稱保留，供 __main__ 呼叫）"""
    db_path = get_db_path()
    init_season_db(db_path)
    logging.info(f"季度資料庫初始化完成：{os.path.basename(db_path)}")

def read_all_channels():
    client = ModbusTcpClient(
        '192.168.2.1',
        port=23,
        framer=FramerType.RTU
    )

    results = {}

    if not client.connect():
        logging.error("Modbus 連線失敗")
        return None

    try:
        from collections import defaultdict
        slaves = defaultdict(dict)
        for ch, cfg in CHANNEL_CONFIG.items():
            if cfg.get('enabled', False):
                slave_id = cfg.get('slave', 1)
                slaves[slave_id][ch] = cfg

        for slave_id, channels in slaves.items():
            if not channels:
                continue
            try:
                max_reg  = max(cfg['reg'] for cfg in channels.values())
                
                response = client.read_holding_registers(address=0, count=max_reg + 1, device_id=slave_id)

                if not response.isError():
                    for ch, cfg in channels.items():
                        raw  = response.registers[cfg['reg']]
                        temp = raw_to_temp(raw)
                        if temp is None:
                            logging.warning(f"Slave {slave_id} - {ch} ({cfg['name']}) 異常，跳過")
                        else:
                            results[ch] = {'name': cfg['name'], 'value': temp}
                            logging.info(f"Slave {slave_id} - {ch} {cfg['name']}: {temp}C (raw={raw})")
                else:
                    logging.error(f"模組 {slave_id} 讀取錯誤: {response}")
            except Exception as e:
                logging.error(f"模組 {slave_id} 讀取發生未預期錯誤: {e}")
    except Exception as e:
        logging.error(f"準備讀取參數時發生錯誤: {e}")
    finally:
        client.close()

    return results if results else None

def save_to_db(data, fake_now: datetime = None):
    """
    將溫度資料寫入對應季度的 DB。
    fake_now: 測試用假時間，正式運行傳 None 使用系統時間。
    新季度 DB 建立時自動觸發保留政策，刪除超過 MAX_SEASONS 的舊季度。
    """
    now     = fake_now if fake_now is not None else datetime.now(TZ_TW)
    db_path = get_db_path(now)
    init_season_db(db_path)      # 新 DB 時建表 + 觸發清除舊季
    ts      = now.strftime('%Y-%m-%d %H:%M:%S')
    conn    = sqlite3.connect(db_path)
    cursor  = conn.cursor()
    for ch, info in data.items():
        cursor.execute('''
            INSERT INTO temperatures (timestamp, channel, name, value, status)
            VALUES (?, ?, ?, ?, ?)
        ''', (ts, ch, info['name'], info['value'], info.get('status', 'NORMAL')))
    conn.commit()
    conn.close()
    logging.info(f"已儲存 {len(data)} 筆資料 ({ts}) -> {os.path.basename(db_path)}")

def save_to_postgres(data, timestamp: str):
    if not psycopg:
        logging.error("psycopg 未安裝，無法寫入 PostgreSQL")
        return
    try:
        with psycopg.connect(DATABASE_URL) as conn:
            with conn.cursor() as cursor:
                for ch, info in data.items():
                    cursor.execute(
                        'INSERT INTO temperatures (timestamp, channel, name, value, status) '
                        'VALUES (%s, %s, %s, %s, %s)',
                        (timestamp, ch, info['name'], float(info['value']),
                         info.get('status', 'NORMAL'))
                    )
        logging.info(f"已儲存 {len(data)} 筆資料至 Supabase ({timestamp})")
    except Exception as e:
        logging.error(f"Supabase 寫入失敗: {e}")

def publish_to_backend(data):
    if not PUBLISH_TO_API:
        return
    try:
        payload = {
            'timestamp': tw_now(),
            'readings': data
        }
        resp = requests.post(f'{API_BASE}/api/temperatures', json=payload, timeout=5)
        if resp.status_code == 200:
            logging.info(f"Published {len(data)} readings to backend")
        else:
            logging.error(f"Publish failed HTTP {resp.status_code}: {resp.text}")
    except Exception as e:
        logging.error(f"Publish failed: {e}")

if __name__ == '__main__':
    init_db()
    logging.info("溫度監控啟動 (Pt100 模式 / 台灣時間)")

    while True:
        alarm_settings = get_alarm_settings()
        data = read_all_channels()
        if data:
            for ch, info in data.items():
                status = check_and_log_alarm(ch, info['name'], info['value'], alarm_settings)
                info['status'] = status
            ts = tw_now()
            if USE_POSTGRES:
                save_to_postgres(data, ts)
            else:
                save_to_db(data)
            publish_to_backend(data)
        else:
            logging.error("本次讀取無有效資料")
        time.sleep(5)

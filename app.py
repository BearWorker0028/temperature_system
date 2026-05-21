from flask import Flask, Response, jsonify, render_template, request, send_file, stream_with_context
import sqlite3
import io
import json
import os
import re
import glob
import time
from datetime import datetime, timedelta, timezone
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:
    psycopg = None
    dict_row = None

app = Flask(__name__)

@app.after_request
def add_cors_headers(response):
    response.headers['Access-Control-Allow-Origin'] = os.getenv('CORS_ORIGIN', '*')
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type'
    response.headers['Access-Control-Allow-Methods'] = 'GET,POST,OPTIONS'
    return response

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_ROOT = os.getenv('DATA_ROOT', BASE_DIR)

# ── 季度 DB 設定（與 modbus_reader.py 一致）──────────────────────────────
DB_DIR   = os.getenv('DB_DIR', os.path.join(DATA_ROOT, 'data'))
MAIN_DB_PATH = os.getenv('MAIN_DB_PATH', os.path.join(DATA_ROOT, 'temperature.db'))
DATABASE_URL = os.getenv('DATABASE_URL', '').strip()
USE_POSTGRES = bool(DATABASE_URL)
TZ_TW_APP = timezone(timedelta(hours=8))
SEASONS_APP = {'Q1':(1,3),'Q2':(4,6),'Q3':(7,9),'Q4':(10,12)}

def get_pg():
    if not psycopg:
        raise RuntimeError('psycopg is required when DATABASE_URL is set')
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)

def _fmt_ts(value):
    if isinstance(value, datetime):
        return value.astimezone(TZ_TW_APP).strftime('%Y-%m-%d %H:%M:%S')
    return value

def _alarm_settings_map():
    if USE_POSTGRES:
        with get_pg() as conn:
            rows = conn.execute('SELECT * FROM alarm_settings ORDER BY channel').fetchall()
            return {r['channel']: dict(r) for r in rows}

    aconn = get_db()
    alarm_map = {r['channel']: dict(r)
                 for r in aconn.execute('SELECT * FROM alarm_settings ORDER BY channel').fetchall()}
    aconn.close()
    return alarm_map

def _get_season(dt: datetime) -> str:
    for code, (s, e) in SEASONS_APP.items():
        if s <= dt.month <= e:
            return code

def _season_db_path(dt: datetime = None) -> str:
    if dt is None:
        dt = datetime.now(TZ_TW_APP)
    return os.path.join(DB_DIR, f"temperature_{dt.year}_{_get_season(dt)}.db")

def _parse_key(fn: str):
    m = re.match(r'temperature_(\d{4})_Q(\d)\.db$', os.path.basename(fn))
    return (int(m.group(1)), int(m.group(2))) if m else (9999, 9)

def _season_db_conn(dt: datetime = None):
    """連接指定時間的季度 DB（自動建表）"""
    path = _season_db_path(dt)
    if not os.path.exists(path):
        return None
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn

def _init_season_db(db_path: str):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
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

def _latest_temperatures_payload():
    if USE_POSTGRES:
        with get_pg() as conn:
            rows = conn.execute('''
                SELECT DISTINCT ON (channel)
                    channel, name, value, timestamp, status
                FROM temperatures
                ORDER BY channel, timestamp DESC, id DESC
            ''').fetchall()
        alarm_map = _alarm_settings_map()
        result = {}
        for row in rows:
            ch = row['channel']
            value = row['value']
            hi = alarm_map.get(ch, {}).get('hi')
            lo = alarm_map.get(ch, {}).get('lo')
            status = row.get('status') or 'NORMAL'
            result[ch] = {
                'channel': ch,
                'name': row['name'],
                'value': value,
                'timestamp': _fmt_ts(row['timestamp']),
                'hi': hi,
                'lo': lo,
                'in_alarm': (hi is not None and value > hi) or (lo is not None and value < lo),
                'status': status
            }
        return result

    conn = _season_db_conn()
    if conn is None:
        return {}
    cursor = conn.cursor()
    cursor.execute('''
        SELECT t.channel, t.name, t.value, t.timestamp, t.status
        FROM temperatures t
        WHERE t.id IN (
            SELECT MAX(id) FROM temperatures GROUP BY channel
        )
        ORDER BY t.channel
    ''')
    rows = cursor.fetchall()
    conn.close()

    aconn = get_db()
    alarm_map = {r['channel']: dict(r)
                 for r in aconn.execute('SELECT * FROM alarm_settings').fetchall()}
    aconn.close()

    result = {}
    for row in rows:
        ch    = row['channel']
        value = row['value']
        hi    = alarm_map.get(ch, {}).get('hi')
        lo    = alarm_map.get(ch, {}).get('lo')
        status = row['status'] if row['status'] else 'NORMAL'
        result[ch] = {
            'channel':   ch,
            'name':      row['name'],
            'value':     value,
            'timestamp': row['timestamp'],
            'hi':        hi,
            'lo':        lo,
            'in_alarm':  (hi is not None and value > hi) or (lo is not None and value < lo),
            'status':    status
        }
    return result

def _save_temperature_payload(payload):
    readings = payload.get('readings', payload)
    if isinstance(readings, dict):
        readings = [
            {'channel': ch, **info}
            for ch, info in readings.items()
            if isinstance(info, dict)
        ]
    if not isinstance(readings, list):
        raise ValueError('readings must be an object or array')

    now = datetime.now(TZ_TW_APP)
    timestamp = payload.get('timestamp') or now.strftime('%Y-%m-%d %H:%M:%S')
    if USE_POSTGRES:
        saved = 0
        with get_pg() as conn:
            with conn.cursor() as cursor:
                for item in readings:
                    channel = item.get('channel')
                    name = item.get('name') or channel
                    value = item.get('value')
                    if not channel or value is None:
                        continue
                    cursor.execute('''
                        INSERT INTO temperatures (timestamp, channel, name, value, status)
                        VALUES (%s, %s, %s, %s, %s)
                    ''', (timestamp, channel, name, float(value), item.get('status', 'NORMAL')))
                    saved += 1
        return saved, timestamp

    db_path = _season_db_path(now)
    _init_season_db(db_path)

    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    saved = 0
    for item in readings:
        channel = item.get('channel')
        name = item.get('name') or channel
        value = item.get('value')
        if not channel or value is None:
            continue
        cursor.execute('''
            INSERT INTO temperatures (timestamp, channel, name, value, status)
            VALUES (?, ?, ?, ?, ?)
        ''', (timestamp, channel, name, float(value), item.get('status', 'NORMAL')))
        saved += 1
    conn.commit()
    conn.close()
    return saved, timestamp

def _query_temp_range(date_from_str: str, date_to_str: str,
                      channel: str = None, sql_suffix: str = '',
                      suffix_params: list = None):
    """
    跨季溫度查詢：自動合併時間範圍內所有季度 DB。
    回傳 list[dict]，依 timestamp 升序排序。
    """
    if USE_POSTGRES:
        q = 'SELECT id, timestamp, channel, name, value, status FROM temperatures WHERE timestamp BETWEEN %s AND %s'
        params = [date_from_str, date_to_str]
        if channel:
            q += ' AND channel = %s'
            params.append(channel)
        q += ' ORDER BY timestamp'
        with get_pg() as conn:
            rows = conn.execute(q, params).fetchall()
        return [{**dict(r), 'timestamp': _fmt_ts(r['timestamp'])} for r in rows]

    from_dt = datetime.strptime(date_from_str, '%Y-%m-%d %H:%M:%S')
    to_dt   = datetime.strptime(date_to_str,   '%Y-%m-%d %H:%M:%S')

    # 找出所有涉及的季度 DB
    involved = set()
    cur = from_dt.replace(day=1)
    while cur <= to_dt:
        p = _season_db_path(cur)
        if os.path.exists(p):
            involved.add(p)
        cur = cur.replace(month=1, year=cur.year+1) if cur.month == 12 \
              else cur.replace(month=cur.month+1)

    all_rows = []
    for p in sorted(involved, key=_parse_key):
        conn = sqlite3.connect(p)
        conn.row_factory = sqlite3.Row
        q      = 'SELECT * FROM temperatures WHERE timestamp BETWEEN ? AND ?'
        params = [date_from_str, date_to_str]
        if channel:
            q += ' AND channel = ?'
            params.append(channel)
        if sql_suffix:
            q += ' ' + sql_suffix
            params.extend(suffix_params or [])
        all_rows.extend([dict(r) for r in conn.execute(q, params).fetchall()])
        conn.close()

    all_rows.sort(key=lambda r: r['timestamp'])
    return all_rows

# ── 警報設定 / 歷史用的主 DB（不分季度）────────────────────────
def get_db():
    os.makedirs(os.path.dirname(MAIN_DB_PATH), exist_ok=True)
    conn = sqlite3.connect(MAIN_DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

# ============================================================
# 12 通道預設設定
# ============================================================
DEFAULT_CHANNELS = [
    ('ch01', '成品庫',      60, -50),
    ('ch02', '急速庫16HP',  60, -50),
    ('ch03', '冷藏庫(小)',  60, -50),
    ('ch04', '冷藏庫(大)',  60, -50),
    ('ch05', '原料庫',      60, -50),
    ('ch06', '急速庫10HP',  60, -50),
    ('ch07', '處理廠',      60, -50),
    ('ch08', '儲冰桶',      60, -50),
    ('ch09', '熱水桶',      60, -50),
    ('ch10', '機房',        60, -50),
    ('ch11', '電器室',      60, -50),
    ('ch12', '電腦室',      60, -50),
]

def init_db():
    if USE_POSTGRES:
        with get_pg() as conn:
            with conn.cursor() as cursor:
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS temperatures (
                        id BIGSERIAL PRIMARY KEY,
                        timestamp TIMESTAMPTZ NOT NULL,
                        channel TEXT NOT NULL,
                        name TEXT,
                        value DOUBLE PRECISION NOT NULL,
                        status TEXT DEFAULT 'NORMAL'
                    )
                ''')
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_temperatures_channel_time ON temperatures (channel, timestamp DESC)')
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_temperatures_time ON temperatures (timestamp DESC)')
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS alarm_settings (
                        channel TEXT PRIMARY KEY,
                        name TEXT,
                        hi DOUBLE PRECISION,
                        lo DOUBLE PRECISION,
                        delay INTEGER DEFAULT 0,
                        alarm_enabled INTEGER DEFAULT 1
                    )
                ''')
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS alarm_history (
                        id BIGSERIAL PRIMARY KEY,
                        triggered_at TIMESTAMPTZ NOT NULL,
                        channel TEXT,
                        name TEXT,
                        value DOUBLE PRECISION,
                        alarm_type TEXT,
                        hi DOUBLE PRECISION,
                        lo DOUBLE PRECISION
                    )
                ''')
                for ch, name, hi, lo in DEFAULT_CHANNELS:
                    cursor.execute('''
                        INSERT INTO alarm_settings (channel, name, hi, lo)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (channel) DO NOTHING
                    ''', (ch, name, hi, lo))
        return

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS alarm_settings (
            channel TEXT PRIMARY KEY,
            name    TEXT,
            hi      REAL,
            lo      REAL,
            delay   INTEGER DEFAULT 0,
            alarm_enabled INTEGER DEFAULT 1
        )
    ''')
    cols = {r[1] for r in cursor.execute('PRAGMA table_info(alarm_settings)').fetchall()}
    if 'delay' not in cols:
        cursor.execute('ALTER TABLE alarm_settings ADD COLUMN delay INTEGER DEFAULT 0')
    if 'alarm_enabled' not in cols:
        cursor.execute('ALTER TABLE alarm_settings ADD COLUMN alarm_enabled INTEGER DEFAULT 1')
    for ch, name, hi, lo in DEFAULT_CHANNELS:
        cursor.execute(
            "INSERT OR IGNORE INTO alarm_settings (channel, name, hi, lo) VALUES (?, ?, ?, ?)",
            (ch, name, hi, lo)
        )
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS alarm_history (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            triggered_at DATETIME,
            channel      TEXT,
            name         TEXT,
            value        REAL,
            alarm_type   TEXT,
            hi           REAL,
            lo           REAL
        )
    ''')
    conn.commit()
    conn.close()

# ============================================================
# 路由
# ============================================================
@app.route('/')
def index():
    return render_template('index.html')

@app.route('/api/temperatures')
def temperatures():
    if USE_POSTGRES:
        return jsonify(_latest_temperatures_payload())

    # 查詢當前季度 DB 的最新一筆
    conn = _season_db_conn()
    if conn is None:
        return jsonify({})
    cursor = conn.cursor()
    cursor.execute('''
        SELECT t.channel, t.name, t.value, t.timestamp, t.status
        FROM temperatures t
        WHERE t.id IN (
            SELECT MAX(id) FROM temperatures GROUP BY channel
        )
        ORDER BY t.channel
    ''')
    rows = cursor.fetchall()
    conn.close()

    # 警報設定從主 DB 讀取
    aconn = get_db()
    alarm_map = {r['channel']: dict(r)
                 for r in aconn.execute('SELECT * FROM alarm_settings').fetchall()}
    aconn.close()

    result = {}
    for row in rows:
        ch    = row['channel']
        value = row['value']
        hi    = alarm_map.get(ch, {}).get('hi')
        lo    = alarm_map.get(ch, {}).get('lo')
        status = row['status'] if row['status'] else 'NORMAL'
        result[ch] = {
            'channel':   ch,
            'name':      row['name'],
            'value':     value,
            'timestamp': row['timestamp'],
            'hi':        hi,
            'lo':        lo,
            'in_alarm':  (hi is not None and value > hi) or (lo is not None and value < lo),
            'status':    status
        }
    return jsonify(result)

@app.route('/api/temperatures', methods=['POST'])
def add_temperatures():
    try:
        saved, timestamp = _save_temperature_payload(request.get_json(force=True) or {})
    except (TypeError, ValueError) as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify({'status': 'ok', 'saved': saved, 'timestamp': timestamp})

@app.route('/api/temperature_stream')
def temperature_stream():
    @stream_with_context
    def event_stream():
        last_payload = None
        while True:
            payload = _latest_temperatures_payload()
            encoded = json.dumps(payload, ensure_ascii=False)
            if encoded != last_payload:
                yield f"event: temperatures\ndata: {encoded}\n\n"
                last_payload = encoded
            else:
                yield ": keepalive\n\n"
            time.sleep(2)

    return Response(event_stream(), mimetype='text/event-stream')

@app.route('/api/alarm_settings', methods=['GET'])
def get_alarm_settings():
    if USE_POSTGRES:
        result = {}
        for row in _alarm_settings_map().values():
            result[row['channel']] = {
                'channel': row['channel'],
                'name': row['name'],
                'hi': row['hi'],
                'lo': row['lo'],
                'delay': row.get('delay') or 0,
                'alarm_enabled': row.get('alarm_enabled') if row.get('alarm_enabled') is not None else 1
            }
        return jsonify(result)

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT * FROM alarm_settings ORDER BY channel')
    rows = cursor.fetchall()
    conn.close()
    result = {}
    for row in rows:
        result[row['channel']] = {
            'channel':       row['channel'],
            'name':          row['name'],
            'hi':            row['hi'],
            'lo':            row['lo'],
            'delay':         row['delay']         if 'delay'         in row.keys() else 0,
            'alarm_enabled': row['alarm_enabled'] if 'alarm_enabled' in row.keys() else 1
        }
    return jsonify(result)

@app.route('/api/alarm_settings', methods=['POST'])
def save_alarm_settings():
    data = request.json
    if USE_POSTGRES:
        with get_pg() as conn:
            with conn.cursor() as cursor:
                for channel, setting in data.items():
                    cursor.execute('''
                        UPDATE alarm_settings
                        SET hi=%s, lo=%s, delay=%s, alarm_enabled=%s
                        WHERE channel=%s
                    ''', (setting.get('hi'), setting.get('lo'), setting.get('delay', 0),
                          int(setting.get('alarm_enabled', 1)), channel))
        return jsonify({'status': 'ok'})

    conn = get_db()
    cursor = conn.cursor()
    for channel, setting in data.items():
        cursor.execute(
            'UPDATE alarm_settings SET hi=?, lo=?, delay=?, alarm_enabled=? WHERE channel=?',
            (setting.get('hi'), setting.get('lo'), setting.get('delay', 0),
             int(setting.get('alarm_enabled', 1)), channel)
        )
    conn.commit()
    conn.close()
    return jsonify({'status': 'ok'})

# ============================================================
# 警報歷史
# ============================================================
@app.route('/api/alarm_history')
def alarm_history():
    channel   = request.args.get('channel', 'all')
    date_from = request.args.get('from', None)
    date_to   = request.args.get('to',   None)
    limit     = int(request.args.get('limit', 200))

    if USE_POSTGRES:
        conditions, params = [], []
        if channel != 'all':
            conditions.append('channel = %s')
            params.append(channel)
        if date_from:
            conditions.append('triggered_at >= %s')
            params.append(date_from)
        if date_to:
            to_str = date_to if len(date_to) > 10 else date_to + ' 23:59:59'
            conditions.append('triggered_at <= %s')
            params.append(to_str)
        where = ('WHERE ' + ' AND '.join(conditions)) if conditions else ''
        with get_pg() as conn:
            records = conn.execute(f'''
                SELECT id, triggered_at, channel, name, value, alarm_type, hi, lo
                FROM alarm_history {where}
                ORDER BY triggered_at DESC LIMIT %s
            ''', params + [limit]).fetchall()
            summary_rows = conn.execute(f'''
                SELECT channel, name,
                       COUNT(*) as total,
                       SUM(CASE WHEN alarm_type='HIGH' THEN 1 ELSE 0 END) as high_cnt,
                       SUM(CASE WHEN alarm_type='LOW'  THEN 1 ELSE 0 END) as low_cnt
                FROM alarm_history {where} GROUP BY channel, name ORDER BY total DESC
            ''', params).fetchall()
        return jsonify({
            'records': [{**dict(r), 'triggered_at': _fmt_ts(r['triggered_at'])} for r in records],
            'summary': [dict(r) for r in summary_rows],
            'total': len(records)
        })

    conn = get_db()
    cursor = conn.cursor()
    conditions, params = [], []

    if channel != 'all':
        conditions.append('channel = ?')
        params.append(channel)
    if date_from:
        conditions.append('triggered_at >= ?')
        params.append(date_from)
    if date_to:
        to_str = date_to if len(date_to) > 10 else date_to + ' 23:59:59'
        conditions.append('triggered_at <= ?')
        params.append(to_str)

    where = ('WHERE ' + ' AND '.join(conditions)) if conditions else ''
    params.append(limit)

    cursor.execute(f'''
        SELECT id, triggered_at, channel, name, value, alarm_type, hi, lo
        FROM alarm_history {where}
        ORDER BY triggered_at DESC LIMIT ?
    ''', params)
    rows = cursor.fetchall()

    cursor.execute(f'''
        SELECT channel, name,
               COUNT(*) as total,
               SUM(CASE WHEN alarm_type='HIGH' THEN 1 ELSE 0 END) as high_cnt,
               SUM(CASE WHEN alarm_type='LOW'  THEN 1 ELSE 0 END) as low_cnt
        FROM alarm_history {where} GROUP BY channel ORDER BY total DESC
    ''', params[:-1])
    summary_rows = cursor.fetchall()
    conn.close()

    return jsonify({
        'records': [dict(r) for r in rows],
        'summary': [dict(r) for r in summary_rows],
        'total':   len(rows)
    })

@app.route('/api/alarm_history', methods=['POST'])
def add_alarm_history():
    data = request.json
    if USE_POSTGRES:
        tw_now = datetime.now(TZ_TW_APP).strftime('%Y-%m-%d %H:%M:%S')
        with get_pg() as conn:
            conn.execute('''
                INSERT INTO alarm_history (triggered_at, channel, name, value, alarm_type, hi, lo)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            ''', (tw_now, data['channel'], data['name'], data['value'],
                  data['alarm_type'], data['hi'], data['lo']))
        return jsonify({'status': 'ok'})

    conn = get_db()
    cursor = conn.cursor()
    tw_now = datetime.now(timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S')
    cursor.execute('''
        INSERT INTO alarm_history (triggered_at, channel, name, value, alarm_type, hi, lo)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    ''', (tw_now, data['channel'], data['name'], data['value'],
          data['alarm_type'], data['hi'], data['lo']))
    conn.commit()
    conn.close()
    return jsonify({'status': 'ok'})

# ============================================================
# 圖表資料
# ============================================================
@app.route('/api/chart_data')
def chart_data():
    range_type = request.args.get('range', 'realtime')
    date_from  = request.args.get('from', None)
    date_to    = request.args.get('to',   None)

    now_tw = datetime.now(TZ_TW_APP)

    if range_type == 'custom' and date_from and date_to:
        from_str = date_from
        to_str   = date_to
    else:
        minutes  = {'realtime': 60, '4h': 240, '24h': 1440}.get(range_type, 60)
        from_str = (now_tw - timedelta(minutes=minutes)).strftime('%Y-%m-%d %H:%M:%S')
        to_str   = now_tw.strftime('%Y-%m-%d %H:%M:%S')

    rows = _query_temp_range(from_str, to_str)

    # 警報設定從主 DB
    alarm_map = _alarm_settings_map()

    series = {}
    for row in rows:
        ch = row['channel']
        if ch not in series:
            series[ch] = {'name': row['name'] or ch, 'data': []}
        series[ch]['data'].append({'t': row['timestamp'], 'v': row['value']})

    stats = {}
    for ch, s in series.items():
        vals  = [d['v'] for d in s['data']]
        times = [d['t'] for d in s['data']]
        if vals:
            max_v = max(vals)
            min_v = min(vals)
            hi    = alarm_map.get(ch, {}).get('hi')
            lo    = alarm_map.get(ch, {}).get('lo')
            stats[ch] = {
                'name':     s['name'],
                'max':      round(max_v, 1),
                'max_time': times[vals.index(max_v)],
                'min':      round(min_v, 1),
                'min_time': times[vals.index(min_v)],
                'avg':      round(sum(vals)/len(vals), 1),
                'count':    len(vals),
                'in_alarm': any(
                    (hi is not None and v > hi) or (lo is not None and v < lo)
                    for v in vals
                ),
                'hi': hi,
                'lo': lo
            }

    return jsonify({'series': series, 'stats': stats, 'alarm_map': alarm_map})

# ============================================================
# 報表下載
# ============================================================
@app.route('/api/report/download')
def report_download():
    report_type = request.args.get('type', 'month')
    channel     = request.args.get('channel', 'ch01')

    # 取得頻道資訊
    if USE_POSTGRES:
        with get_pg() as conn:
            ch_info = conn.execute(
                'SELECT name, hi, lo FROM alarm_settings WHERE channel=%s',
                (channel,)
            ).fetchone()
    else:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute('SELECT name, hi, lo FROM alarm_settings WHERE channel=?', (channel,))
        ch_info = cursor.fetchone()
        conn.close()
    ch_name = ch_info['name'] if ch_info else channel
    hi      = ch_info['hi']   if ch_info else None
    lo      = ch_info['lo']   if ch_info else None

    # 計算時間範圍
    if report_type == 'month':
        time_param = request.args.get('time', '')
        yr, mo    = map(int, time_param.split('-'))
        d_from    = datetime(yr, mo, 1, 0, 0, 0)
        if mo == 12:
            d_to  = datetime(yr, 12, 31, 23, 59, 59)
        else:
            d_to  = (datetime(yr, mo+1, 1) - timedelta(seconds=1))
        date_from = d_from.strftime('%Y-%m-%d %H:%M:%S')
        date_to   = d_to.strftime('%Y-%m-%d %H:%M:%S')
        file_label = f'{yr}-{mo:02d}'
        report_name = '月報表'
    elif report_type == 'range':
        from_str = request.args.get('from', '')
        to_str   = request.args.get('to', '')
        d_from   = datetime.strptime(from_str, '%Y-%m-%d')
        d_to     = datetime.strptime(to_str, '%Y-%m-%d').replace(hour=23, minute=59, second=59)
        date_from = d_from.strftime('%Y-%m-%d %H:%M:%S')
        date_to   = d_to.strftime('%Y-%m-%d %H:%M:%S')
        file_label = f'{from_str}_to_{to_str}'
        report_name = '區間報表'
    else:
        return jsonify({'error': 'invalid report type'}), 400

    # 查詢資料 (每分鐘平均)，自動跨季合併
    all_rows = _query_temp_range(date_from, date_to, channel=channel)
    # 將 list[dict] 轉為每分鐘平均
    from collections import defaultdict
    minute_buckets = defaultdict(list)
    for r in all_rows:
        minute_key = r['timestamp'][:16]   # 'YYYY-MM-DD HH:MM'
        minute_buckets[minute_key].append(r['value'])
    data_map = {k: sum(v)/len(v) for k, v in minute_buckets.items()}

    current_time = d_from
    end_time_minute = d_to.replace(second=0, microsecond=0)
    
    report_data = []
    valid_count = 0
    all_vals = []
    
    while current_time <= end_time_minute:
        t_str = current_time.strftime('%Y-%m-%d %H:%M')
        v = data_map.get(t_str)
        if v is not None:
            all_vals.append(v)
            valid_count += 1
            v_rounded = round(v, 1)
            is_alarm = (hi is not None and v_rounded > hi) or (lo is not None and v_rounded < lo)
            status = '⚠ 超標' if is_alarm else '正常'
        else:
            v_rounded = '-'
            status = '無效'
            
        report_data.append((t_str, v_rounded, status))
        current_time += timedelta(minutes=1)

    # 統計摘要
    max_val = round(max(all_vals), 1)               if all_vals else '-'
    min_val = round(min(all_vals), 1)               if all_vals else '-'
    avg_val = round(sum(all_vals) / len(all_vals), 1) if all_vals else '-'

    # ── Excel 樣式 ──
    wb = Workbook()
    ws = wb.active
    ws.title = '資訊摘要'

    accent_fill  = PatternFill(fill_type='solid', fgColor='1A5FA8')
    alarm_fill   = PatternFill(fill_type='solid', fgColor='FDECEA')
    header_font  = Font(name='Arial', bold=True, color='FFFFFF', size=11)
    label_font   = Font(name='Arial', bold=True, size=10)
    value_font   = Font(name='Arial', size=10)
    alarm_font   = Font(name='Arial', color='C0392B', size=10)
    center_align = Alignment(horizontal='center', vertical='center')
    left_align   = Alignment(horizontal='left',   vertical='center')
    thin         = Side(border_style='thin', color='DDDDDD')
    cell_border  = Border(left=thin, right=thin, top=thin, bottom=thin)

    def set_hdr(ws, row, col, text, merge_to=None):
        c = ws.cell(row=row, column=col, value=text)
        c.font = header_font; c.fill = accent_fill
        c.alignment = center_align; c.border = cell_border
        if merge_to:
            ws.merge_cells(f'{c.coordinate}:{merge_to}')

    def set_lbl(ws, row, col, text):
        c = ws.cell(row=row, column=col, value=text)
        c.font = label_font; c.alignment = left_align; c.border = cell_border

    def set_val(ws, row, col, text):
        c = ws.cell(row=row, column=col, value=text)
        c.font = value_font; c.alignment = left_align; c.border = cell_border

    # ── 摘要工作表 ──
    ws.merge_cells('A1:D1')
    ws['A1'].value     = report_name
    ws['A1'].font      = Font(name='Arial', bold=True, size=18, color='1A5FA8')
    ws['A1'].alignment = center_align
    ws.row_dimensions[1].height = 36

    ws.merge_cells('A2:D2')
    ws['A2'].value     = f'建表時間：{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}'
    ws['A2'].font      = Font(name='Arial', size=9, color='888888')
    ws['A2'].alignment = left_align

    # 資訊標題列
    ws.merge_cells('A3:D3')
    set_hdr(ws, 3, 1, '資  訊')
    for col in range(2, 5):
        ws.cell(3, col).fill = accent_fill

    info_rows = [
        ('頻道名稱', f'{ch_name}  ({channel.upper()})'),
        ('起始時間', date_from),
        ('結束時間', date_to),
        ('預警上限', f'{hi} °C' if hi is not None else '未設定'),
        ('預警下限', f'{lo} °C' if lo is not None else '未設定'),
        ('最大值',   f'{max_val} °C' if max_val != '-' else '-'),
        ('最小值',   f'{min_val} °C' if min_val != '-' else '-'),
        ('平均值',   f'{avg_val} °C' if avg_val != '-' else '-'),
        ('有效資料筆數', valid_count),
    ]
    for i, (label, value) in enumerate(info_rows, start=4):
        set_lbl(ws, i, 1, label)
        ws.merge_cells(f'B{i}:D{i}')
        set_val(ws, i, 2, value)
        for col in range(3, 5):
            ws.cell(i, col).border = cell_border

    ws.column_dimensions['A'].width = 16
    ws.column_dimensions['B'].width = 32
    ws.column_dimensions['C'].width = 16
    ws.column_dimensions['D'].width = 16

    # ── 數據工作表 ──
    wd = wb.create_sheet('溫度數據')
    headers = ['時間', '溫度 (°C)', '狀態']
    col_widths = [20, 14, 12]
    for col, (h, w) in enumerate(zip(headers, col_widths), 1):
        set_hdr(wd, 1, col, h)
        wd.column_dimensions[chr(64+col)].width = w

    for r_idx, (t_str, v_rounded, status) in enumerate(report_data, 2):
        vals_row = [t_str, v_rounded, status]
        for col, cell_val in enumerate(vals_row, 1):
            c = wd.cell(r_idx, col, cell_val)
            c.border = cell_border
            c.alignment = left_align
            if status == '⚠ 超標':
                c.fill = alarm_fill
                c.font = alarm_font
            elif status == '無效':
                c.font = Font(name='Arial', color='888888', size=10)

    # 輸出 Excel
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    filename = f'溫度報表_{ch_name}_{file_label}.xlsx'
    return send_file(
        buf,
        as_attachment=True,
        download_name=filename,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )

init_db()

if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5000)

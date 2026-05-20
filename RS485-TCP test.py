"""
Modbus RTU over TCP 封包測試腳本
目標設備: 192.168.2.1:23
參考 modbus_reader.py 設定：每個 slave 有 6 個暫存器 (address 0~5)
"""

from pymodbus.client import ModbusTcpClient
from pymodbus.framer import FramerType
import time

IP = "192.168.2.1"
PORT = 23
START_REGISTER = 0
COUNT = 6   # 對應 ch01~ch06 或 ch07~ch12，各 6 個暫存器

# 頻道名稱對應（與 modbus_reader.py 一致）
SLAVE1_NAMES = ['成品庫', '急速庫16HP', '冷藏庫(小)', '冷藏庫(大)', '原料庫', '急速庫10HP']
SLAVE2_NAMES = ['處理廠', '儲冰桶', '熱水桶', '機房', '電器室', '電腦室']

def raw_to_temp(raw):
    """與 modbus_reader.py 相同的溫度換算"""
    if raw > 32767:
        raw = raw - 65536
    temp = raw / 10.0
    if temp <= -199.0:
        return None
    return temp

print(f"連線到 {IP}:{PORT} ...")
client = ModbusTcpClient(IP, port=PORT, framer=FramerType.RTU)

if client.connect():
    print("連線成功!\n")

    for slave_id, names in [(1, SLAVE1_NAMES), (2, SLAVE2_NAMES)]:
        print(f"=== Slave {slave_id} ===")
        result = client.read_holding_registers(
            address=START_REGISTER,
            count=COUNT,
            device_id=slave_id
        )
        if result.isError():
            print(f"  錯誤: {result}")
        else:
            for idx, raw in enumerate(result.registers):
                temp = raw_to_temp(raw)
                ch = f"ch{slave_id * 6 - 6 + idx + 1:02d}"
                name = names[idx]
                if temp is None:
                    print(f"  {ch} {name}: 離線 (raw={raw})")
                else:
                    print(f"  {ch} {name}: {temp}°C (raw={raw})")
        print()

    client.close()
    print("連線已關閉")
else:
    print("無法連線，請確認 IP 和 Port 是否正確")
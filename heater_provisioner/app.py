import os
import json
import time
import random
import string
import threading
import requests
import paho.mqtt.client as mqtt
from flask import Flask, render_template_string, redirect

app = Flask(__name__)

# ================= 基础常量 =================
SN_FILE = "/config/.device_sn"
OPTIONS_FILE = "/data/options.json"
BRIDGE_CONF = "/share/mosquitto/thingsboard_bridge.conf"
MQTT_HOST = "3.106.110.147:1883"
MQTT_USER = "heater_device"
MQTT_PASS = "Heater@2026_IoT#88"
CLOUD_REGISTER_URL = "https://120426.top/api/factory/register"

LOCAL_MQTT_HOST = "core-mosquitto"
LOCAL_MQTT_PORT = 1883


def load_addon_options():
    """读取 Home Assistant 应用配置页中的动态选项（无需改代码即可增删实体）"""
    defaults = {
        "report_interval": 10,
        "auto_discover_heater": True,
        "extra_entities": [],
    }
    if os.path.exists(OPTIONS_FILE):
        try:
            with open(OPTIONS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                defaults.update(data)
        except Exception as e:
            print(f"[读取应用配置提醒] {e}")
    return defaults


def generate_new_sn():
    chars = string.ascii_uppercase + string.digits
    p1 = "".join(random.choices(chars, k=4))
    p2 = "".join(random.choices(chars, k=4))
    return f"HW-{p1}-{p2}"


def apply_sn_and_bridge(sn, force_restart_mqtt=True):
    with open(SN_FILE, "w", encoding="utf-8") as f:
        f.write(sn)

    try:
        requests.post(CLOUD_REGISTER_URL, json={"sn": sn}, timeout=5)
    except Exception as e:
        print(f"[云端建档提醒] {e}")

    os.makedirs(os.path.dirname(BRIDGE_CONF), exist_ok=True)
    bridge_content = f"""connection aws_iot_bridge
address {MQTT_HOST}

remote_clientid {sn}
remote_username {MQTT_USER}
remote_password {MQTT_PASS}

topic # out 1 aws/out/ devices/{sn}/
topic config in 1 aws/in/ devices/{sn}/

try_private false
cleansession true
notifications false
"""
    with open(BRIDGE_CONF, "w", encoding="utf-8") as f:
        f.write(bridge_content)

    if force_restart_mqtt:
        token = os.environ.get("SUPERVISOR_TOKEN")
        if token:
            try:
                requests.post(
                    "http://supervisor/addons/core_mosquitto/restart",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=10,
                )
            except Exception as e:
                print(f"[重启 Mosquitto 提醒] {e}")


def get_or_init_sn(sync_bridge=False):
    sn = ""
    if os.path.exists(SN_FILE):
        with open(SN_FILE, "r", encoding="utf-8") as f:
            sn = f.read().strip()
    if not sn:
        sn = generate_new_sn()
        sync_bridge = True
    if sync_bridge:
        apply_sn_and_bridge(sn, force_restart_mqtt=True)
    return sn


def collect_heater_telemetry(sn):
    """自动采集热水器核心指标 + 配置页中自由添加的所有额外实体"""
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return None

    opts = load_addon_options()
    auto_discover = opts.get("auto_discover_heater", True)
    extra_list = [e.strip() for e in opts.get("extra_entities", []) if e and e.strip()]
    extra_set = set(extra_list)

    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    try:
        resp = requests.get("http://supervisor/core/api/states", headers=headers, timeout=5)
        if resp.status_code != 200:
            return None
        states = resp.json()
    except Exception as e:
        print(f"[采集 HA 状态异常] {e}")
        return None

    payload = {
        "sn": sn,
        "timestamp": int(time.time()),
        "current_temp": None,
        "target_temp": None,
        "mode": "unknown",
        "power_w": 0.0,
        "energy_kwh": 0.0,
        "entities": {},  # 存放所有额外自定义实体的实时值与属性
    }

    for item in states:
        eid = item.get("entity_id", "")
        state_val = item.get("state")
        attrs = item.get("attributes", {})
        unit = attrs.get("unit_of_measurement", "")

        # 1. 自动发现核心热水器及功率/电量实体
        if auto_discover:
            if eid.startswith("water_heater."):
                payload["mode"] = state_val
                payload["current_temp"] = attrs.get("current_temperature")
                payload["target_temp"] = attrs.get("temperature")
            elif eid.startswith("sensor.") and unit == "W" and (
                "heater" in eid or "water" in eid or "热水" in str(attrs)
            ):
                try:
                    payload["power_w"] = float(state_val)
                except (ValueError, TypeError):
                    pass
            elif eid.startswith("sensor.") and unit == "kWh" and (
                "heater" in eid or "water" in eid or "热水" in str(attrs)
            ):
                try:
                    payload["energy_kwh"] = float(state_val)
                except (ValueError, TypeError):
                    pass

        # 2. 采集用户在「配置 -> extra_entities」中自由添加的任何新实体
        if eid in extra_set:
            # 尝试将纯数字状态转为浮点数，便于云端直接画曲线图
            parsed_val = state_val
            try:
                parsed_val = float(state_val)
            except (ValueError, TypeError):
                pass

            payload["entities"][eid] = {
                "value": parsed_val,
                "unit": unit,
                "friendly_name": attrs.get("friendly_name", eid),
            }
            # 同时在顶层生成一个扁平化键（如 sensor.inlet_temp -> sensor_inlet_temp）方便快速查询
            flat_key = eid.replace(".", "_")
            payload[flat_key] = parsed_val

    return payload


def telemetry_worker():
    time.sleep(8)
    client = mqtt.Client(client_id="local_heater_gateway")

    while True:
        opts = load_addon_options()
        interval = max(5, int(opts.get("report_interval", 10)))
        try:
            sn = get_or_init_sn(sync_bridge=False)
            data = collect_heater_telemetry(sn)
            if data:
                try:
                    client.connect(LOCAL_MQTT_HOST, LOCAL_MQTT_PORT, 60)
                    client.publish("aws/out/report", json.dumps(data, ensure_ascii=False), qos=1)
                    client.disconnect()
                except Exception:
                    cloud_client = mqtt.Client(client_id=f"{sn}_gw")
                    cloud_client.username_pw_set(MQTT_USER, MQTT_PASS)
                    cloud_client.connect("3.106.110.147", 1883, 60)
                    cloud_client.publish(f"devices/{sn}/report", json.dumps(data, ensure_ascii=False), qos=1)
                    cloud_client.disconnect()
        except Exception as e:
            print(f"[遥测上报循环提醒] {e}")

        time.sleep(interval)


HTML_PAGE = """
<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>二维码生成器</title>
  <style>
    body { font-family: sans-serif; background: #f4f6f8; padding: 30px; display: flex; justify-content: center; }
    .card { background: #fff; padding: 30px; border-radius: 12px; box-shadow: 0 2px 12px rgba(0,0,0,0.08); max-width: 500px; width: 100%; text-align: center; }
    .sn { font-size: 28px; font-weight: bold; color: #1a73e8; letter-spacing: 2px; margin: 16px 0; padding: 12px; background: #e8f0fe; border-radius: 8px; }
    .badge { display: inline-block; background: #e6f4ea; color: #137333; padding: 4px 12px; border-radius: 20px; font-size: 13px; margin-bottom: 10px; }
    .qr { margin: 20px 0; }
    .btn { display: inline-block; padding: 12px 24px; font-size: 15px; border: none; border-radius: 8px; cursor: pointer; margin: 6px; text-decoration: none; }
    .btn-primary { background: #1a73e8; color: #fff; }
    .btn-outline { background: #fff; color: #333; border: 1px solid #ccc; }
    .entity-box { margin-top: 22px; text-align: left; background: #f8f9fa; padding: 14px; border-radius: 8px; font-size: 13px; color: #444; }
    .entity-box h4 { margin: 0 0 8px 0; font-size: 14px; color: #222; }
    .tag { display: inline-block; background: #e8eaed; padding: 2px 8px; border-radius: 4px; margin: 2px; font-family: monospace; }
  </style>
</head>
<body>
  <div class="card">
    <div class="badge">● 云端网关运行中（每 {{ interval }} 秒上报一次）</div>
    <h2>🏭 二维码生成器</h2>
    <p style="color:#666;">当前设备唯一串码 (SN)</p>
    <div class="sn">{{ sn }}</div>
    <div class="qr">
      <img src="https://api.qrserver.com/v1/create-qr-code/?size=180x180&data=https://120426.top/?sn={{ sn }}" alt="绑定二维码">
      <p style="font-size: 13px; color: #555;">绑定链接：https://120426.top/?sn={{ sn }}</p>
    </div>
    <form method="post" action="regenerate" onsubmit="return confirm('确定要作废当前串码并重新生成新串码吗？此操作将导致旧二维码贴纸失效！');">
      <button type="submit" class="btn btn-primary">🔄 重新生成新串码并同步云端</button>
    </form>
    <button onclick="window.print()" class="btn btn-outline">🖨️ 打印当前二维码贴纸</button>

    <div class="entity-box">
      <h4>📡 当前已配置的额外上报实体 ({{ extra_entities|length }} 个)</h4>
      {% if extra_entities %}
        {% for eid in extra_entities %}
          <span class="tag">{{ eid }}</span>
        {% endfor %}
      {% else %}
        <span style="color:#888;">当前仅启用自动热水器发现。如需添加更多实体，请前往本应用顶部「配置」页添加。</span>
      {% endif %}
    </div>
  </div>
</body>
</html>
"""


@app.route("/")
def index():
    sn = get_or_init_sn(sync_bridge=False)
    opts = load_addon_options()
    return render_template_string(
        HTML_PAGE,
        sn=sn,
        interval=opts.get("report_interval", 10),
        extra_entities=opts.get("extra_entities", []),
    )


@app.route("/regenerate", methods=["POST"])
def regenerate():
    new_sn = generate_new_sn()
    apply_sn_and_bridge(new_sn, force_restart_mqtt=True)
    return redirect("./")


if __name__ == "__main__":
    get_or_init_sn(sync_bridge=True)
    t = threading.Thread(target=telemetry_worker, daemon=True)
    t.start()
    app.run(host="0.0.0.0", port=8099)

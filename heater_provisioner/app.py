import os
import random
import string
import requests
from flask import Flask, render_template_string, redirect

app = Flask(__name__)

SN_FILE = "/config/.device_sn"
BRIDGE_CONF = "/share/mosquitto/thingsboard_bridge.conf"
MQTT_HOST = "3.106.110.147:1883"
MQTT_USER = "heater_device"
MQTT_PASS = "Heater@2026_IoT#88"
CLOUD_REGISTER_URL = "https://120426.top/api/factory/register"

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
        print(f"云端注册提醒: {e}")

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
                print(f"重启 Mosquitto 提醒: {e}")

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

HTML_PAGE = """
<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>出厂串码管理</title>
  <style>
    body { font-family: sans-serif; background: #f4f6f8; padding: 30px; display: flex; justify-content: center; }
    .card { background: #fff; padding: 30px; border-radius: 12px; box-shadow: 0 2px 12px rgba(0,0,0,0.08); max-width: 460px; width: 100%; text-align: center; }
    .sn { font-size: 28px; font-weight: bold; color: #1a73e8; letter-spacing: 2px; margin: 16px 0; padding: 12px; background: #e8f0fe; border-radius: 8px; }
    .qr { margin: 20px 0; }
    .btn { display: inline-block; padding: 12px 24px; font-size: 15px; border: none; border-radius: 8px; cursor: pointer; margin: 6px; text-decoration: none; }
    .btn-primary { background: #1a73e8; color: #fff; }
    .btn-outline { background: #fff; color: #333; border: 1px solid #ccc; }
  </style>
</head>
<body>
  <div class="card">
    <h2>🏭 热水器小主机出厂串码</h2>
    <p style="color:#666;">当前设备唯一串码 (SN)</p>
    <div class="sn">{{ sn }}</div>
    <div class="qr">
      <img src="https://api.qrserver.com/v1/create-qr-code/?size=180x180&data=https://120426.top/?sn={{ sn }}" alt="绑定二维码">
      <p style="font-size: 13px; color: #555;">绑定链接：https://120426.top/?sn={{ sn }}</p>
    </div>
    <form method="post" action="regenerate">
      <button type="submit" class="btn btn-primary">🔄 重新生成新串码并同步云端</button>
    </form>
    <button onclick="window.print()" class="btn btn-outline">🖨️ 打印当前二维码贴纸</button>
  </div>
</body>
</html>
"""

@app.route("/")
def index():
    sn = get_or_init_sn(sync_bridge=False)
    return render_template_string(HTML_PAGE, sn=sn)

@app.route("/regenerate", methods=["POST"])
def regenerate():
    new_sn = generate_new_sn()
    apply_sn_and_bridge(new_sn, force_restart_mqtt=True)
    return redirect("./")

if __name__ == "__main__":
    get_or_init_sn(sync_bridge=True)
    app.run(host="0.0.0.0", port=8099)

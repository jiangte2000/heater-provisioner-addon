import os
import json
import time
import random
import string
import threading
import requests
import paho.mqtt.client as mqtt
from flask import Flask, render_template_string, redirect, request

app = Flask(__name__)

# ================= 文件路径常量 =================
SN_FILE = "/config/.device_sn"
CUSTOM_SETTINGS_FILE = "/config/.heater_gateway_settings.json"
OPTIONS_FILE = "/data/options.json"
BRIDGE_CONF = "/share/mosquitto/thingsboard_bridge.conf"

LOCAL_MQTT_HOST = "core-mosquitto"
LOCAL_MQTT_PORT = 1883


def get_effective_settings():
    """合并原生配置页(/data/options.json)与网页可视化保存的自定义配置"""
    settings = {
        "mqtt_host": "3.106.110.147:1883",
        "mqtt_user": "heater_device",
        "mqtt_pass": "Heater@2026_IoT#88",
        "cloud_register_url": "https://120426.top/api/factory/register",
        "report_interval": 10,
        "auto_discover_heater": True,
        "extra_entities": [],
    }
    if os.path.exists(OPTIONS_FILE):
        try:
            with open(OPTIONS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                for k, v in data.items():
                    if v is not None and v != "":
                        settings[k] = v
        except Exception as e:
            print(f"[读取原生配置提醒] {e}")

    if os.path.exists(CUSTOM_SETTINGS_FILE):
        try:
            with open(CUSTOM_SETTINGS_FILE, "r", encoding="utf-8") as f:
                custom = json.load(f)
                settings.update(custom)
        except Exception as e:
            print(f"[读取网页配置提醒] {e}")

    return settings


def save_custom_settings(new_data):
    """保存网页端修改的配置，并同步刷新原生配置存储"""
    current = get_effective_settings()
    current.update(new_data)
    with open(CUSTOM_SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(current, f, ensure_ascii=False, indent=2)

    token = os.environ.get("SUPERVISOR_TOKEN")
    if token:
        try:
            requests.post(
                "http://supervisor/addons/self/options",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={
                    "options": {
                        "mqtt_host": current["mqtt_host"],
                        "mqtt_user": current["mqtt_user"],
                        "mqtt_pass": current["mqtt_pass"],
                        "cloud_register_url": current["cloud_register_url"],
                        "report_interval": int(current["report_interval"]),
                        "auto_discover_heater": bool(current["auto_discover_heater"]),
                        "extra_entities": current["extra_entities"],
                    }
                },
                timeout=5,
            )
        except Exception as e:
            print(f"[同步原生配置页提醒] {e}")
    return current


def generate_new_sn():
    chars = string.ascii_uppercase + string.digits
    p1 = "".join(random.choices(chars, k=4))
    p2 = "".join(random.choices(chars, k=4))
    return f"HW-{p1}-{p2}"


def apply_sn_and_bridge(sn, force_restart_mqtt=True):
    sn = sn.strip().upper()
    with open(SN_FILE, "w", encoding="utf-8") as f:
        f.write(sn)

    cfg = get_effective_settings()
    try:
        requests.post(cfg["cloud_register_url"], json={"sn": sn}, timeout=5)
    except Exception as e:
        print(f"[云端建档提醒] {e}")

    os.makedirs(os.path.dirname(BRIDGE_CONF), exist_ok=True)
    bridge_content = f"""connection aws_iot_bridge
address {cfg['mqtt_host']}

remote_clientid {sn}
remote_username {cfg['mqtt_user']}
remote_password {cfg['mqtt_pass']}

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
            sn = f.read().strip().upper()
    if not sn:
        sn = generate_new_sn()
        sync_bridge = True
    if sync_bridge:
        apply_sn_and_bridge(sn, force_restart_mqtt=True)
    return sn


def fetch_ha_states():
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return []
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    try:
        resp = requests.get("http://supervisor/core/api/states", headers=headers, timeout=5)
        if resp.status_code == 200:
            return resp.json()
    except Exception as e:
        print(f"[获取 HA 实体列表异常] {e}")
    return []


def collect_heater_telemetry(sn):
    cfg = get_effective_settings()
    auto_discover = cfg.get("auto_discover_heater", True)
    extra_set = set(e.strip() for e in cfg.get("extra_entities", []) if e and e.strip())

    states = fetch_ha_states()
    if not states:
        return None

    payload = {
        "sn": sn,
        "timestamp": int(time.time()),
        "current_temp": None,
        "target_temp": None,
        "mode": "unknown",
        "power_w": 0.0,
        "energy_kwh": 0.0,
        "entities": {},
    }

    for item in states:
        eid = item.get("entity_id", "")
        state_val = item.get("state")
        attrs = item.get("attributes", {})
        unit = attrs.get("unit_of_measurement", "")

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

        if eid in extra_set:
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
            payload[eid.replace(".", "_")] = parsed_val

    return payload


def telemetry_worker():
    time.sleep(8)
    client = mqtt.Client(client_id="local_heater_gateway")

    while True:
        cfg = get_effective_settings()
        interval = max(5, int(cfg.get("report_interval", 10)))
        try:
            sn = get_or_init_sn(sync_bridge=False)
            data = collect_heater_telemetry(sn)
            if data:
                try:
                    client.connect(LOCAL_MQTT_HOST, LOCAL_MQTT_PORT, 60)
                    client.publish("aws/out/report", json.dumps(data, ensure_ascii=False), qos=1)
                    client.disconnect()
                except Exception:
                    host_parts = cfg["mqtt_host"].split(":")
                    c_host = host_parts[0]
                    c_port = int(host_parts[1]) if len(host_parts) > 1 else 1883
                    cloud_client = mqtt.Client(client_id=f"{sn}_gw")
                    cloud_client.username_pw_set(cfg["mqtt_user"], cfg["mqtt_pass"])
                    cloud_client.connect(c_host, c_port, 60)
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
  <title>二维码生成器与网关配置台</title>
  <style>
    * { box-sizing: border-box; }
    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #f0f2f5; margin: 0; padding: 20px; color: #1f2937; }
    .container { max-width: 960px; margin: 0 auto; display: grid; grid-template-columns: 1fr 1.2fr; gap: 20px; }
    @media (max-width: 800px) { .container { grid-template-columns: 1fr; } }
    .card { background: #fff; padding: 24px; border-radius: 12px; box-shadow: 0 1px 4px rgba(0,0,0,0.08); }
    .card h3 { margin-top: 0; border-bottom: 1px solid #eee; padding-bottom: 12px; font-size: 17px; display: flex; align-items: center; justify-content: space-between; }
    .badge { display: inline-block; background: #e6f4ea; color: #137333; padding: 4px 10px; border-radius: 20px; font-size: 12px; font-weight: 600; }
    .sn-display { font-size: 26px; font-weight: bold; color: #1a73e8; letter-spacing: 2px; margin: 12px 0; padding: 12px; background: #e8f0fe; border-radius: 8px; text-align: center; }
    .qr-box { text-align: center; margin: 16px 0; }
    .form-group { margin-bottom: 14px; text-align: left; }
    .form-group label { display: block; font-size: 13px; font-weight: 600; color: #374151; margin-bottom: 5px; }
    .form-control { width: 100%; padding: 9px 12px; border: 1px solid #d1d5db; border-radius: 6px; font-size: 14px; }
    .btn { display: inline-block; padding: 10px 16px; font-size: 14px; font-weight: 500; border: none; border-radius: 6px; cursor: pointer; text-align: center; }
    .btn-primary { background: #1a73e8; color: #fff; width: 100%; }
    .btn-primary:hover { background: #1557b0; }
    .btn-secondary { background: #f3f4f6; color: #374151; border: 1px solid #d1d5db; }
    .btn-danger { background: #fee2e2; color: #b91c1c; }
    .entity-list { max-height: 360px; overflow-y: auto; border: 1px solid #e5e7eb; border-radius: 8px; padding: 8px; background: #fafafa; }
    .entity-item { display: flex; align-items: center; justify-content: space-between; padding: 8px 10px; border-bottom: 1px solid #eee; background: #fff; margin-bottom: 4px; border-radius: 6px; }
    .entity-item:last-child { border-bottom: none; margin-bottom: 0; }
    .entity-info { display: flex; align-items: center; gap: 10px; overflow: hidden; }
    .entity-name { font-size: 13px; font-weight: 600; color: #111827; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .entity-id { font-size: 11px; color: #6b7280; font-family: monospace; }
    .entity-val { font-size: 12px; font-weight: 600; color: #059669; background: #ecfdf5; padding: 2px 8px; border-radius: 4px; white-space: nowrap; }
    .search-box { margin-bottom: 8px; }
    .notice { background: #eff6ff; color: #1e40af; padding: 10px 14px; border-radius: 8px; font-size: 13px; margin-bottom: 16px; text-align: center; }
    .pwd-wrap { display: flex; gap: 6px; }
  </style>
</head>
<body>
  {% if msg %}
  <div class="notice" style="max-width:960px; margin: 0 auto 16px auto;">✅ {{ msg }}</div>
  {% endif %}

  <div class="container">
    <!-- 左侧：出厂串码与二维码卡片 -->
    <div class="card">
      <h3>
        <span>🏭 设备身份与二维码</span>
        <span class="badge">● 在线运行中</span>
      </h3>

      <div class="sn-display">{{ sn }}</div>

      <div class="qr-box">
        <img src="https://api.qrserver.com/v1/create-qr-code/?size=170x170&data=https://120426.top/?sn={{ sn }}" alt="绑定二维码">
        <p style="font-size: 12px; color: #6b7280; margin-top: 8px;">绑定链接：https://120426.top/?sn={{ sn }}</p>
      </div>

      <div style="display:flex; gap:8px; margin-bottom: 18px;">
        <button type="button" onclick="window.print()" class="btn btn-secondary" style="flex:1;">🖨️ 打印二维码贴纸</button>
        <form method="post" action="regenerate" style="flex:1;" onsubmit="return confirm('确定要重新随机生成新串码吗？旧二维码贴纸将失效！');">
          <button type="submit" class="btn btn-danger" style="width:100%;">🔄 随机换新码</button>
        </form>
      </div>

      <form method="post" action="update_sn" style="border-top: 1px dashed #e5e7eb; padding-top: 14px;">
        <div class="form-group">
          <label>✏️ 手动指定/修改设备串码 (SN)</label>
          <div style="display:flex; gap:8px;">
            <input type="text" name="custom_sn" class="form-control" value="{{ sn }}" placeholder="例如: HW-XXXX-XXXX" required>
            <button type="submit" class="btn btn-secondary" style="white-space:nowrap;">应用串码</button>
          </div>
          <span style="font-size:11px; color:#6b7280;">适用于返修换机继承原客户串码，保存后自动同步云端与MQTT。</span>
        </div>
      </form>
    </div>

    <!-- 右侧：MQTT 参数与动态实体勾选配置 -->
    <div class="card">
      <h3>
        <span>⚙️ MQTT 网关与上报实体配置</span>
        <span style="font-size:12px; color:#6b7280;">每 {{ cfg.report_interval }} 秒上报</span>
      </h3>

      <form method="post" action="save_config">
        <div style="display:grid; grid-template-columns: 1fr 1fr; gap: 10px;">
          <div class="form-group">
            <label>🌐 MQTT 云端地址 (Host:Port)</label>
            <input type="text" name="mqtt_host" class="form-control" value="{{ cfg.mqtt_host }}" required>
          </div>
          <div class="form-group">
            <label>⏱️ 上报周期 (秒)</label>
            <input type="number" name="report_interval" class="form-control" min="5" max="300" value="{{ cfg.report_interval }}" required>
          </div>
        </div>

        <div style="display:grid; grid-template-columns: 1fr 1fr; gap: 10px;">
          <div class="form-group">
            <label>👤 MQTT 认证账号</label>
            <input type="text" name="mqtt_user" class="form-control" value="{{ cfg.mqtt_user }}" required>
          </div>
          <div class="form-group">
            <label>🔑 MQTT 认证密码</label>
            <div class="pwd-wrap">
              <input type="password" id="mqtt_pass" name="mqtt_pass" class="form-control" value="{{ cfg.mqtt_pass }}" required>
              <button type="button" class="btn btn-secondary" style="padding:0 10px;" onclick="togglePwd()">👁️</button>
            </div>
          </div>
        </div>

        <div class="form-group">
          <label style="display:flex; align-items:center; gap:6px; cursor:pointer;">
            <input type="checkbox" name="auto_discover_heater" value="1" {% if cfg.auto_discover_heater %}checked{% endif %}>
            <span>自动采集基础热水器实体 (water_heater.* / 功率 / 用电量)</span>
          </label>
        </div>

        <div class="form-group">
          <label>📡 选择要额外上报到云端的实体 (勾选即可，支持搜索)</label>
          <input type="text" id="entitySearch" class="form-control search-box" placeholder="🔍 输入实体名称或 ID 过滤 (例如: temp, power, sensor)..." onkeyup="filterEntities()">
          <div class="entity-list" id="entityList">
            {% for ent in all_entities %}
            <label class="entity-item" data-search="{{ ent.friendly_name|lower }} {{ ent.entity_id|lower }}">
              <div class="entity-info">
                <input type="checkbox" name="selected_entities" value="{{ ent.entity_id }}" {% if ent.entity_id in cfg.extra_entities %}checked{% endif %}>
                <div>
                  <div class="entity-name">{{ ent.friendly_name }}</div>
                  <div class="entity-id">{{ ent.entity_id }}</div>
                </div>
              </div>
              <span class="entity-val">{{ ent.state }} {{ ent.unit }}</span>
            </label>
            {% endfor %}
          </div>
        </div>

        <button type="submit" class="btn btn-primary">💾 保存所有配置并立即同步重启网关</button>
      </form>
    </div>
  </div>

  <script>
    function togglePwd() {
      var p = document.getElementById("mqtt_pass");
      p.type = (p.type === "password") ? "text" : "password";
    }
    function filterEntities() {
      var kw = document.getElementById("entitySearch").value.toLowerCase();
      var items = document.querySelectorAll(".entity-item");
      items.forEach(function(item) {
        var text = item.getAttribute("data-search");
        item.style.display = text.indexOf(kw) > -1 ? "flex" : "none";
      });
    }
  </script>
</body>
</html>
"""


@app.route("/")
def index():
    sn = get_or_init_sn(sync_bridge=False)
    cfg = get_effective_settings()
    msg = request.args.get("msg", "")

    raw_states = fetch_ha_states()
    all_entities = []
    for item in raw_states:
        eid = item.get("entity_id", "")
        # 过滤掉纯系统内部辅助实体，重点展示传感器、开关、热水器、数字、气候等常用设备实体
        if eid.split(".")[0] in ("sensor", "water_heater", "switch", "binary_sensor", "number", "select", "climate"):
            attrs = item.get("attributes", {})
            all_entities.append({
                "entity_id": eid,
                "friendly_name": attrs.get("friendly_name", eid),
                "state": item.get("state", ""),
                "unit": attrs.get("unit_of_measurement", ""),
            })
    all_entities.sort(key=lambda x: (x["entity_id"] not in cfg.get("extra_entities", []), x["entity_id"]))

    return render_template_string(
        HTML_PAGE,
        sn=sn,
        cfg=cfg,
        all_entities=all_entities,
        msg=msg,
    )


@app.route("/regenerate", methods=["POST"])
def regenerate():
    new_sn = generate_new_sn()
    apply_sn_and_bridge(new_sn, force_restart_mqtt=True)
    return redirect("./?msg=已随机生成新串码并同步云端与MQTT桥接")


@app.route("/update_sn", methods=["POST"])
def update_sn():
    custom_sn = (request.form.get("custom_sn") or "").strip().upper()
    if custom_sn:
        apply_sn_and_bridge(custom_sn, force_restart_mqtt=True)
    return redirect("./?msg=设备串码已更新并同步至云端与MQTT")


@app.route("/save_config", methods=["POST"])
def save_config():
    mqtt_host = (request.form.get("mqtt_host") or "3.106.110.147:1883").strip()
    mqtt_user = (request.form.get("mqtt_user") or "heater_device").strip()
    mqtt_pass = (request.form.get("mqtt_pass") or "Heater@2026_IoT#88").strip()
    report_interval = max(5, min(300, int(request.form.get("report_interval") or 10)))
    auto_discover = bool(request.form.get("auto_discover_heater"))
    selected_entities = request.form.getlist("selected_entities")

    save_custom_settings({
        "mqtt_host": mqtt_host,
        "mqtt_user": mqtt_user,
        "mqtt_pass": mqtt_pass,
        "report_interval": report_interval,
        "auto_discover_heater": auto_discover,
        "extra_entities": selected_entities,
    })

    sn = get_or_init_sn(sync_bridge=False)
    apply_sn_and_bridge(sn, force_restart_mqtt=True)
    return redirect("./?msg=所有MQTT参数与勾选实体已保存，网关配置已同步生效")


if __name__ == "__main__":
    get_or_init_sn(sync_bridge=True)
    t = threading.Thread(target=telemetry_worker, daemon=True)
    t.start()
    app.run(host="0.0.0.0", port=8099)

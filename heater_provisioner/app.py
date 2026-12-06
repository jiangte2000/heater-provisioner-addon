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

# 热水器专属核心字段定义（标题、配置键名、默认实体ID、单位）
CORE_HEATER_FIELDS = [
    {"key": "switch_entity", "title": "热水器开关状态 (Switch)", "default": "switch.hotwater1", "unit": "", "json_key": "switch_state", "is_float": False},
    {"key": "voltage_entity", "title": "当前电压 (Voltage)", "default": "sensor.hotwater1_voltage", "unit": "V", "json_key": "voltage_v", "is_float": True},
    {"key": "current_entity", "title": "当前电流 (Current)", "default": "sensor.hotwater1_current", "unit": "A", "json_key": "current_a", "is_float": True},
    {"key": "power_entity", "title": "当前功率 (Power)", "default": "sensor.hotwater1_power", "unit": "W", "json_key": "power_w", "is_float": True},
    {"key": "today_kwh_entity", "title": "今日用电量 (Today)", "default": "sensor.hotwater1_energy_today", "unit": "kWh", "json_key": "today_kwh", "is_float": True},
    {"key": "month_kwh_entity", "title": "本月用电量 (Month)", "default": "sensor.hotwater1_energy_month", "unit": "kWh", "json_key": "month_kwh", "is_float": True},
    {"key": "yesterday_kwh_entity", "title": "昨日用电量 (Yesterday)", "default": "sensor.hotwater1_energy_yesterday", "unit": "kWh", "json_key": "yesterday_kwh", "is_float": True},
    {"key": "total_kwh_entity", "title": "历史总用电量 (Total)", "default": "sensor.hotwater1_total_energy", "unit": "kWh", "json_key": "total_kwh", "is_float": True},
]


def get_effective_settings():
    """读取并合并原生配置页与网页可视化保存的配置"""
    settings = {
        "mqtt_host": "3.106.110.147:1883",
        "mqtt_user": "heater_device",
        "mqtt_pass": "Heater@2026_IoT#88",
        "cloud_register_url": "https://120426.top/api/factory/register",
        "report_interval": 10,
        "extra_entities": [],
    }
    for f in CORE_HEATER_FIELDS:
        settings[f["key"]] = f["default"]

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
        options_payload = {
            "mqtt_host": current["mqtt_host"],
            "mqtt_user": current["mqtt_user"],
            "mqtt_pass": current["mqtt_pass"],
            "cloud_register_url": current["cloud_register_url"],
            "report_interval": int(current["report_interval"]),
            "extra_entities": current["extra_entities"],
        }
        for f in CORE_HEATER_FIELDS:
            options_payload[f["key"]] = current[f["key"]]

        try:
            requests.post(
                "http://supervisor/addons/self/options",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={"options": options_payload},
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
    """采集热水器 8 大核心实体 + 自定义扩展实体"""
    cfg = get_effective_settings()
    states = fetch_ha_states()
    if not states:
        return None

    state_map = {item.get("entity_id", ""): item for item in states}
    extra_list = [e.strip() for e in cfg.get("extra_entities", []) if e and e.strip()]

    payload = {
        "sn": sn,
        "timestamp": int(time.time()),
        "entities": {},
    }

    # 1. 采集 8 个热水器核心专属实体（完全对齐原自动化字段格式）
    for f in CORE_HEATER_FIELDS:
        eid = (cfg.get(f["key"]) or "").strip()
        item = state_map.get(eid)
        raw_val = item.get("state") if item else None

        if f["is_float"]:
            try:
                val = float(raw_val)
            except (ValueError, TypeError):
                val = 0.0
        else:
            val = raw_val if raw_val is not None else "unknown"

        payload[f["json_key"]] = val

    # 兼容云端后端的 energy_kwh 默认计费字段
    payload["energy_kwh"] = payload.get("today_kwh", 0.0)

    # 2. 采集额外自定义扩展实体
    for eid in extra_list:
        item = state_map.get(eid)
        if not item:
            continue
        raw_val = item.get("state")
        attrs = item.get("attributes", {})
        unit = attrs.get("unit_of_measurement", "")
        try:
            parsed_val = float(raw_val)
        except (ValueError, TypeError):
            parsed_val = raw_val

        payload["entities"][eid] = {
            "value": parsed_val,
            "unit": unit,
            "friendly_name": attrs.get("friendly_name", eid),
        }
        payload[eid.replace(".", "_")] = parsed_val

    return payload


def publish_telemetry_now(sn, data):
    """立即向云端上报一条遥测数据（同时发往 aws/out/telemetry 与 aws/out/report）"""
    cfg = get_effective_settings()
    msg_str = json.dumps(data, ensure_ascii=False)
    try:
        client = mqtt.Client(client_id="local_heater_gateway")
        client.connect(LOCAL_MQTT_HOST, LOCAL_MQTT_PORT, 60)
        client.publish("aws/out/telemetry", msg_str, qos=1)
        client.publish("aws/out/report", msg_str, qos=1)
        client.disconnect()
    except Exception:
        host_parts = cfg["mqtt_host"].split(":")
        c_host = host_parts[0]
        c_port = int(host_parts[1]) if len(host_parts) > 1 else 1883
        cloud_client = mqtt.Client(client_id=f"{sn}_gw")
        cloud_client.username_pw_set(cfg["mqtt_user"], cfg["mqtt_pass"])
        cloud_client.connect(c_host, c_port, 60)
        cloud_client.publish(f"devices/{sn}/telemetry", msg_str, qos=1)
        cloud_client.publish(f"devices/{sn}/report", msg_str, qos=1)
        cloud_client.disconnect()


def handle_cloud_command(payload_str):
    """接收云端下发的远程控制指令并执行 HA 服务"""
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return
    try:
        cmd = json.loads(payload_str)
    except Exception:
        return

    cfg = get_effective_settings()
    switch_eid = (cfg.get("switch_entity") or "switch.hotwater1").strip()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    # 支持 {"power": "on"/"off"} 或 {"switch": "on"/"off"} 或 {"state": "on"/"off"}
    action_val = str(cmd.get("power") or cmd.get("switch") or cmd.get("state") or "").lower()
    if action_val in ("on", "true", "1", "turn_on"):
        requests.post("http://supervisor/core/api/services/switch/turn_on", headers=headers, json={"entity_id": switch_eid}, timeout=5)
    elif action_val in ("off", "false", "0", "turn_off"):
        requests.post("http://supervisor/core/api/services/switch/turn_off", headers=headers, json={"entity_id": switch_eid}, timeout=5)


def cloud_command_listener():
    """后台监听本地 Mosquitto 桥接下来的云端指令 (aws/in/config)"""
    time.sleep(10)
    while True:
        try:
            sub_client = mqtt.Client(client_id="local_heater_cmd_listener")

            def on_connect(c, userdata, flags, rc):
                c.subscribe("aws/in/config")

            def on_message(c, userdata, msg):
                handle_cloud_command(msg.payload.decode("utf-8", errors="replace"))

            sub_client.on_connect = on_connect
            sub_client.on_message = on_message
            sub_client.connect(LOCAL_MQTT_HOST, LOCAL_MQTT_PORT, 60)
            sub_client.loop_forever()
        except Exception as e:
            print(f"[指令监听重连提醒] {e}")
            time.sleep(5)


def telemetry_worker():
    """周期定时上报 + 开关状态变化瞬间触发上报（100% 替代原 HA 自动化）"""
    time.sleep(8)
    last_switch_state = None
    last_report_time = 0.0

    while True:
        cfg = get_effective_settings()
        interval = max(5, int(cfg.get("report_interval", 10)))
        now = time.time()

        try:
            sn = get_or_init_sn(sync_bridge=False)
            data = collect_heater_telemetry(sn)
            if data:
                curr_switch = data.get("switch_state")
                switch_changed = (last_switch_state is not None and curr_switch != last_switch_state)
                time_due = (now - last_report_time >= interval)

                if switch_changed or time_due:
                    publish_telemetry_now(sn, data)
                    last_switch_state = curr_switch
                    last_report_time = now
        except Exception as e:
            print(f"[遥测上报循环提醒] {e}")

        time.sleep(1)  # 每秒检测一次开关状态变化，实现状态变化即刻上报


HTML_PAGE = """
<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>二维码生成器与热水器网关控制台</title>
  <style>
    * { box-sizing: border-box; }
    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #f0f2f5; margin: 0; padding: 20px; color: #1f2937; }
    .layout { max-width: 1180px; margin: 0 auto; display: grid; grid-template-columns: 360px 1fr; gap: 20px; }
    @media (max-width: 900px) { .layout { grid-template-columns: 1fr; } }
    .card { background: #fff; padding: 22px; border-radius: 12px; box-shadow: 0 1px 4px rgba(0,0,0,0.08); margin-bottom: 20px; }
    .card h3 { margin: 0 0 14px 0; border-bottom: 1px solid #eee; padding-bottom: 10px; font-size: 16px; display: flex; align-items: center; justify-content: space-between; }
    .badge { display: inline-block; background: #e6f4ea; color: #137333; padding: 3px 10px; border-radius: 20px; font-size: 12px; font-weight: 600; }
    .sn-display { font-size: 24px; font-weight: bold; color: #1a73e8; letter-spacing: 2px; margin: 10px 0; padding: 12px; background: #e8f0fe; border-radius: 8px; text-align: center; }
    .qr-box { text-align: center; margin: 14px 0; }
    .form-group { margin-bottom: 12px; }
    .form-group label { display: block; font-size: 12px; font-weight: 600; color: #374151; margin-bottom: 4px; }
    .form-control { width: 100%; padding: 8px 10px; border: 1px solid #d1d5db; border-radius: 6px; font-size: 13px; }
    .btn { display: inline-block; padding: 9px 14px; font-size: 13px; font-weight: 600; border: none; border-radius: 6px; cursor: pointer; text-align: center; }
    .btn-primary { background: #1a73e8; color: #fff; width: 100%; font-size: 15px; padding: 12px; }
    .btn-primary:hover { background: #1557b0; }
    .btn-secondary { background: #f3f4f6; color: #374151; border: 1px solid #d1d5db; }
    .btn-danger { background: #fee2e2; color: #b91c1c; }
    .core-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px; }
    @media (max-width: 650px) { .core-grid { grid-template-columns: 1fr; } }
    .core-item { background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 10px 12px; }
    .core-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; }
    .core-title { font-size: 13px; font-weight: 700; color: #0f172a; }
    .core-live { font-size: 12px; font-weight: 700; color: #059669; background: #d1fae5; padding: 2px 8px; border-radius: 4px; }
    .entity-list { max-height: 220px; overflow-y: auto; border: 1px solid #e5e7eb; border-radius: 8px; padding: 6px; background: #fafafa; }
    .entity-item { display: flex; align-items: center; justify-content: space-between; padding: 6px 8px; border-bottom: 1px solid #eee; background: #fff; margin-bottom: 4px; border-radius: 4px; }
    .notice { background: #eff6ff; color: #1e40af; padding: 10px 14px; border-radius: 8px; font-size: 13px; margin-bottom: 16px; text-align: center; max-width: 1180px; margin-left: auto; margin-right: auto; }
  </style>
</head>
<body>
  {% if msg %}
  <div class="notice">✅ {{ msg }}</div>
  {% endif %}

  <!-- 供浏览器输入框自动补全所有可用实体ID -->
  <datalist id="ha_entities_datalist">
    {% for ent in all_entities %}
    <option value="{{ ent.entity_id }}">{{ ent.friendly_name }} ({{ ent.state }} {{ ent.unit }})</option>
    {% endfor %}
  </datalist>

  <div class="layout">
    <!-- 左侧栏：出厂串码、二维码与基础连接配置 -->
    <div>
      <div class="card">
        <h3>
          <span>🏭 设备串码与二维码</span>
          <span class="badge">● 自动化已接管</span>
        </h3>

        <div class="sn-display">{{ sn }}</div>

        <div class="qr-box">
          <img src="https://api.qrserver.com/v1/create-qr-code/?size=160x160&data=https://120426.top/?sn={{ sn }}" alt="绑定二维码">
          <p style="font-size: 12px; color: #6b7280; margin-top: 6px;">绑定链接：https://120426.top/?sn={{ sn }}</p>
        </div>

        <div style="display:flex; gap:8px; margin-bottom: 14px;">
          <button type="button" onclick="window.print()" class="btn btn-secondary" style="flex:1;">🖨️ 打印贴纸</button>
          <form method="post" action="regenerate" style="flex:1;" onsubmit="return confirm('确定要重新随机生成新串码吗？旧二维码贴纸将失效！');">
            <button type="submit" class="btn btn-danger" style="width:100%;">🔄 随机换新码</button>
          </form>
        </div>

        <form method="post" action="update_sn" style="border-top: 1px dashed #e5e7eb; padding-top: 12px;">
          <div class="form-group" style="margin-bottom:0;">
            <label>✏️ 手动指定/修改设备串码 (SN)</label>
            <div style="display:flex; gap:6px;">
              <input type="text" name="custom_sn" class="form-control" value="{{ sn }}" required>
              <button type="submit" class="btn btn-secondary" style="white-space:nowrap;">应用</button>
            </div>
          </div>
        </form>
      </div>

      <!-- MQTT 账号密码配置卡片 -->
      <div class="card">
        <h3><span>🌐 MQTT 云端网关参数</span></h3>
        <div class="form-group">
          <label>服务器地址 (Host:Port)</label>
          <input type="text" form="mainConfigForm" name="mqtt_host" class="form-control" value="{{ cfg.mqtt_host }}" required>
        </div>
        <div class="form-group">
          <label>MQTT 认证账号</label>
          <input type="text" form="mainConfigForm" name="mqtt_user" class="form-control" value="{{ cfg.mqtt_user }}" required>
        </div>
        <div class="form-group">
          <label>MQTT 认证密码</label>
          <div style="display:flex; gap:6px;">
            <input type="password" form="mainConfigForm" id="mqtt_pass" name="mqtt_pass" class="form-control" value="{{ cfg.mqtt_pass }}" required>
            <button type="button" class="btn btn-secondary" onclick="togglePwd()">👁️</button>
          </div>
        </div>
        <div class="form-group" style="margin-bottom:0;">
          <label>定时上报周期 (秒) + 开关变化瞬间上报</label>
          <input type="number" form="mainConfigForm" name="report_interval" class="form-control" min="5" max="300" value="{{ cfg.report_interval }}" required>
        </div>
      </div>
    </div>

    <!-- 右侧栏：热水器专属实体配置区 + 陆陆续续新增实体区 -->
    <div>
      <form id="mainConfigForm" method="post" action="save_config">
        <!-- 专区 1：热水器核心 8 大实体映射区 -->
        <div class="card">
          <h3>
            <span>🔥 热水器核心监控实体专区 (开关 / 电压 / 电流 / 功率 / 四维电量)</span>
            <span style="font-size:12px; color:#059669;">实时读取中</span>
          </h3>
          <p style="font-size:12px; color:#6b7280; margin-top:-6px; margin-bottom:14px;">
            已内置接管原 HA 自动化上报逻辑（定时上报 + 开关状态变化秒级触发）。点击输入框可从下拉列表选择或自定义输入任意实体 ID：
          </p>

          <div class="core-grid">
            {% for field in core_fields %}
            <div class="core-item">
              <div class="core-header">
                <span class="core-title">{{ field.title }}</span>
                <span class="core-live">{{ field.live_val }} {{ field.unit }}</span>
              </div>
              <input
                type="text"
                name="{{ field.key }}"
                list="ha_entities_datalist"
                class="form-control"
                value="{{ field.current_eid }}"
                placeholder="输入或选择实体 ID"
              >
            </div>
            {% endfor %}
          </div>
        </div>

        <!-- 专区 2：自定义陆续追加新实体区 -->
        <div class="card">
          <h3>
            <span>➕ 自定义陆续扩展实体区 (支持手动输入或勾选)</span>
            <span style="font-size:12px; color:#6b7280;">已选 {{ cfg.extra_entities|length }} 个额外实体</span>
          </h3>

          <div class="form-group">
            <label>手动追加新实体 ID（多个实体请用英文逗号 <code>,</code> 隔开，例如：<code>sensor.water_temp, sensor.flow_rate</code>）</label>
            <input
              type="text"
              name="manual_extra_entities"
              list="ha_entities_datalist"
              class="form-control"
              placeholder="在此输入后续新增的实体 ID..."
            >
          </div>

          <div class="form-group">
            <label>或直接从当前主机所有实体中搜索勾选：</label>
            <input type="text" id="entitySearch" class="form-control" style="margin-bottom:8px;" placeholder="🔍 输入名称或实体 ID 过滤..." onkeyup="filterEntities()">
            <div class="entity-list">
              {% for ent in all_entities %}
              <label class="entity-item" data-search="{{ ent.friendly_name|lower }} {{ ent.entity_id|lower }}">
                <div style="display:flex; align-items:center; gap:8px;">
                  <input type="checkbox" name="selected_entities" value="{{ ent.entity_id }}" {% if ent.entity_id in cfg.extra_entities %}checked{% endif %}>
                  <div>
                    <div style="font-size:13px; font-weight:600;">{{ ent.friendly_name }}</div>
                    <div style="font-size:11px; color:#6b7280; font-family:monospace;">{{ ent.entity_id }}</div>
                  </div>
                </div>
                <span style="font-size:12px; font-weight:600; color:#059669;">{{ ent.state }} {{ ent.unit }}</span>
              </label>
              {% endfor %}
            </div>
          </div>

          <button type="submit" class="btn btn-primary">💾 保存全部热水器实体与网关配置（立即生效）</button>
        </div>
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
      document.querySelectorAll(".entity-item").forEach(function(item) {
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
    state_lookup = {item.get("entity_id", ""): item for item in raw_states}

    # 构建热水器专属 8 大核心实体卡片数据（含实时读数）
    core_fields_view = []
    for f in CORE_HEATER_FIELDS:
        curr_eid = (cfg.get(f["key"]) or f["default"]).strip()
        st_item = state_lookup.get(curr_eid)
        live_val = st_item.get("state") if st_item else "未找到实体"
        core_fields_view.append({
            "key": f["key"],
            "title": f["title"],
            "unit": f["unit"],
            "current_eid": curr_eid,
            "live_val": live_val,
        })

    all_entities = []
    for item in raw_states:
        eid = item.get("entity_id", "")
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
        core_fields=core_fields_view,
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
    updates = {
        "mqtt_host": (request.form.get("mqtt_host") or "3.106.110.147:1883").strip(),
        "mqtt_user": (request.form.get("mqtt_user") or "heater_device").strip(),
        "mqtt_pass": (request.form.get("mqtt_pass") or "Heater@2026_IoT#88").strip(),
        "report_interval": max(5, min(300, int(request.form.get("report_interval") or 10))),
    }

    for f in CORE_HEATER_FIELDS:
        updates[f["key"]] = (request.form.get(f["key"]) or f["default"]).strip()

    # 合并复选框选中的实体 + 手动输入框新填的实体
    selected = set(request.form.getlist("selected_entities"))
    manual_raw = request.form.get("manual_extra_entities") or ""
    for part in manual_raw.split(","):
        cleaned = part.strip()
        if cleaned:
            selected.add(cleaned)

    updates["extra_entities"] = sorted(list(selected))

    save_custom_settings(updates)
    sn = get_or_init_sn(sync_bridge=False)
    apply_sn_and_bridge(sn, force_restart_mqtt=True)

    # 保存后立即推送一次最新全量数据到云端验证
    data = collect_heater_telemetry(sn)
    if data:
        publish_telemetry_now(sn, data)

    return redirect("./?msg=热水器核心实体与MQTT配置已保存并立即推送了一次全量数据")


if __name__ == "__main__":
    get_or_init_sn(sync_bridge=True)
    threading.Thread(target=telemetry_worker, daemon=True).start()
    threading.Thread(target=cloud_command_listener, daemon=True).start()
    app.run(host="0.0.0.0", port=8099)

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
    .badge { display: inline-block; background: #e6f4ea; color: #137333; padding: 3px 10px; border-radius: 20px; font-size: 12px; font-weight: 600

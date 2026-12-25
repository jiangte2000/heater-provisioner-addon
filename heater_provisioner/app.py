import os
import json
import time
import base64
import random
import string
import threading
import math
import re
import tempfile
from urllib.parse import urlsplit
from io import BytesIO
from datetime import datetime, timezone

import requests
import device_security
import qrcode
from flask import Flask, request, jsonify, render_template_string

from adguard_connector import AdGuardConnector, AdGuardError
from network_control import NetworkController, CatalogSender, SnapshotSender

app = Flask(__name__)
adguard = AdGuardConnector()

OPTIONS_FILE = "/data/options.json"
STATE_FILE = "/data/heater_provisioner_state.json"
BRIDGE_DIR = "/share/mosquitto"
BRIDGE_FILE = os.path.join(BRIDGE_DIR, "thingsboard_bridge.conf")

SUPERVISOR_TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
HA_API_URL = "http://supervisor/core/api"
SUPERVISOR_API_URL = "http://supervisor"

DEFAULT_CORE_ENTITIES = {
    "switch": "switch.hotwater1",
    "voltage": "sensor.hotwater1_voltage",
    "current": "sensor.hotwater1_current",
    "power": "sensor.hotwater1_power",
    "today_kwh": "sensor.hotwater1_energy_today",
    "month_kwh": "sensor.hotwater1_energy_month",
    "yesterday_kwh": "sensor.hotwater1_energy_yesterday",
    "total_kwh": "sensor.hotwater1_total_energy",
    "water_temp": "sensor.hotwater1_temperature",
}

state_lock = threading.RLock()
config_lock = threading.Lock()
report_lock = threading.Lock()
control_lock = threading.Lock()
control_listener_ready = False
CONTROL_JOURNAL = "/data/heater_cloud_commands.json"
CONTROL_SENSOR = "sensor.kinetic_wattworth_hourly_temperature"
last_control_ack = None
last_bridge_status = {"ok": False, "message": "尚未检查桥接配置"}
last_reported_switch_state = None
last_report_time = "尚未上报"
last_report_status = "等待首次上报"


def generate_random_sn():
    chars = string.ascii_uppercase + string.digits
    p1 = "".join(random.choices(chars, k=4))
    p2 = "".join(random.choices(chars, k=4))
    return f"HW-{p1}-{p2}"


def load_options():
    if os.path.exists(OPTIONS_FILE):
        try:
            with open(OPTIONS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def load_state():
    with state_lock:
        return _load_state()


def _load_state():
    opts = load_options()
    default_state = {
        "device_sn": opts.get("device_sn", "").strip(),
        "cloud_domain": opts.get("cloud_domain", "https://120426.top").strip().rstrip("/"),
        "mqtt_broker_host": opts.get("mqtt_broker_host", "3.106.110.147").strip(),
        "mqtt_broker_port": int(opts.get("mqtt_broker_port", 1883)),
        "mqtt_username": opts.get("mqtt_username", "heater_device").strip(),
        "mqtt_password": opts.get("mqtt_password", "").strip(),
        "report_interval_sec": int(opts.get("report_interval_sec", 10)),
        "core_entities": dict(DEFAULT_CORE_ENTITIES),
        "custom_entities": [],
    }

    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
                for k, v in saved.items():
                    if k == "core_entities" and isinstance(v, dict):
                        merged_core = dict(DEFAULT_CORE_ENTITIES)
                        merged_core.update(v)
                        default_state["core_entities"] = merged_core
                    elif v is not None:
                        default_state[k] = v
                if "custom_entities" in saved and isinstance(saved["custom_entities"], list):
                    default_state["custom_entities"] = saved["custom_entities"]
        except Exception:
            pass

    if not default_state["device_sn"]:
        default_state["device_sn"] = generate_random_sn()
        save_state(default_state)

    return default_state


def atomic_write(path, content, mode=0o600):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".heater-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp_path, mode)
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def save_state(state_data):
    with state_lock:
        atomic_write(STATE_FILE, json.dumps(state_data, ensure_ascii=False, indent=2, allow_nan=False))


def ha_headers():
    return {
        "Authorization": f"Bearer {SUPERVISOR_TOKEN}",
        "Content-Type": "application/json",
    }


# Keep the original entity mapping for upgrades and rollback.
RETIRED_KEYS = ("voltage", "yesterday_kwh")
ACTIVE_KEYS = tuple(k for k in DEFAULT_CORE_ENTITIES if k not in RETIRED_KEYS)


def retired_ids(core):
    return {mapping.get(k, "") for mapping in (core, DEFAULT_CORE_ENTITIES) for k in RETIRED_KEYS}


def fetch_entity_ids():
    """Only request names for the dropdown, never the full HA state dump."""
    if SUPERVISOR_TOKEN:
        try:
            response = requests.post(
                f"{HA_API_URL}/template", headers=ha_headers(), timeout=5,
                json={"template": "{{ states | map(attribute='entity_id') | list | to_json }}"})
            if response.status_code == 200:
                return sorted(response.json())
        except (requests.RequestException, ValueError, TypeError):
            print("[HA API] 获取实体名称列表失败", flush=True)
    return []


def fetch_ha_states(entity_ids):
    if not SUPERVISOR_TOKEN:
        return None
    # An empty result is valid for network-only hosts. None means HA is unreachable.
    result = {}
    try:
        with requests.Session() as session:
            for eid in dict.fromkeys(entity_ids):
                if not re.fullmatch(r"[a-z0-9_]+\.[a-z0-9_]+", eid or ""):
                    continue
                response = session.get(f"{HA_API_URL}/states/{eid}", headers=ha_headers(), timeout=5)
                if response.status_code == 404:
                    continue
                response.raise_for_status()
                item = response.json()
                if item.get("entity_id") == eid:
                    result[eid] = item
    except (requests.RequestException, ValueError):
        print("[HA API] 获取实体状态失败", flush=True)
        return None
    return result


def measurement_ids(core):
    return [core.get(k, "") for k in ACTIVE_KEYS]


def parse_float(val):
    if val is None:
        return None
    s = str(val).strip()
    if s.lower() in ("unknown", "unavailable", "none", ""):
        return None
    try:
        value = float(s)
        return value if math.isfinite(value) else None
    except ValueError:
        return None


def parse_switch_state(val):
    if val is None:
        return "unknown"
    s = str(val).strip().lower()
    if s in ("on", "true", "1", "heating"):
        return "on"
    if s in ("off", "false", "0", "idle"):
        return "off"
    return s


def supervisor_request(method, path):
    if not SUPERVISOR_TOKEN:
        raise ValueError("缺少 Supervisor 访问权限")
    try:
        response = requests.request(method, SUPERVISOR_API_URL + path, headers=ha_headers(), timeout=20)
        if response.status_code != 200:
            raise ValueError(f"Supervisor 请求失败（HTTP {response.status_code}）")
        try:
            result = response.json()
        except ValueError as exc:
            raise ValueError("Supervisor 返回了无效响应") from exc
        if not isinstance(result, dict):
            raise ValueError("Supervisor 返回了无效响应")
        if result.get("result") != "ok":
            raise ValueError("Supervisor 未确认操作成功，请检查应用日志")
        data = result.get("data", {})
        if not isinstance(data, dict):
            raise ValueError("Supervisor 返回了无效数据")
        return data
    except requests.RequestException as exc:
        raise ValueError("无法连接 Supervisor，请检查服务状态") from exc


def check_bridge_prerequisites():
    info = supervisor_request("GET", "/addons/core_mosquitto/info")
    customize = info.get("options", {}).get("customize", {})
    if customize.get("active") is not True or customize.get("folder") != "mosquitto":
        raise ValueError("请先在 Mosquitto 配置中设置 customize.active: true 和 customize.folder: mosquitto，再保存")
    return info


def validate_config(data, current):
    if not isinstance(data, dict):
        raise ValueError("配置必须是 JSON 对象")
    result = dict(current)
    for name in ("device_sn", "cloud_domain", "mqtt_broker_host", "mqtt_username", "mqtt_password"):
        value = data.get(name, current[name])
        if not isinstance(value, str) or any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError(f"{name} 必须是单行文本")
        result[name] = value if name == "mqtt_password" else value.strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", result["device_sn"]):
        raise ValueError("设备串码须为 1–64 位字母、数字、下划线或短横线")
    domain = urlsplit(result["cloud_domain"])
    if domain.scheme not in ("https", "http") or not domain.hostname or domain.username or domain.password or domain.query or domain.fragment:
        raise ValueError("云端域名必须是有效的 http/https 地址，不能含账号、查询参数或片段")
    result["cloud_domain"] = result["cloud_domain"].rstrip("/")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", result["mqtt_broker_host"]):
        raise ValueError("MQTT 地址须为主机名或 IPv4 地址，不含协议或端口")
    for name, low, high in (("mqtt_broker_port", 1, 65535), ("report_interval_sec", 3, 3600)):
        value = data.get(name, current[name])
        if isinstance(value, bool) or not re.fullmatch(r"[0-9]+", str(value)) or not low <= int(value) <= high:
            raise ValueError(f"{name} 必须是 {low}–{high} 之间的整数")
        result[name] = int(value)
    core = data.get("core_entities", current["core_entities"])
    custom = data.get("custom_entities", current["custom_entities"])
    if not isinstance(core, dict) or set(core) - set(DEFAULT_CORE_ENTITIES) or not isinstance(custom, list):
        raise ValueError("实体配置格式不正确")
    core = {**current["core_entities"], **core}
    def entity(value):
        if not isinstance(value, str) or (value.strip() and not re.fullmatch(r"[a-z0-9_]+\.[a-z0-9_]+", value.strip())):
            raise ValueError("实体 ID 格式不正确")
        return value.strip()
    result["core_entities"] = {key: entity(value) for key, value in core.items()}
    result["custom_entities"] = list(dict.fromkeys(entity(value) for value in custom if value != ""))
    return result


UNIT_FACTORS = {
    "current": {"A": 1, "mA": .001},
    "power": {"W": 1, "kW": 1000},
    "energy": {"kWh": 1, "Wh": .001, "MWh": 1000},
}


def read_values(core, states):
    values, warnings = {}, []
    for key in ACTIVE_KEYS:
        eid = core.get(key, "")
        item = states.get(eid)
        if not eid:
            values[key] = "unknown" if key == "switch" else None
            continue
        if not item:
            warnings.append(f"{key}: 找不到实体 {eid}")
            values[key] = "unknown" if key == "switch" else None
            continue
        if key == "switch":
            values[key] = parse_switch_state(item.get("state"))
            if values[key] not in ("on", "off"):
                warnings.append(f"{key}: 实体状态不可用")
            continue
        value = parse_float(item.get("state"))
        unit = str(item.get("attributes", {}).get("unit_of_measurement", "")).strip()
        if value is None:
            warnings.append(f"{key}: 实体数值不可用")
        elif key == "water_temp":
            if unit in ("°C", "C", "℃"):
                pass
            elif unit in ("°F", "F", "℉"):
                value = (value - 32) * 5 / 9
            elif unit == "K":
                value -= 273.15
            else:
                value = None
                warnings.append(f"{key}: 温度单位缺失或不支持")
        else:
            factor = UNIT_FACTORS["energy" if key.endswith("_kwh") else key].get(unit)
            if factor is None:
                value = None
                warnings.append(f"{key}: 单位缺失或不支持")
            else:
                value *= factor
        values[key] = round(value, 6) if value is not None else None
    return values, warnings


def apply_bridge_and_restart_mosquitto(state_data, force_restart=False):
    state_data, secured = device_security.bridge_state(state_data, atomic_write)
    sn = state_data["device_sn"]
    host = state_data["mqtt_broker_host"]
    port = state_data["mqtt_broker_port"]
    username = state_data["mqtt_username"]
    password = state_data["mqtt_password"]

    check_bridge_prerequisites()
    os.makedirs(BRIDGE_DIR, exist_ok=True)
    conf_lines = [
        "# Auto-generated by Heater Provisioner Add-on v1.9.0",
        "connection aws_emqx_bridge",
        f"address {host}:{port}",
        f"remote_clientid {sn}",
        f"remote_username {username}",
    ]
    if password:
        conf_lines.append(f"remote_password {password}")

    if secured:
        conf_lines.extend([
            "bridge_cafile /etc/ssl/certs/ca-certificates.crt",
            "bridge_insecure false",
            "bridge_tls_version tlsv1.2",
        ])
    conf_lines.extend([
        "bridge_protocol_version mqttv311",
        "cleansession true",
        "notifications false",
        "try_private false",
        "start_type automatic",
        "restart_timeout 5",
        "keepalive_interval 60",
        f"topic aws/out/telemetry out 1 \"\" devices/{sn}/",
        f"topic aws/in/config in 1 \"\" devices/{sn}/",
        "",
    ])

    content = "\n".join(conf_lines)
    if os.path.exists(BRIDGE_FILE):
        with open(BRIDGE_FILE, encoding="utf-8") as stream:
            unchanged = stream.read() == content
    else:
        unchanged = False
    if unchanged and not force_restart:
        return {"ok": True, "message": "桥接文件未变更；未重启 Mosquitto。云端接收尚未确认。"}
    atomic_write(BRIDGE_FILE, content, mode=0o600 if secured else 0o644)

    supervisor_request("POST", "/addons/core_mosquitto/restart")
    return {"ok": True, "message": "桥接文件已写入，Mosquitto 已接受重启请求；云端接收尚未确认。"}


def network_timezone():
    response = requests.get(f"{HA_API_URL}/config", headers=ha_headers(), timeout=6)
    if response.status_code != 200:
        raise ValueError("无法读取HA家庭时区")
    zone = response.json().get("time_zone")
    if not zone:
        raise ValueError("HA未提供家庭时区")
    return zone


network_control = NetworkController(adguard, atomic_write, network_timezone)
catalog_sender = CatalogSender()
program_sender = SnapshotSender("program")
rules_sender = SnapshotSender("rules")


def publish_local_mqtt(topic, payload_dict):
    if not SUPERVISOR_TOKEN:
        return False, "缺少 SUPERVISOR_TOKEN"
    try:
        body = {
            "topic": topic,
            "payload": json.dumps(payload_dict, ensure_ascii=False),
            "qos": 1,
            "retain": False,
        }
        r = requests.post(
            f"{HA_API_URL}/services/mqtt/publish",
            headers=ha_headers(),
            json=body,
            timeout=6,
        )
        if r.status_code in (200, 201):
            return True, "OK"
        return False, f"HTTP {r.status_code}: {r.text[:120]}"
    except Exception as e:
        return False, str(e)


def cloud_control_state(states, state_data):
    sensor=states.get(CONTROL_SENSOR) or {}
    attributes=sensor.get("attributes") or {}
    configured=state_data.get("core_entities",{}).get("switch","")
    matches=bool(configured and attributes.get("switch_entity")==configured)
    supported=bool(control_listener_ready and attributes.get("protocol")==1 and attributes.get("available") and matches)
    reason=str(attributes.get("reason") or "")[:180] if supported else "请更新二维码生成器及HA模式控制模块" if not attributes else "模式控制连接尚未就绪" if not control_listener_ready else "控制实体与HA热水器设置不一致" if not matches else "HA模式控制暂不可用"
    return {"protocol":1,"available":supported,"mode":attributes.get("mode"),
            "revision":attributes.get("revision"),"managed":attributes.get("managed",False),
            "program":attributes.get("program"),"time_zone":attributes.get("time_zone"),
            "current_temperature":attributes.get("current_temperature"),"reason":reason,
            "command":last_control_ack}


def ha_ws_call(message):
    import websocket
    connection=websocket.create_connection("ws://supervisor/core/websocket",timeout=22,enable_multithread=True)
    try:
        if json.loads(connection.recv()).get("type")!="auth_required":raise ValueError("HA认证握手未就绪")
        connection.send(json.dumps({"type":"auth","access_token":SUPERVISOR_TOKEN}))
        if json.loads(connection.recv()).get("type")!="auth_ok":raise ValueError("HA认证未通过")
        connection.send(json.dumps({"id":1,**message},ensure_ascii=False))
        while True:
            response=json.loads(connection.recv())
            if response.get("id")==1 and response.get("type")=="result":
                if not response.get("success"):raise ValueError((response.get("error") or {}).get("message","HA未确认控制设置"))
                return response.get("result")
    finally:connection.close()


def process_cloud_command(payload, retained=False):
    global last_control_ack
    if retained:return
    if not isinstance(payload,dict):return
    state_data=load_state()
    for sender in (catalog_sender, program_sender, rules_sender):
        if payload.get("action") in (sender.field + "_saved", sender.field + "_missing"):
            sender.receive(state_data["device_sn"], payload)
            return
    if network_control.command(payload, state_data["device_sn"], retained):
        collect_and_report(reason="network_ack")
        return
    if payload.get("sn")!=state_data["device_sn"] or payload.get("action")!="set_control":return
    command_id=payload.get("command_id","")
    if not re.fullmatch(r"[a-f0-9-]{36}",command_id):return
    now=time.time()
    issued,expires=payload.get("issued_at"),payload.get("expires_at")
    if not isinstance(issued,(int,float)) or not isinstance(expires,(int,float)) or not issued-5<=now<=expires or not 0<expires-issued<=90:return
    with control_lock:
        try:
            try:
                with open(CONTROL_JOURNAL,encoding="utf-8") as stream:journal=json.load(stream)
            except FileNotFoundError:journal=[]
            if not isinstance(journal,list):raise ValueError("控制记录损坏，未执行指令")
            previous=next((item for item in journal if item.get('id')==command_id),None)
            if previous:
                last_control_ack=previous if previous.get('status') in ('applied','failed') else {**previous,'status':'failed','message':'上次操作未确认，请重新读取'}
            else:
                mode=payload.get('mode');program=payload.get('program');revision=payload.get('revision')
                if mode not in (None,'smart','always_on') or type(revision) is not int or (mode is None and program is None):raise ValueError("模式指令格式不正确")
                states=fetch_ha_states([CONTROL_SENSOR]) or {}
                info=cloud_control_state(states,state_data)
                if not info['available']:raise ValueError(info['reason'])
                entry={'id':command_id,'status':'processing','message':'主机正在保存设置'}
                journal=journal[-63:]+[entry]
                atomic_write(CONTROL_JOURNAL,json.dumps(journal,ensure_ascii=False))
                body={'type':'kinetic_dashboard/hot_water/cloud_control/save','revision':revision,
                      'expected_switch':state_data['core_entities']['switch']}
                if mode is not None:body['mode']=mode
                if program is not None:body['program']=program
                result=ha_ws_call(body)
                if not isinstance(result,dict) or (mode is not None and not result.get('managed')) or result.get('revision')!=revision+1 or (mode is not None and result.get('mode')!=mode):raise ValueError('主机未确认请求的设置')
                entry.update(status='applied',message='主机已确认设置')
                atomic_write(CONTROL_JOURNAL,json.dumps(journal,ensure_ascii=False))
                last_control_ack=dict(entry)
        except Exception as exc:
            last_control_ack={'id':command_id,'status':'failed','message':str(exc)[:180]}
            try:
                remaining=[item for item in journal if item.get('id')!=command_id] if 'journal' in locals() and isinstance(journal,list) else []
                atomic_write(CONTROL_JOURNAL,json.dumps(remaining[-63:]+[last_control_ack],ensure_ascii=False))
            except OSError:pass
    collect_and_report(reason='control_ack')


def cloud_command_worker():
    global control_listener_ready
    import websocket
    while True:
        connection=None
        try:
            connection=websocket.create_connection("ws://supervisor/core/websocket",timeout=20,enable_multithread=True)
            if json.loads(connection.recv()).get('type')!='auth_required':raise ValueError('HA握手未就绪')
            connection.send(json.dumps({'type':'auth','access_token':SUPERVISOR_TOKEN}))
            if json.loads(connection.recv()).get('type')!='auth_ok':raise ValueError('HA认证未通过')
            connection.send(json.dumps({'id':1,'type':'mqtt/subscribe','topic':'aws/in/config','qos':1}))
            while True:
                try:response=json.loads(connection.recv())
                except websocket.WebSocketTimeoutException:
                    connection.ping();continue
                if response.get('id')!=1:continue
                if response.get('type')=='result':
                    if not response.get('success'):raise ValueError('MQTT控制订阅未确认')
                    control_listener_ready=True
                    collect_and_report(reason='control_ready')
                elif response.get('type')=='event':
                    event=response.get('event') or {}
                    if event.get('topic')=='aws/in/config':
                        try:payload=json.loads(event.get('payload',''))
                        except (ValueError,TypeError):continue
                        process_cloud_command(payload,bool(event.get('retain')))
        except Exception as exc:
            print('[Cloud control] Reconnecting:',type(exc).__name__,flush=True)
        finally:
            control_listener_ready=False
            if connection:
                try:connection.close()
                except Exception:pass
        time.sleep(5)


def collect_and_report(reason="periodic"):
    with report_lock:
        return _collect_and_report(reason)


def _collect_and_report(reason="periodic"):
    global last_reported_switch_state, last_report_time, last_report_status

    if not last_bridge_status["ok"]:
        last_report_status = "未上报：" + last_bridge_status["message"]
        return
    state_data = load_state()
    sn = state_data["device_sn"]
    core = state_data.get("core_entities", DEFAULT_CORE_ENTITIES)
    excluded = retired_ids(core)
    custom_list = [eid.strip() for eid in state_data.get("custom_entities", [])
                   if eid.strip() not in excluded]

    states_map = fetch_ha_states([CONTROL_SENSOR, *measurement_ids(core), *custom_list])
    if states_map is None:
        last_report_status = "无法连接 HA API 获取实体状态"
        return

    values, warnings = read_values(core, states_map)
    # Without the command subscription a cache-miss request cannot reach us.
    # Send complete state until the same connection can accept receipts again.
    reconnect = not control_listener_ready or reason in ("control_ready", "config_saved")
    network_state = catalog_sender.prepare(sn, network_control.public_state(), reconnect)
    # Include the full affected setting on direct command responses, even if unchanged.
    network_state = rules_sender.prepare(sn, network_state, reconnect or reason == "network_ack")
    heater_state = program_sender.prepare(sn, cloud_control_state(states_map, state_data),
                                          reconnect or reason == "control_ack")
    if not control_listener_ready:
        network_state.update(available=False, reason="本地控制订阅尚未就绪")
    sw_state = values["switch"]
    payload = {
        "sn": sn, "reason": reason,
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "switch_state": sw_state,
        "current_a": values["current"], "power_w": values["power"],
        **{key: values[key] for key in ("today_kwh", "month_kwh", "total_kwh")},
        "water_temp_c": values["water_temp"], "entities": {}, "warnings": warnings,
        "cloud_control": heater_state,
        "network_control": network_state,
    }

    for eid in custom_list:
        eid = eid.strip()
        if eid and eid in states_map:
            item = states_map[eid]
            payload["entities"][eid] = {
                "state": item.get("state"),
                "unit": item.get("attributes", {}).get("unit_of_measurement", ""),
                "name": item.get("attributes", {}).get("friendly_name", eid),
            }

    cameras = read_cameras(sn)
    if cameras:
        rev = cameras.get("rev")
        payload["camera_rev"] = rev
        if reconnect or camera_sent.get("rev") != rev or time.monotonic() >= camera_sent.get("next", 0):
            payload["camera_list"] = cameras["items"]
    ok, msg = publish_local_mqtt("aws/out/telemetry", payload)
    if ok and "camera_list" in payload:
        camera_sent.update(rev=rev, next=time.monotonic()+300)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if ok:
        last_reported_switch_state = sw_state
        last_report_time = now_str
        last_report_status = f"已提交本地 MQTT ({reason})；云端接收未确认"
        if warnings:
            last_report_status += f"；{len(warnings)} 项传感器异常"
    else:
        last_report_status = f"失败: {msg}"


def telemetry_worker():
    global last_reported_switch_state
    time.sleep(3)
    while True:
        try:
            state_data = load_state()
            interval = max(3, int(state_data.get("report_interval_sec", 10)))
            collect_and_report(reason="periodic")

            # 在周期等待期间每 1 秒轮询一次开关状态，实现开关变化秒级上报
            core = state_data.get("core_entities", DEFAULT_CORE_ENTITIES)
            sw_eid = core.get("switch", "").strip()
            for _ in range(interval):
                time.sleep(1)
                if sw_eid:
                    states_map = fetch_ha_states([sw_eid])
                    if states_map and sw_eid in states_map:
                        curr_sw = parse_switch_state(states_map[sw_eid].get("state"))
                        if (
                            last_reported_switch_state is not None
                            and curr_sw != "unknown"
                            and curr_sw != last_reported_switch_state
                        ):
                            print(
                                f"[Event] 检测到开关状态变化 {last_reported_switch_state} -> {curr_sw}，立即触发秒级上报",
                                flush=True,
                            )
                            collect_and_report(reason="switch_change")
                            break
        except Exception as e:
            print(f"[Worker] 遥测线程异常: {e}", flush=True)
            time.sleep(5)


def make_qr_base64(url_text):
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=2,
    )
    qr.add_data(url_text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0f172a", back_color="#ffffff")
    buf = BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("utf-8")


HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>热水器物联网网关 & 二维码生成器 v1.10.7</title>
<style>
  * { box-sizing: border-box; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif;
    background: #f1f5f9;
    color: #1e293b;
    margin: 0;
    padding: 20px;
  }
  .container { max-width: 980px; margin: 0 auto; }
  .card {
    background: #ffffff;
    border-radius: 14px;
    padding: 22px 26px;
    margin-bottom: 20px;
    box-shadow: 0 2px 10px rgba(15, 23, 42, 0.05);
    border: 1px solid #e2e8f0;
  }
  .header-row {
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 12px;
    border-bottom: 1px solid #f1f5f9;
    padding-bottom: 14px;
    margin-bottom: 16px;
  }
  .title { font-size: 18px; font-weight: 700; color: #0f172a; display: flex; align-items: center; gap: 8px; }
  .status-pill {
    font-size: 13px;
    font-weight: 600;
    color: #059669;
    background: #ecfdf5;
    padding: 4px 12px;
    border-radius: 999px;
    border: 1px solid #a7f3d0;
  }
  .qr-grid {
    display: grid;
    grid-template-columns: 220px 1fr;
    gap: 24px;
    align-items: center;
  }
  @media (max-width: 680px) { .qr-grid { grid-template-columns: 1fr; } .sn-row input { flex-basis: 100% !important; min-width: 0; } }
  .qr-box {
    text-align: center;
    background: #f8fafc;
    border: 1px dashed #cbd5e1;
    border-radius: 12px;
    padding: 14px;
  }
  .qr-box img { width: 180px; height: 180px; display: block; margin: 0 auto; }
  .sn-row { display: flex; gap: 10px; flex-wrap: wrap; margin: 10px 0 14px; }
  input[type="text"], input[type="number"], input[type="password"] {
    width: 100%;
    padding: 10px 12px;
    border: 1px solid #cbd5e1;
    border-radius: 8px;
    font-size: 14px;
    color: #0f172a;
    background: #fff;
    transition: border-color .15s;
  }
  input:focus { outline: none; border-color: #2563eb; box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.12); }
  .btn {
    border: none;
    border-radius: 8px;
    padding: 10px 16px;
    font-size: 14px;
    font-weight: 600;
    cursor: pointer;
    transition: opacity .15s, transform .05s;
    white-space: nowrap;
  }
  .btn:active { transform: scale(0.98); }
  .btn-primary { background: #2563eb; color: #fff; }
  .btn-secondary { background: #e2e8f0; color: #1e293b; }
  .btn-success { white-space: normal; overflow-wrap: anywhere; background: #059669; color: #fff; width: 100%; padding: 13px; font-size: 15px; }
  .entity-advanced { margin-top: 14px; border-top: 1px solid #e2e8f0; }
  .entity-advanced > summary { padding: 14px 0 4px; color: #1e40af; font-size: 14px; font-weight: 600; cursor: pointer; }
  .entity-advanced[open] > summary { margin-bottom: 10px; }
  .entity-grid {
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    gap: 14px;
  }
  @media (max-width: 680px) { .entity-grid { grid-template-columns: 1fr; } }
  .entity-item {
    background: #f8fafc;
    border: 1px solid #e2e8f0;
    border-radius: 10px;
    padding: 12px 14px;
  }
  .entity-item-head {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 8px;
    font-size: 13.5px;
    font-weight: 600;
    color: #334155;
  }
  .live-badge {
    font-size: 12.5px;
    font-weight: 700;
    color: #059669;
    background: #d1fae5;
    padding: 2px 9px;
    border-radius: 6px;
  }
  .form-grid {
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    gap: 14px;
  }
  @media (max-width: 680px) { .form-grid { grid-template-columns: 1fr; } }
  label { display: block; font-size: 13px; font-weight: 600; color: #475569; margin-bottom: 6px; }
  .hint { font-size: 13px; color: #64748b; margin-bottom: 14px; }
  .toast {
    position: fixed;
    top: 20px;
    right: 20px;
    background: #0f172a;
    color: #fff;
    padding: 12px 18px;
    border-radius: 10px;
    font-size: 14px;
    display: none;
    z-index: 9999;
    box-shadow: 0 8px 24px rgba(0,0,0,0.2);
  }
</style>
</head>
<body>
<div class="toast" id="toast"></div>
<div class="container">

  <!-- 1. 出厂设备串码与绑定二维码 -->
  <div class="card">
    <div class="header-row">
      <div class="title">📱 出厂设备串码 (SN) 与客户绑定二维码</div>
      <div class="status-pill" id="reportStatusPill">状态: {{ last_report_status }} ({{ last_report_time }})</div>
    </div>
    <p id="bridgeStatus" class="hint" role="status">桥接状态待检查；本地提交不代表云端已收到。</p>
    <div class="qr-grid">
      <div class="qr-box">
        <img id="qrImg" src="data:image/png;base64,{{ qr_b64 }}" alt="绑定二维码" />
        <div style="margin-top:8px;font-size:12px;color:#64748b;">客户微信/手机扫码直接绑定</div>
      </div>
      <div>
        <label>当前网关绑定编号 (Remote Client ID / SN，非硬件序列号)</label>
        <div class="sn-row">
          <input type="text" id="deviceSn" value="{{ state.device_sn }}" {% if identity_locked %}readonly aria-readonly="true"{% endif %} style="flex:1;font-weight:700;letter-spacing:0.5px;" />
          {% if not identity_locked %}
          <button class="btn btn-secondary" type="button" onclick="regenSn()">🎲 随机换新码</button>
          <button class="btn btn-primary" type="button" onclick="saveAllConfig()">应用串码</button>
          {% else %}
          <span role="status" style="padding:10px 14px;color:#047857;background:#ecfdf5;border-radius:10px;white-space:nowrap;">已激活 · 串码已锁定</span>
          {% endif %}
        </div>
        <div class="hint" style="margin-bottom:8px;">
          {% if not bind_url %}<span>安全绑定二维码暂不可用，请检查云端连接或联系管理员配置设备凭据。</span>{% endif %}
          绑定链接：<a id="bindUrlText" href="{{ bind_url }}" target="_blank" style="color:#2563eb;word-break:break-all;">{{ bind_url }}</a>
        </div>
        <div class="hint" style="margin-bottom:0;">
          {% if identity_locked %}
          设备串码已固定，刷新和重启不会改变。下方传感器等设置仍可正常保存。
          {% else %}
          修改串码或下方 MQTT 参数并保存后，将自动同步写入 <code>/share/mosquitto/thingsboard_bridge.conf</code> 并重启本地 Mosquitto 桥接服务。
          {% endif %}
        </div>
      </div>
    </div>
  </div>

  <!-- 2. 热水器核心监控实体专区（9 项核心传感器 + 水温） -->
  <div class="card">
    <div class="header-row">
      <div class="title">🔥 热水器核心实体配置</div>
      <div class="status-pill">实时读取中</div>
    </div>
    <div class="hint" id="sensorWarnings" role="status"></div>
    <div class="hint">本工具独立上报，不会自动停用原 HA 自动化；请避免重复上报。（定时上报 + 开关状态变化轮询触发）。点击输入框可从下拉列表选择或自定义输入任意实体 ID：</div>

    <datalist id="haEntitiesList">
      {% for eid in all_entity_ids %}
      <option value="{{ eid }}"></option>
      {% endfor %}
    </datalist>

    <div class="entity-grid">
      <div class="entity-item">
        <div class="entity-item-head">
          <span>热水器开关状态 (Switch)</span>
          <span class="live-badge" id="val_switch">--</span>
        </div>
        <input type="text" id="ent_switch" list="haEntitiesList" value="{{ state.core_entities.switch }}" placeholder="例如: switch.hotwater1" />
      </div>

      <div class="entity-item">
        <div class="entity-item-head">
          <span>当前功率 (Power)</span>
          <span class="live-badge" id="val_power">-- W</span>
        </div>
        <input type="text" id="ent_power" list="haEntitiesList" value="{{ state.core_entities.power }}" placeholder="例如: sensor.hotwater1_power" />
      </div>

      <div class="entity-item">
        <div class="entity-item-head">
          <span>当前电流 (Current)</span>
          <span class="live-badge" id="val_current">-- A</span>
        </div>
        <input type="text" id="ent_current" list="haEntitiesList" value="{{ state.core_entities.current }}" placeholder="例如: sensor.hotwater1_current" />
      </div>

      <div class="entity-item">
        <div class="entity-item-head">
          <span>今日用电量 (Today)</span>
          <span class="live-badge" id="val_today_kwh">-- kWh</span>
        </div>
        <input type="text" id="ent_today_kwh" list="haEntitiesList" value="{{ state.core_entities.today_kwh }}" placeholder="例如: sensor.hotwater1_energy_today" />
      </div>

      <div class="entity-item" style="grid-column: 1 / -1;">
        <div class="entity-item-head">
          <span>🌡️ 当前水温 (Water Temperature)</span>
          <span class="live-badge" id="val_water_temp">-- °C</span>
        </div>
        <input type="text" id="ent_water_temp" list="haEntitiesList" value="{{ state.core_entities.water_temp }}" placeholder="请填入温度传感器实体 ID，例如: sensor.hotwater1_temperature" />
      </div>
    </div>
    <details class="entity-advanced">
      <summary>高级配置（2 项采集，2 项已停采）</summary>
      <div class="entity-grid">
        <div class="entity-item">
          <div class="entity-item-head">
            <span>本月用电量 (Month)</span>
            <span class="live-badge" id="val_month_kwh">-- kWh</span>
          </div>
          <input type="text" id="ent_month_kwh" list="haEntitiesList" value="{{ state.core_entities.month_kwh }}" placeholder="例如: sensor.hotwater1_energy_month" />
        </div>

        <div class="entity-item">
          <div class="entity-item-head">
            <span>历史总用电量 (Total)</span>
            <span class="live-badge" id="val_total_kwh">-- kWh</span>
          </div>
          <input type="text" id="ent_total_kwh" list="haEntitiesList" value="{{ state.core_entities.total_kwh }}" placeholder="例如: sensor.hotwater1_total_energy" />
        </div>

        <div class="entity-item">
          <div class="entity-item-head">
            <span>当前电压 (Voltage)</span>
            <span class="live-badge">已停采</span>
          </div>
          <input type="text" id="ent_voltage" readonly value="{{ state.core_entities.voltage }}" placeholder="例如: sensor.hotwater1_voltage" />
        </div>

        <div class="entity-item">
          <div class="entity-item-head">
            <span>昨日用电量 (Yesterday)</span>
            <span class="live-badge">已停采</span>
          </div>
          <input type="text" id="ent_yesterday_kwh" readonly value="{{ state.core_entities.yesterday_kwh }}" placeholder="例如: sensor.hotwater1_energy_yesterday" />
        </div>
      </div>
    </details>
  </div>

  <section class="card" id="security-config">
    <style>
      #security-config .header-row{flex-wrap:wrap;gap:8px}
      #security-config .title{margin:0}
      #cam-count{font-size:13px;color:#047857;background:#ecfdf5;border:1px solid #a7f3d0;border-radius:25px;padding:5px 12px}
      #cam-list>div{display:grid;grid-template-columns:1.6fr 1fr auto;gap:12px;align-items:end;padding:14px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:12px;margin-bottom:10px}
      #cam-list label{min-width:0;margin:0}
      #cam-list select,#cam-list input{display:block;margin:7px 0 0;width:100%;height:42px;box-sizing:border-box;border:1px solid #cbd5e1;border-radius:8px;padding:0 9px;background:white;font-size:14px}
      #cam-list button{color:#b42318;background:transparent;height:42px}
      #security-config .actions{display:flex;gap:12px;margin-top:14px;flex-wrap:wrap}
      #security-config .actions .btn-success{flex:1;width:auto}
      #cam-feedback:empty{display:none}
      @media(max-width:630px){ #cam-list>div{grid-template-columns:1fr auto}#cam-list label:first-child{grid-column:1/-1}}
    </style>
    <div class="header-row"><div class="title">Security · 摄像头配置</div><span id="cam-count"></span></div>
    <p class="hint">最多选择 6 台 Home Assistant 摄像头，按列表顺序显示在 WattWorth。录像回放沿用已有的 Kinetic 映射。</p>
    <div id="cam-list"></div>
    <div class="hint" id="cam-empty"></div>
    <div class="actions"><button type="button" id="cam-add" class="btn btn-secondary">＋ 添加摄像头</button>
    <button type="button" id="cam-save" class="btn btn-success">保存摄像头配置</button></div>
    <p id="cam-feedback" role="status"></p>
    <script>
    (()=>{
      const get=id=>document.getElementById('cam-'+id),list=get('list'),feedback=get('feedback')
      const available={{ camera_choices|tojson }}
      let saved={{ camera_config|tojson }}
      function update(){
        const selects=[...list.querySelectorAll('select')],ids=selects.map(e=>e.value).filter(Boolean)
        for(const s of selects)for(const o of s.options)o.disabled=!!o.value&&s.value!==o.value&&ids.includes(o.value)
        get('count').textContent=saved===null&&!selects.length?'沿用现有配置':'已选 '+ids.length+' 台'
        get('empty').textContent=selects.length?'':saved===null?'首次保存将替换原有摄像头列表。请添加所有需要保留的摄像头。':'列表为空，保存后 Security 不显示任何摄像头。'
        get('add').disabled=selects.length>=Math.min(6,available.length)
        get('save').disabled=selects.length!==ids.length
        feedback.textContent=available.length?'':'未读取到摄像头实体，请检查 HA 连接后刷新。'
      }
      function add(c={}){
        const row=document.createElement('div')
        row.innerHTML='<label>摄像头实体<select required></select></label><label>显示名称<input type="text" maxlength="40" placeholder="默认使用实体名称"></label><button type="button" class="btn">移除</button>'
        const s=row.querySelector('select'),input=row.querySelector('input')
        s.add(new Option('请选择摄像头',''))
        for(const id of available)s.add(new Option(id,id))
        if(c.id&&!available.includes(c.id))s.add(new Option(c.id+'（未找到）',c.id))
        s.value=c.id||'';input.value=c.name||''
        s.onchange=update;input.oninput=update
        row.querySelector('button').onclick=()=>{row.remove();update()}
        list.append(row);update()
      }
      get('add').onclick=()=>add()
      get('save').onclick=async()=>{
        const cameras=[...list.children].map(r=>({id:r.querySelector('select').value,name:r.querySelector('input').value.trim()}))
        if(!cameras.length&&!confirm('清空 WattWorth 摄像头列表？HA 摄像头和录像会保留。'))return
        const controls=[...get('list').querySelectorAll('select,input,button'),get('add'),get('save')]
        controls.forEach(b=>b.disabled=true)
        let message,ok=false
        try{
          const r=await fetch('api/cameras',{method:'POST',headers:{'Content-Type':'application/json','X-WattWorth-Local':'1'},body:JSON.stringify({cameras})})
          const result=await r.json()
          if(!r.ok||!result.ok)throw Error(result.error||'未保存')
          saved=cameras;ok=true;message='已保存 '+cameras.length+' 台，将随下一次正常上报同步。'
        }catch(e){message=e.message}
        finally{controls.forEach(b=>b.disabled=false);update();feedback.style.color=ok?'#047857':'#b42318';feedback.textContent=message}
      }
      ;(saved||[]).forEach(add);update()
    })()
    </script>
  </section>


  <div class="card">
    <div class="title">家庭网络防护 · AdGuard Home 连接</div>
    <p>先读取真实状态和网站目录。保存连接本身不改变规则。连接成功后，云端可下发安全开关和网站时段设置。</p>
    <div class="form-grid">
      <div><label for="adguardUrl">管理地址</label><input id="adguardUrl" type="url" placeholder="http://192.168.1.100:3000" value="{{ adguard_config.url }}" /></div>
      <div><label for="adguardUsername">AdGuard 管理账号</label><input id="adguardUsername" autocomplete="username" value="{{ adguard_config.username }}" /></div>
      <div><label for="adguardPassword">AdGuard 管理密码</label><input id="adguardPassword" type="password" autocomplete="off" placeholder="{{ '已保存；留空保留' if adguard_config.password_saved else '请输入密码' }}" /></div>
    </div>
    <p>密码仅存于此小主机，不会上报云端。更换地址或账号时需重新输入密码。</p>
    <button type="button" class="btn" onclick="connectAdguard(false)">测试连接</button>
    <button type="button" class="btn btn-success" onclick="connectAdguard(true)">验证并保存连接</button>
    <p id="adguardResult" role="status"></p>
    <details><summary>网站屏蔽诊断</summary>
      <p>先用目标设备访问网站，再检查。仅在本页核对最近 150 条服务拦截记录中 15 分钟内的命中。指定设备按 IP 精确匹配，路由器转发可能无法归属。DNS 命中不保证整个 App 无法访问。</p>
      <button type="button" class="btn" onclick="checkNetwork(this)">检查执行与拦截</button>
      <div role="status" id="networkCheck" style="white-space:pre-line;line-height:1.8;overflow-wrap:anywhere"></div>
    </details>
  </div>
  <!-- 3. 附加自定义实体与云端 MQTT 桥接配置 -->
  <div class="card">
    <div class="header-row">
      <div class="title">⚙️ 云端 AWS MQTT 桥接与附加自定义实体</div>
    </div>

    <div style="margin-bottom:16px;">
      <label>附加自定义上报实体（多个实体用英文逗号分隔，选填）</label>
      <input type="text" id="customEntities" value="{{ ', '.join(state.custom_entities) }}" placeholder="例如: sensor.water_pressure, binary_sensor.leak_detector" />
    </div>

    <div class="form-grid">
      <div>
        <label>云端平台域名 (Cloud Domain)</label>
        <input type="text" id="cloudDomain" value="{{ state.cloud_domain }}" />
      </div>
      <div>
        <label>定时上报周期 (秒)</label>
        <input type="number" id="reportInterval" min="3" max="3600" value="{{ state.report_interval_sec }}" />
      </div>
      <div>
        <label>AWS EMQX 服务器地址 (Broker Host)</label>
        <input type="text" id="mqttHost" value="{{ state.mqtt_broker_host }}" />
      </div>
      <div>
        <label>AWS EMQX 端口 (Broker Port)</label>
        <input type="number" id="mqttPort" value="{{ state.mqtt_broker_port }}" />
      </div>
      <div>
        <label>MQTT 认证账号 (Remote Username)</label>
        <input type="text" id="mqttUser" value="{{ state.mqtt_username }}" />
      </div>
      <div>
        <label>MQTT 认证密码 (Remote Password)</label>
        <input type="password" id="mqttPass" value="{{ state.mqtt_password }}" placeholder="若未设置认证密码可留空" />
      </div>
    </div>

    <div style="margin-top:20px;">
      <button class="btn btn-success" type="button" onclick="saveAllConfig()">💾 保存全部热水器实体与网关配置（同步重启桥接）</button>
    </div>
  </div>

</div>

<script>
function showToast(msg) {
  const el = document.getElementById('toast');
  el.innerText = msg;
  el.style.display = 'block';
  setTimeout(() => { el.style.display = 'none'; }, 3500);
}

async function checkNetwork(button) {
  const box=document.getElementById('networkCheck');
  button.disabled=true;
  box.textContent='正在核对 AdGuard…';
  try {
    const res=await fetch('api/adguard/diagnostics',{method:'POST',headers:{'Content-Type':'application/json','X-WattWorth-Local':'1'},body:'{}'});
    if (!res.ok) throw Error();
    const data=await res.json();
    const rows=data.rows.map(r=>{
      const plan=r.planned===null?'AdGuard 原有规则':r.planned?'计划屏蔽':'时段外';
      const actual=r.actual===null?'回读未确认':r.actual?'列表已包含':'列表未包含';
      const alert=r.unexpected_global?' · 同时存在全局屏蔽':r.actual!==null&&r.planned!==null&&r.actual!==r.planned?' · 与计划不一致':'';
      return r.service+' · '+r.target+'\\n'+plan+' · '+actual+alert+' · '+(!data.log_ok?'日志不可用':r.hit?'最近拦截 '+r.hit:'样本中未见匹配');
    });
    const protection=data.protection===null?'防护状态未确认':data.protection?'总防护与过滤已开启':'总防护或过滤已关闭，规则可能不生效';
    box.textContent=data.checked+' · '+protection+'\\n'+(rows.join('\\n\\n')||'暂无启用的服务规则');
  } catch { box.textContent='暂时无法核对，请检查本机连接并重试。'; }
  finally { button.disabled=false; }
}
async function connectAdguard(save) {
  const buttons=[...document.querySelectorAll('button:not(#security-config button)')];
  buttons.forEach(b=>b.disabled=true);
  const result=document.getElementById('adguardResult');result.textContent='正在验证连接…';
  try {
    const response=await fetch('api/adguard/'+(save?'save':'test'),{method:'POST',headers:{'Content-Type':'application/json','X-WattWorth-Local':'1'},body:JSON.stringify({url:document.getElementById('adguardUrl').value.trim(),username:document.getElementById('adguardUsername').value.trim(),password:document.getElementById('adguardPassword').value})});
    const data=await response.json();
    if(!response.ok||!data.ok)throw Error(data.error||'连接未成功');
    const queries=data.status.stats.num_dns_queries;
    result.textContent=(save?'连接已验证并保存':'连接测试成功')+' · '+data.status.version+' · '+data.status.services.length+' 个网站服务 · 统计周期内 DNS 查询 '+(queries??'—')+' 次。连接已就绪；云端将在下一次上报后读取真实状态。';
    if(save){document.getElementById('adguardPassword').value='';document.getElementById('adguardPassword').placeholder='已保存；留空保留';}
  } catch(e){result.textContent=e.message;} finally {buttons.forEach(b=>b.disabled=false);}
}

function regenSn() {
  if (document.getElementById('deviceSn').readOnly) {showToast('设备已激活，串码已锁定'); return;}
  const chars = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789';
  let p1 = '', p2 = '';
  for (let i = 0; i < 4; i++) {
    p1 += chars.charAt(Math.floor(Math.random() * chars.length));
    p2 += chars.charAt(Math.floor(Math.random() * chars.length));
  }
  document.getElementById('deviceSn').value = `HW-${p1}-${p2}`;
  showToast('已生成新串码，请点击「应用串码」或底部保存按钮生效');
}

let saving = false;
async function saveAllConfig() {
  if (saving) return;
  const customRaw = document.getElementById('customEntities').value || '';
  const customArr = customRaw.split(',').map(s => s.trim()).filter(Boolean);

  const payload = {
    device_sn: document.getElementById('deviceSn').value.trim(),
    cloud_domain: document.getElementById('cloudDomain').value.trim(),
    report_interval_sec: parseInt(document.getElementById('reportInterval').value || '10', 10),
    mqtt_broker_host: document.getElementById('mqttHost').value.trim(),
    mqtt_broker_port: parseInt(document.getElementById('mqttPort').value || '1883', 10),
    mqtt_username: document.getElementById('mqttUser').value.trim(),
    mqtt_password: document.getElementById('mqttPass').value,
    core_entities: {
      switch: document.getElementById('ent_switch').value.trim(),
      current: document.getElementById('ent_current').value.trim(),
      power: document.getElementById('ent_power').value.trim(),
      today_kwh: document.getElementById('ent_today_kwh').value.trim(),
      month_kwh: document.getElementById('ent_month_kwh').value.trim(),
      total_kwh: document.getElementById('ent_total_kwh').value.trim(),
      water_temp: document.getElementById('ent_water_temp').value.trim()
    },
    custom_entities: customArr
  };

  if (!payload.device_sn) {
    showToast('❌ 设备串码不能为空');
    return;
  }

  saving = true;
  const buttons = [...document.querySelectorAll('button:not(#security-config button)')];
  buttons.forEach(button => button.disabled = true);
  showToast('⏳ 正在保存并检查桥接...');
  try {
    const resp = await fetch('api/save', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    const res = await resp.json();
    if (res.saved) {
      document.getElementById('qrImg').src = 'data:image/png;base64,' + res.qr_b64;
      document.getElementById('bindUrlText').href = res.bind_url;
      document.getElementById('bindUrlText').innerText = res.bind_url;
      showToast((res.ok ? '✅ ' : '⚠️ ') + res.message);
      refreshLiveValues();
    } else {
      showToast('❌ 保存失败: ' + (res.error || '未知错误'));
    }
  } catch (e) {
    showToast('❌ 请求异常: ' + e.message);
  } finally {
    saving = false;
    buttons.forEach(button => button.disabled = false);
  }
}

async function refreshLiveValues() {
  try {
    const resp = await fetch('api/live');
    const data = await resp.json();
    if (!data.ok) return;
    document.getElementById('sensorWarnings').innerText = (data.warnings || []).join('；');
    document.getElementById('bridgeStatus').innerText = data.bridge?.message || '桥接状态待检查';
    const v = data.values || {};
    document.getElementById('val_switch').innerText = v.switch ?? '--';
    document.getElementById('val_current').innerText = (v.current !== null && v.current !== undefined ? v.current : '--') + ' A';
    document.getElementById('val_power').innerText = (v.power !== null && v.power !== undefined ? v.power : '--') + ' W';
    document.getElementById('val_today_kwh').innerText = (v.today_kwh !== null && v.today_kwh !== undefined ? v.today_kwh : '--') + ' kWh';
    document.getElementById('val_month_kwh').innerText = (v.month_kwh !== null && v.month_kwh !== undefined ? v.month_kwh : '--') + ' kWh';
    document.getElementById('val_total_kwh').innerText = (v.total_kwh !== null && v.total_kwh !== undefined ? v.total_kwh : '--') + ' kWh';
    document.getElementById('val_water_temp').innerText = (v.water_temp !== null && v.water_temp !== undefined ? v.water_temp : '--') + ' °C';
    document.getElementById('reportStatusPill').innerText = `状态: ${data.last_report_status} (${data.last_report_time})`;
  } catch (e) {}
}

refreshLiveValues();
setInterval(refreshLiveValues, 4000);
</script>
</body>
</html>
"""


CAMERA_FILE = "/data/security_cameras.json"
camera_sent = {}

def read_cameras(sn):
    try:
        with open(CAMERA_FILE, encoding="utf8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("sn") == sn and isinstance(data.get("items"), list):
            return data
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        print("无法读取摄像头配置", flush=True)
    return {}


@app.route("/api/cameras", methods=["POST"])
def save_cameras():
    if request.remote_addr != "172.30.32.2" or request.headers.get("X-WattWorth-Local") != "1" or not request.is_json:
        return jsonify(ok=False, error="请从 HA 本地页面操作"), 403
    body = request.get_json(silent=True)
    rows = body.get("cameras") if isinstance(body, dict) else None
    if not isinstance(rows, list) or len(rows) > 6:
        return jsonify(ok=False, error="最多可配置 6 台摄像头"), 400
    valid = set(fetch_entity_ids()) if rows else set()
    cameras = []
    for row in rows:
        eid = row.get("id") if isinstance(row, dict) else None
        if not isinstance(eid, str) or not re.fullmatch(r"camera\.[a-z0-9_]{1,200}", eid) or eid not in valid:
            return jsonify(ok=False, error="摄像头不存在或 HA 暂时无法读取，请刷新重试"), 400
        valid.remove(eid)
        name = row.get("name", "")
        if not isinstance(name, str) or len(name)>40 or not name.isprintable():
            return jsonify(ok=False, error="显示名称最多 40 个可打印字符"), 400
        cameras.append({"id":eid, "name":name.strip()})
    with config_lock:
        sn = load_state()["device_sn"]
        data = {"sn":sn, "items":cameras, "rev":os.urandom(12).hex()}
        try:
            atomic_write(CAMERA_FILE, json.dumps(data, ensure_ascii=False))
        except OSError:
            return jsonify(ok=False, error="摄像头配置写入失败"), 500
    return jsonify(ok=True)


@app.route("/")
def index():
    state_data = load_state()
    bind_url = device_security.binding_url(state_data['device_sn'], atomic_write)
    qr_b64 = make_qr_base64(bind_url) if bind_url else ""
    all_entity_ids = fetch_entity_ids()
    return render_template_string(
        HTML_TEMPLATE,
        state=state_data,
        identity_locked=(os.path.isfile(device_security.PRIVATE_FILE) or os.path.isfile(device_security.IMPORT_FILE)),
        adguard_config=adguard.public_config(),
        bind_url=bind_url,
        qr_b64=qr_b64,
        all_entity_ids=all_entity_ids,
        camera_choices=[i for i in all_entity_ids if i.startswith("camera.")],
        camera_config=read_cameras(state_data["device_sn"]).get("items"),
        last_report_time=last_report_time,
        last_report_status=last_report_status,
    )


@app.route("/api/live")
def api_live():
    state_data = load_state()
    core = state_data.get("core_entities", DEFAULT_CORE_ENTITIES)
    states_map = fetch_ha_states(measurement_ids(core)) or {}

    values, warnings = read_values(core, states_map)
    return jsonify({
        "ok": True,
        "values": values,
        "warnings": warnings,
        "bridge": last_bridge_status,
        "ha_available": bool(states_map),
        "cloud_delivery": "unconfirmed",
        "last_report_time": last_report_time,
        "last_report_status": last_report_status,
    })


@app.route("/api/save", methods=["POST"])
def api_save():
    global last_bridge_status
    with config_lock, report_lock:
        try:
            data = request.get_json(silent=True)
            current = load_state()
            private = device_security.load(current['device_sn'], atomic_write)
            state_data = validate_config(data, current)
            if private and state_data['device_sn'] != current['device_sn']:
                raise ValueError("本机已启用独立安全凭据，不能更改串码；请联系管理员重新配置")
            check_bridge_prerequisites()
        except (ValueError, TypeError) as exc:
            return jsonify({"ok": False, "saved": False, "error": str(exc)}), 400
        try:
            save_state(state_data)
        except OSError:
            return jsonify({"ok": False, "saved": False, "error": "配置文件写入失败，未应用配置"}), 500
        try:
            last_bridge_status = apply_bridge_and_restart_mosquitto(state_data, force_restart=True)
        except (ValueError, OSError) as exc:
            last_bridge_status = {"ok": False, "message": "配置已保存，但桥接未应用：" + str(exc)}
        bind_url = device_security.binding_url(state_data['device_sn'], atomic_write)
        if last_bridge_status["ok"]:
            threading.Thread(target=collect_and_report, args=("config_saved",), daemon=True).start()
        return jsonify({
            "ok": last_bridge_status["ok"], "saved": True,
            "message": last_bridge_status["message"], "error": None if last_bridge_status["ok"] else last_bridge_status["message"],
            "bridge": last_bridge_status, "cloud_delivery": "unconfirmed",
            "bind_url": bind_url, "qr_b64": make_qr_base64(bind_url) if bind_url else "",
        })


@app.route("/api/security/reload", methods=["POST"])
def reload_security():
    global last_bridge_status
    if request.headers.get("X-WattWorth-Local") != "1" or not request.is_json:
        return jsonify({"ok": False, "error": "请从本地页面加载安全配置"}), 403
    with config_lock, report_lock:
        try:
            current = load_state()
            private = device_security.load(current['device_sn'], atomic_write)
            if not private:
                raise ValueError("尚未收到本机安全配置")
            last_bridge_status = apply_bridge_and_restart_mosquitto(current)
            return jsonify({"ok": True, "tls": bool(private.get('mqtt')),
                            "message": "本机安全配置已加载，原实体和规则保持不变"})
        except (OSError, ValueError):
            return jsonify({"ok": False, "error": "安全配置无法应用，原配置未主动更改"}), 400


def adguard_action(save):
    if request.headers.get("X-WattWorth-Local") != "1" or not request.is_json:
        return jsonify({"ok": False, "error": "请从二维码生成器页面提交连接设置"}), 403
    try:
        result = (adguard.save_verified if save else adguard.test)(request.get_json(silent=True))
        return jsonify({"ok": True, "status": result})
    except AdGuardError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except (OSError, TypeError, KeyError, AttributeError):
        return jsonify({"ok": False, "error": "连接验证或本地保存失败，原配置未主动修改"}), 502


@app.route("/api/adguard/diagnostics", methods=["POST"])
def local_network_diagnostics():
    if (request.remote_addr != "172.30.32.2" or request.headers.get("X-WattWorth-Local") != "1"
            or not request.is_json or request.get_json(silent=True) != {}):
        return jsonify(ok=False), 403
    try:
        return jsonify(network_control.local_diagnostics()), 200, {"Cache-Control": "no-store"}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return jsonify(ok=False), 503


@app.route("/api/adguard/test", methods=["POST"])
def api_adguard_test():
    return adguard_action(False)


@app.route("/api/adguard/save", methods=["POST"])
def api_adguard_save():
    return adguard_action(True)


def security_import_worker():
    global last_bridge_status
    while True:
        try:
            if os.path.isfile(device_security.IMPORT_FILE):
                with config_lock, report_lock:
                    current = load_state()
                    device_security.load(current['device_sn'], atomic_write)
                    last_bridge_status = apply_bridge_and_restart_mosquitto(current)
                print("[Security] 本机安全配置已应用", flush=True)
        except (OSError, ValueError):
            print("[Security] 本机安全配置暂未应用", flush=True)
        time.sleep(30)


if __name__ == "__main__":
    init_state = load_state()
    try:
        init_state = validate_config({}, init_state)
        last_bridge_status = apply_bridge_and_restart_mosquitto(init_state)
    except (ValueError, OSError) as exc:
        last_bridge_status = {"ok": False, "message": str(exc)}
        print("[Bridge] " + str(exc), flush=True)
    threading.Thread(target=security_import_worker, daemon=True).start()
    threading.Thread(target=network_control.worker, daemon=True).start()
    threading.Thread(target=cloud_command_worker,daemon=True).start()
    t = threading.Thread(target=telemetry_worker, daemon=True)
    t.start()
    app.run(host="0.0.0.0", port=8099, debug=False)

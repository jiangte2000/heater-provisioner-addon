import importlib.util
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

spec = importlib.util.spec_from_file_location("provisioner", Path(__file__).parents[1] / "heater_provisioner/app.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "OPTIONS_FILE", str(tmp_path / "options.json"))
    monkeypatch.setattr(m, "STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(m, "BRIDGE_DIR", str(tmp_path / "mosquitto"))
    monkeypatch.setattr(m, "BRIDGE_FILE", str(tmp_path / "mosquitto/bridge.conf"))
    monkeypatch.setattr(m, "SUPERVISOR_TOKEN", "fixture-only")
    monkeypatch.setattr(m, "last_bridge_status", {"ok": True, "message": "fixture"})
    # No real Supervisor, HA, MQTT, or cloud calls are allowed in tests.
    monkeypatch.setattr(m.requests, "request", Mock(side_effect=AssertionError("Unexpected network")))
    monkeypatch.setattr(m.requests, "get", Mock(side_effect=AssertionError("Unexpected network")))
    monkeypatch.setattr(m.requests, "post", Mock(side_effect=AssertionError("Unexpected network")))
    monkeypatch.setattr(m.requests, "Session", Mock(side_effect=AssertionError("Unexpected network")))
    monkeypatch.setattr(m.threading, "Thread", Mock())


def supervisor(monkeypatch, restart_status=200, active=True, result="ok"):
    info = Mock(status_code=200)
    info.json.return_value = {"result": "ok", "data": {"options": {"customize": {"active": active, "folder": "mosquitto"}}}}
    restart = Mock(status_code=restart_status)
    restart.json.return_value = {"result": result}
    mock = Mock(side_effect=lambda method, *args, **kwargs: info if method == "GET" else restart)
    monkeypatch.setattr(m.requests, "request", mock)
    return mock


@pytest.mark.parametrize("key,value,unit,expected", [
    ("today_kwh", "1500", "Wh", 1.5), ("total_kwh", "2", "MWh", 2000),
    ("power", ".8", "kW", 800), ("power", "800", "W", 800),
    ("current", "1250", "mA", 1.25),
    ("water_temp", "104", "°F", 40), ("water_temp", "313.15", "K", 40),
    ("water_temp", "40", "°C", 40), ("power", "0", "W", 0),
])
def test_units(key, value, unit, expected):
    core = dict.fromkeys(m.DEFAULT_CORE_ENTITIES, "")
    core[key] = "sensor.fixture"
    values, warnings = m.read_values(core, {"sensor.fixture": {"state": value, "attributes": {"unit_of_measurement": unit}}})
    assert values[key] == expected
    assert warnings == []


@pytest.mark.parametrize("state,unit", [("NaN", "W"), ("inf", "W"), ("unavailable", "W"), ("10", ""), ("10", "kVA")])
def test_bad_measurements_are_not_zero(state, unit):
    core = dict.fromkeys(m.DEFAULT_CORE_ENTITIES, "")
    core["power"] = "sensor.fixture"
    values, warnings = m.read_values(core, {"sensor.fixture": {"state": state, "attributes": {"unit_of_measurement": unit}}})
    assert values["power"] is None
    assert warnings


def test_missing_entity():
    values, warnings = m.read_values(m.DEFAULT_CORE_ENTITIES, {})
    assert values["today_kwh"] is None
    assert values["switch"] == "unknown"
    assert len(warnings) == 7


def test_sn_survives_and_blank_password_stays_blank():
    state = m.load_state()
    sn = state["device_sn"]
    state["mqtt_password"] = ""
    m.save_state(state)
    Path(m.OPTIONS_FILE).write_text(json.dumps({"device_sn": "OTHER", "mqtt_password": "old-options-password"}))
    loaded = m.load_state()
    assert loaded["device_sn"] == sn
    assert loaded["mqtt_password"] == ""


@pytest.mark.parametrize("data", [None, [], {"device_sn": "bad\naddress evil"}, {"device_sn": "bad/#"}, {"mqtt_broker_port": "x"}, {"mqtt_broker_port": 70000}, {"report_interval_sec": 2}, {"report_interval_sec": True}, {"core_entities": []}, {"core_entities": {"power": 12}}, {"cloud_domain": "javascript:evil"}, {"mqtt_password": "bad\nsetting"}])
def test_validation_does_not_change_saved_state(data):
    state = m.load_state()
    before = Path(m.STATE_FILE).read_bytes()
    response = m.app.test_client().post("/api/save", data=json.dumps(data), content_type="application/json")
    assert response.status_code == 400
    assert response.json["saved"] is False
    assert Path(m.STATE_FILE).read_bytes() == before


def test_customization_disabled_leaves_files_untouched(monkeypatch):
    supervisor(monkeypatch, active=False)
    m.load_state()
    before = Path(m.STATE_FILE).read_bytes()
    response = m.app.test_client().post("/api/save", json={"device_sn": "HW-NEW-1234"})
    assert response.status_code == 400
    assert response.json["saved"] is False
    assert "customize.active" in response.json["error"]
    assert not Path(m.BRIDGE_FILE).exists()
    assert Path(m.STATE_FILE).read_bytes() == before


@pytest.mark.parametrize("status,result", [(500, "ok"), (200, "error")])
def test_restart_failure_is_partial_not_success(monkeypatch, status, result):
    supervisor(monkeypatch, restart_status=status, result=result)
    response = m.app.test_client().post("/api/save", json={"device_sn": "HW-NEW-1234"})
    assert response.status_code == 200
    assert response.json["ok"] is False
    assert response.json["saved"] is True
    assert "桥接未应用" in response.json["error"]
    assert m.load_state()["device_sn"] == "HW-NEW-1234"
    m.threading.Thread.assert_not_called()
    publish = Mock()
    monkeypatch.setattr(m, "publish_local_mqtt", publish)
    m.collect_and_report()
    publish.assert_not_called()


def test_saved_after_checked_restart(monkeypatch):
    calls = supervisor(monkeypatch)
    sn = m.load_state()["device_sn"]
    response = m.app.test_client().post("/api/save", json={"core_entities": {"power": "sensor.my_power"}})
    assert response.json["ok"] is True
    assert response.json["cloud_delivery"] == "unconfirmed"
    assert m.load_state()["device_sn"] == sn
    assert m.load_state()["core_entities"]["power"] == "sensor.my_power"
    assert [call.args[0] for call in calls.call_args_list] == ["GET", "GET", "POST"]
    conf = Path(m.BRIDGE_FILE).read_text()
    assert f'remote_clientid {sn}' in conf
    assert f'topic aws/out/telemetry out 1 "" devices/{sn}/' in conf


def test_startup_does_not_restart_unchanged_bridge(monkeypatch):
    calls = supervisor(monkeypatch)
    state = m.load_state()
    m.apply_bridge_and_restart_mosquitto(state)
    calls.reset_mock()
    m.apply_bridge_and_restart_mosquitto(state)
    assert [call.args[0] for call in calls.call_args_list] == ["GET"]


def test_mqtt_submit_is_not_cloud_success(monkeypatch):
    core = dict.fromkeys(m.DEFAULT_CORE_ENTITIES, "")
    core.update({"switch": "switch.fixture", "power": "sensor.fixture"})
    state = m.load_state()
    state["core_entities"] = core
    m.save_state(state)
    monkeypatch.setattr(m, "fetch_ha_states", lambda ids: {"switch.fixture": {"state": "on"}, "sensor.fixture": {"state": "2", "attributes": {"unit_of_measurement": "kW"}}})
    publish = Mock(return_value=(True, "OK"))
    monkeypatch.setattr(m, "publish_local_mqtt", publish)
    m.collect_and_report()
    assert publish.call_args.args[1]["power_w"] == 2000
    assert "已提交本地 MQTT" in m.last_report_status
    assert "云端接收未确认" in m.last_report_status
    live = m.app.test_client().get("/api/live").json
    assert live["values"]["power"] == 2000
    assert live["cloud_delivery"] == "unconfirmed"


def test_invalid_json_and_ha_outage(monkeypatch):
    response = m.app.test_client().post("/api/save", data="{broken", content_type="application/json")
    assert response.status_code == 400
    monkeypatch.setattr(m, "fetch_ha_states", lambda ids: {})
    live = m.app.test_client().get("/api/live").json
    assert live["ha_available"] is False
    assert live["warnings"]

@pytest.mark.parametrize("reason", ["periodic", "switch_change"])
def test_exclude_retired_readings(monkeypatch, reason):
    state = m.load_state()
    core = state["core_entities"]
    core.update(voltage="sensor.old_v", yesterday_kwh="sensor.old_y")
    excluded = m.retired_ids(core)
    state["custom_entities"] = [*excluded, "sensor.extra"]
    m.save_state(state)
    seen = []
    def get(url, **kwargs):
        eid = url.split("/")[-1]
        seen.append(eid)
        response = Mock(status_code=200)
        response.json.return_value = {"entity_id": eid, "state": "12", "attributes": {"unit_of_measurement": "kWh"}}
        return response
    session = Mock()
    session.get.side_effect = get
    from unittest.mock import MagicMock
    factory = MagicMock()
    factory.return_value.__enter__.return_value = session
    monkeypatch.setattr(m.requests, "Session", factory)
    publish = Mock(return_value=(True, "OK"))
    monkeypatch.setattr(m, "publish_local_mqtt", publish)
    m.collect_and_report(reason)
    payload = publish.call_args.args[1]
    assert set(seen) == set(m.measurement_ids(core)) | {m.CONTROL_SENSOR, "sensor.extra"}
    assert not excluded.intersection(seen)
    assert set(payload["entities"]) == {"sensor.extra"}
    assert {"voltage", "voltage_v", "yesterday_kwh"}.isdisjoint(payload)
    assert all(payload[k] == 12 for k in ("today_kwh", "month_kwh", "total_kwh"))
    seen.clear()
    live = m.app.test_client().get("/api/live").get_json()
    assert set(live["values"]) == set(m.ACTIVE_KEYS)
    assert set(seen) == set(m.measurement_ids(core))
    assert not excluded.intersection(seen)
    assert m.load_state()["core_entities"] == core


def test_dropdown_only_requests_names(monkeypatch):
    response = Mock(status_code=200)
    response.json.return_value = ["switch.b", "sensor.a"]
    monkeypatch.setattr(m.requests, "post", Mock(return_value=response))
    assert m.fetch_entity_ids() == ["sensor.a", "switch.b"]
    assert m.requests.post.call_args.args[0].endswith("/template")


def test_network_only_reports_when_heater_entities_absent(monkeypatch):
    publish = Mock(return_value=(True, "OK"))
    monkeypatch.setattr(m, "publish_local_mqtt", publish)
    monkeypatch.setattr(m, "fetch_ha_states", lambda ids: {})
    m.collect_and_report()
    assert "network_control" in publish.call_args.args[1]
    assert publish.call_args.args[1]["switch_state"] == "unknown"
    monkeypatch.setattr(m, "fetch_ha_states", lambda ids: None)
    m.collect_and_report()
    assert publish.call_count == 1

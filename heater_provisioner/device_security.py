"""Private, per-host enrollment/transport credentials, separate from user settings.

Bootstrap packages are supplied by an administrator through the local /share
directory, bound to the existing SN, imported atomically and then removed.
They never go in telemetry, rendered forms, error messages or source control.
"""
import json
import os
import re
import threading
from urllib.parse import urlsplit, parse_qs
import requests

PRIVATE_FILE = '/data/wattworth_device_security.json'
IMPORT_FILE = '/share/wattworth-device-security.json'
LOCK = threading.RLock()
TOKEN = re.compile(r'^[A-Za-z0-9_-]{43}$')


def validate(data, sn):
    if not isinstance(data, dict) or data.get('sn') != sn:
        raise ValueError('安全配置与本机串码不一致，未应用')
    if data.get('cloud_url') != 'https://120426.top' or not TOKEN.fullmatch(data.get('device_key', '')):
        raise ValueError('安全配置格式无效，未应用')
    mqtt = data.get('mqtt')
    if mqtt is not None:
        if (not isinstance(mqtt, dict) or mqtt.get('host') != '120426.top' or
                mqtt.get('port') != 8883 or mqtt.get('username') != 'device_' + sn or
                not TOKEN.fullmatch(mqtt.get('password', ''))):
            raise ValueError('加密通信配置无效，未应用')
    return data


def load(sn, atomic_write=None):
    with LOCK:
        if atomic_write and os.path.isfile(IMPORT_FILE):
            # Never replace the private credential until the whole import validates.
            with open(IMPORT_FILE, encoding='utf-8') as stream:
                data = validate(json.load(stream), sn)
            atomic_write(PRIVATE_FILE, json.dumps(data, ensure_ascii=False), mode=0o600)
            os.unlink(IMPORT_FILE)
        if not os.path.isfile(PRIVATE_FILE):
            return None
        with open(PRIVATE_FILE, encoding='utf-8') as stream:
            return validate(json.load(stream), sn)


def binding_url(sn, atomic_write):
    try:
        data = load(sn, atomic_write)
        if not data:
            return ''
        # Keep server TLS/hostname verification enabled, forbid credential redirects.
        result = requests.get(data['cloud_url'] + '/api/device/enrollment', params={'sn': sn},
                              headers={'Authorization': 'Bearer ' + data['device_key']},
                              timeout=6, allow_redirects=False)
        if result.status_code != 200:
            return ''
        value = result.json().get('bind_url', '')
        parsed = urlsplit(value)
        token = parse_qs(parsed.fragment).get('bind', [''])[0]
        if (parsed.scheme != 'https' or parsed.netloc != '120426.top' or parsed.path != '/' or
                parse_qs(parsed.query).get('sn') != [sn] or not TOKEN.fullmatch(token)):
            return ''
        return value
    except (OSError, ValueError, requests.RequestException):
        return ''


def bridge_state(state, atomic_write):
    private = load(state['device_sn'], atomic_write)
    if not private or not private.get('mqtt'):
        return dict(state), False
    mqtt = private['mqtt']
    secured = dict(state)
    secured.update(mqtt_broker_host=mqtt['host'], mqtt_broker_port=mqtt['port'],
                   mqtt_username=mqtt['username'], mqtt_password=mqtt['password'])
    return secured, True

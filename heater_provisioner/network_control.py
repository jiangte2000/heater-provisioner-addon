"""Local, persistent network rules. All writes require an acknowledged cloud command."""
import copy
import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests
from adguard_connector import AdGuardConnector, AdGuardError


def validate_rule(rule):
    if not isinstance(rule, dict) or set(rule) - {'id', 'enabled', 'mode', 'days', 'periods'}:
        raise ValueError('网站规则格式不正确')
    if not re.fullmatch(r'[a-z0-9_-]{1,100}', rule.get('id', '')) or type(rule.get('enabled')) is not bool:
        raise ValueError('网站ID或屏蔽状态不正确')
    if rule.get('mode') not in ('always', 'schedule'):
        raise ValueError('屏蔽方式不正确')
    days = rule.get('days', list(range(7)))
    periods = rule.get('periods', [{'start': '20:00', 'end': '07:00'}])
    if not isinstance(days, list) or not days or any(type(d) is not int or not 0 <= d <= 6 for d in days):
        raise ValueError('请选择有效星期')
    if not isinstance(periods, list) or not 1 <= len(periods) <= 8:
        raise ValueError('时段数量须为1至8个')
    for period in periods:
        if (not isinstance(period, dict) or set(period) != {'start', 'end'} or
            any(not isinstance(v, str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', v) for v in period.values()) or
            period['start'] == period['end']):
            raise ValueError('开始和结束时间必须有效且不相同')
    return {'id': rule['id'], 'enabled': rule['enabled'], 'mode': rule['mode'],
            'days': sorted(set(days)), 'periods': copy.deepcopy(periods)}


def active(rule, now):
    if not rule['enabled']:
        return False
    if rule['mode'] == 'always':
        return True
    day = (now.weekday() + 1) % 7
    minute = now.hour * 60 + now.minute
    def minutes(v):
        return int(v[:2]) * 60 + int(v[3:])
    for p in rule['periods']:
        start, end = minutes(p['start']), minutes(p['end'])
        if (end > start and day in rule['days'] and start <= minute < end or
            end < start and (day in rule['days'] and minute >= start or (day + 6) % 7 in rule['days'] and minute < end)):
            return True
    return False


def native_pause_present(schedule):
    if not isinstance(schedule, dict):
        return bool(schedule)
    for key, value in schedule.items():
        if key == 'time_zone' or not value:
            continue
        if not isinstance(value, dict) or set(value) - {'start', 'end'}:
            return True
        if value.get('start', 0) != value.get('end', 0):
            return True
    return False


class NetworkController:
    def __init__(self, connector, atomic_write, timezone_loader, path='/data/wattworth_network_rules.json'):
        self.connector, self.atomic_write, self.timezone_loader = connector, atomic_write, timezone_loader
        self.path = path
        self.lock = threading.RLock()
        self.cached = {'protocol': 1, 'available': False, 'reason': '正在连接 AdGuard Home'}
        self.next_read = 0

    def load(self):
        try:
            with open(self.path, encoding='utf-8') as stream:
                result = json.load(stream)
            if not isinstance(result.get('rules'), dict) or type(result.get('revision')) is not int:
                raise ValueError('网络规则文件损坏')
            return result
        except FileNotFoundError:
            return {'revision': 0, 'rules': {}, 'baseline': [], 'journal': []}

    def persist(self, state):
        self.atomic_write(self.path, json.dumps(state, ensure_ascii=False, allow_nan=False))

    def write(self, cfg, path, body=None, method='POST'):
        try:
            with requests.Session() as session:
                session.trust_env = False
                response = session.request(method, cfg['url']+'/control/'+path,
                    auth=(cfg['username'], cfg['password']), json=body, timeout=(3, 8), allow_redirects=False)
            if response.status_code not in (200, 204):
                raise AdGuardError('AdGuard 未确认修改（HTTP %s）' % response.status_code)
        except requests.RequestException:
            raise AdGuardError('AdGuard 修改请求未确认，请重新读取状态') from None

    def blocked_settings(self, cfg):
        with requests.Session() as session:
            session.trust_env = False
            return self.connector.get(session, cfg, 'blocked_services/get')

    def apply_rules(self, cfg, state, now):
        settings = self.blocked_settings(cfg)
        if native_pause_present(settings.get('schedule')):
            raise AdGuardError('AdGuard 已有原生暂停时段，请先在原界面取消该暂停计划再启用平台时段控制')
        existing = set(settings.get('ids', []))
        owned = set(state['rules'])
        desired = (existing - owned) | {key for key, rule in state['rules'].items() if active(rule, now)}
        if desired != existing:
            self.write(cfg, 'blocked_services/update', {**settings, 'ids': sorted(desired)}, 'PUT')
            if set(self.blocked_settings(cfg).get('ids', [])) != desired:
                raise AdGuardError('AdGuard 网站屏蔽回读不一致')
        return sorted(desired)

    def refresh(self, force=False):
        with self.lock:
            if not force and time.monotonic() < self.next_read:
                return
            self.next_read = time.monotonic() + 60
            try:
                cfg = self.connector.load()
                cfg = self.connector.validate({}, cfg)
                state = self.load()
                zone = self.timezone_loader()
                now = datetime.now(ZoneInfo(zone))
                if state['rules']:
                    self.apply_rules(cfg, state, now)
                data = self.connector.snapshot(cfg)
                data.update(protocol=1, available=True, mode="managed", revision=state['revision'], rules=state['rules'],
                            baseline=state['baseline'], time_zone=zone,
                            observed_at=datetime.now(timezone.utc).isoformat(),
                            command=state['journal'][-1] if state['journal'] else None)
                self.cached = data
            except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
                self.cached = {**self.cached, 'available': False, 'reason': str(exc)[:180]}

    def public_state(self):
        with self.lock:
            return copy.deepcopy(self.cached)

    def command(self, payload, sn, retained=False):
        if retained or not isinstance(payload, dict) or payload.get('action') != 'set_network' or payload.get('sn') != sn:
            return False
        command_id = payload.get('command_id', '')
        if not isinstance(command_id, str) or not re.fullmatch(r'[a-f0-9-]{36}', command_id):
            return False
        issued, expires = payload.get('issued_at'), payload.get('expires_at')
        if (type(issued) not in (int, float) or type(expires) not in (int, float) or
            not 0 < expires - issued <= 90 or not issued - 5 <= time.time() <= expires):
            return False
        with self.lock:
            state = self.load()
            old = next((v for v in state['journal'] if v['id'] == command_id), None)
            if old:
                if old.get('status') == 'processing':
                    old.update(status='failed', message='上次操作未确认，请读取实际状态后重试')
                    self.persist(state)
                self.refresh(True)
                self.cached['command'] = old
                return True
            entry = {'id': command_id, 'status': 'processing', 'message': '正在应用网络设置'}
            try:
                self.refresh(True)
                if not self.cached.get('available'):
                    raise ValueError(self.cached.get('reason', 'AdGuard 尚未连接'))
                if time.time() > expires:
                    raise ValueError('指令已过期，请重新提交')
                if type(payload.get('revision')) is not int or payload['revision'] != state['revision']:
                    raise ValueError('网络规则已变化，请重新读取')
                if ('rule' in payload) == ('security' in payload):
                    raise ValueError('每次只修改网站规则或安全开关其中一项')
                cfg = self.connector.load()
                if 'rule' in payload:
                    rule = validate_rule(payload['rule'])
                    if rule['id'] not in {v['id'] for v in self.cached['services']}:
                        raise ValueError('该网站服务不在此 AdGuard 目录中')
                    if rule['id'] in set(self.cached['blocked_service_ids']) - set(state['rules']):
                        raise ValueError('该服务由 AdGuard 原有规则屏蔽，请先在原界面取消后再交由平台管理')
                    if len(state['rules']) >= 300 and rule['id'] not in state['rules']:
                        raise ValueError('最多管理300项规则')
                    state['baseline'] = sorted(set(state['baseline']) | (set(self.cached['blocked_service_ids']) - set(state['rules'])))
                    state['rules'][rule['id']] = rule
                elif type(payload['security']) is not bool:
                    raise ValueError('安全开关格式不正确')
                state['journal'] = (state['journal'] + [entry])[-64:]
                self.persist(state)  # Journal before side effects; retry cannot blindly replay a crash.
                if 'rule' in payload:
                    self.apply_rules(cfg, state, datetime.now(ZoneInfo(self.cached['time_zone'])))
                else:
                    target = payload['security']
                    for path in ('parental', 'safebrowsing', 'safesearch'):
                        self.write(cfg, path + ('/enable' if target else '/disable'))
                    result = self.connector.snapshot(cfg)
                    if any(v is not target for v in result['safety'].values()):
                        raise ValueError('安全开关部分设置未确认，请查看真实状态后重试')
                state['revision'] += 1
                entry.update(status='applied', message='AdGuard 已确认设置')
            except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
                # Failed rule writes stay persisted for reconciliation; failure is never reported as applied.
                entry.update(status='failed', message=str(exc)[:180])
                if not any(v['id'] == command_id for v in state['journal']):
                    state['journal'] = (state['journal'] + [entry])[-64:]
            self.persist(state)
            self.refresh(True)
            self.cached['command'] = entry
        return True

    def worker(self):
        while True:
            self.refresh()
            time.sleep(5)

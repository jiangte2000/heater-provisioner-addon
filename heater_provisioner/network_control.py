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
from network_clients import ScopedClients, validate_device, validate_targets


def validate_rule(rule):
    if not isinstance(rule, dict) or set(rule) - {'id', 'enabled', 'mode', 'days', 'periods', 'scope', 'targets'}:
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
            'days': sorted(set(days)), 'periods': copy.deepcopy(periods), **validate_targets(rule)}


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


def catalog_version(network):
    """Catalog v1: canonical JSON, independent of PostgreSQL JSONB key ordering."""
    services, groups = network.get("services"), network.get("groups")
    if not isinstance(services, list) or not isinstance(groups, list):
        return None
    encoded = json.dumps([services, groups], sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def snapshot_version(section, field):
    value = section.get(field)
    if not isinstance(value, dict):
        return None
    encoded = json.dumps([field, value], sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


class SnapshotSender:
    """Only omit unchanged fields after a committed receipt for this connection."""
    def __init__(self, field):
        self.field = field
        self.version_key = field + "_version"
        self.offer_key = field + "_offer"
        self.lock = threading.Lock()
        self.key = self.offer = self.until = None

    def prepare(self, sn, snapshot, reconnect=False):
        version = (catalog_version(snapshot) if self.field == "catalog" else snapshot_version(snapshot, self.field))
        with self.lock:
            if reconnect or self.key != (sn, version):
                self.key = (sn, version)
                self.until = self.offer = None
            if not version:
                return snapshot
            result = dict(snapshot)
            result[self.version_key] = version
            if self.until and time.monotonic() < self.until:
                if self.field == "catalog":
                    del result["services"], result["groups"]
                else:
                    del result[self.field]
            else:
                self.until = None
                self.offer = self.offer or os.urandom(16).hex()
                result[self.offer_key] = self.offer
            return result

    def receive(self, sn, message):
        with self.lock:
            if message.get("sn") != sn or self.key != (sn, message.get(self.version_key)):
                return
            if message.get("action") == self.field + "_missing":
                self.until = self.offer = None
            elif (message.get("action") == self.field + "_saved" and self.offer
                  and message.get(self.offer_key) == self.offer):
                self.offer = None
                self.until = time.monotonic() + 3600


class CatalogSender(SnapshotSender):
    def __init__(self):
        super().__init__("catalog")


class NetworkController:
    def __init__(self, connector, atomic_write, timezone_loader, path='/data/wattworth_network_rules.json'):
        self.connector, self.atomic_write, self.timezone_loader = connector, atomic_write, timezone_loader
        self.path = path
        self.lock = threading.RLock()
        self.cached = {'protocol': 1, 'available': False, 'reason': '正在连接 AdGuard Home'}
        self.next_read = 0
        self.scoped = ScopedClients(self)

    native_client_pause = staticmethod(native_pause_present)

    def load(self):
        try:
            with open(self.path, encoding='utf-8') as stream:
                result = json.load(stream)
            if not isinstance(result.get('rules'), dict) or type(result.get('revision')) is not int:
                raise ValueError('网络规则文件损坏')
            result.setdefault('baseline', [])
            result.setdefault('journal', [])
            if not isinstance(result['journal'], list) or not isinstance(result['baseline'], list):
                raise ValueError('网络规则文件损坏')
            result.setdefault('applied_revision', result['revision'])
            if result.get('schema_version') != 2:
                result['schema_version'] = 2
                if result['journal'] and result['journal'][-1].get('status') == 'processing':
                    # Old releases did not store the request: never guess a safety action.
                    result['journal'][-1].update(status='failed', message='旧版操作未确认，请核对当前设置后重试')
                    result['revision'] += 1
                    result['migration_pending'] = True
            return result
        except FileNotFoundError:
            return {'schema_version': 2, 'revision': 0, 'applied_revision': 0, 'rules': {}, 'baseline': [], 'journal': []}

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
        desired = (existing - owned) | {key for key, rule in state['rules'].items() if rule.get('scope','all') == 'all' and active(rule, now)}
        # Protect selected clients during all -> specific and specific -> all transitions.
        self.scoped.apply(cfg, state, now, desired | existing, active, allow_inherit=desired == existing)
        if desired != existing:
            self.write(cfg, 'blocked_services/update', {**settings, 'ids': sorted(desired)}, 'PUT')
            if set(self.blocked_settings(cfg).get('ids', [])) != desired:
                raise AdGuardError('AdGuard 网站屏蔽回读不一致')
            self.scoped.apply(cfg, state, now, desired, active)
        return sorted(desired)

    def accepted(self, state):
        return next((v for v in state['journal'] if v.get('status') == 'accepted'), None)

    def metadata(self, state):
        pending = self.accepted(state)
        return {'operation_protocol': 2, 'targeting_protocol': 1, 'devices': copy.deepcopy(state.get('devices', {})), 'revision': state['revision'],
                'applied_revision': state['applied_revision'], 'sync_pending': bool(pending),
                'pending_service_id': (pending.get('request', {}).get('rule') or {}).get('id') if pending else None,
                'sync_state': 'waiting' if pending else 'confirmed',
                'rules': copy.deepcopy(state['rules']), 'baseline': state['baseline'],
                'command': copy.deepcopy(state['journal'][-1]) if state['journal'] else None}

    def refresh(self, force=False):
        with self.lock:
            if not force and time.monotonic() < self.next_read:
                return
            self.next_read = time.monotonic() + 60
            state = None
            try:
                state = self.load()
                pending = self.accepted(state)
                cfg = self.connector.validate({}, self.connector.load())
                zone = self.timezone_loader()
                now = datetime.now(ZoneInfo(zone))
                if state.get('migration_pending'):
                    self.persist(state)
                if state['rules'] or state.get('managed_clients'):
                    self.apply_rules(cfg, state, now)
                if pending and 'security' in pending['request']:
                    target = pending['request']['security']
                    # Only apply unfinished safety toggles; a partial failure resumes safely.
                    actual = self.connector.snapshot(cfg)
                    for key, path in (('adult', 'parental'), ('malware', 'safebrowsing'), ('search', 'safesearch')):
                        if actual['safety'].get(key) is not target:
                            self.write(cfg, path + ('/enable' if target else '/disable'))
                data = self.connector.snapshot(cfg)
                if pending:
                    if 'security' in pending['request']:
                        if any(data['safety'].get(k) is not pending['request']['security'] for k in ('adult', 'malware', 'search')):
                            raise AdGuardError('安全开关部分设置未确认，正在自动重试')
                    else:
                        # Readback must match all currently managed services, including scheduled off periods.
                        wanted = {key for key, rule in state['rules'].items() if rule.get('scope','all') == 'all' and active(rule, now)}
                        actual = set(data['blocked_service_ids']) & set(state['rules'])
                        if actual != wanted:
                            raise AdGuardError('网站屏蔽回读不一致，正在自动重试')
                    applied = copy.deepcopy(state)
                    entry = self.accepted(applied)
                    entry.update(status='applied', message='AdGuard已确认设置')
                    applied['applied_revision'] = applied['revision']
                    # If this fails, keep the durable accepted task and confirm on the next read.
                    self.persist(applied)
                    state = applied
                elif state.get('migration_pending'):
                    state.pop('migration_pending')
                    state['applied_revision'] = state['revision']
                    self.persist(state)
                data.update(protocol=1, available=True, mode='managed', time_zone=zone,
                            observed_at=datetime.now(timezone.utc).isoformat(), **self.metadata(state))
                self.cached = data
            except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
                self.cached = {**self.cached, 'available': False, 'reason': str(exc)[:180]}
                if state is not None:
                    self.cached.update(self.metadata(state))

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
            previous = next((v for v in state['journal'] if v.get('id') == command_id), None)
            if previous:
                self.refresh(True)
                current = next((v for v in self.load()['journal'] if v.get('id') == command_id), previous)
                self.cached['command'] = copy.deepcopy(current)
                return True
            try:
                self.refresh(True)
                state = self.load()
                if self.accepted(state):
                    raise ValueError('已有设置保存并等待执行，请等待恢复')
                if not self.cached.get('available'):
                    raise ValueError(self.cached.get('reason', 'AdGuard 尚未连接'))
                if time.time() > expires:
                    raise ValueError('指令已过期，请重新提交')
                if type(payload.get('revision')) is not int or payload['revision'] != state['revision']:
                    raise ValueError('网络规则已变化，请重新读取')
                if sum(k in payload for k in ('rule', 'security', 'device')) != 1:
                    raise ValueError('每次只修改一个网站、设备或安全开关')
                request = {}
                if 'rule' in payload:
                    rule = validate_rule(payload['rule'])
                    if rule['id'] not in {v['id'] for v in self.cached['services']}:
                        raise ValueError('该网站服务不在此 AdGuard 目录中')
                    if rule['id'] in set(self.cached['blocked_service_ids']) - set(state['rules']):
                        raise ValueError('该服务由 AdGuard 原有规则屏蔽，请先在原界面取消后再交由平台管理')
                    if len(state['rules']) >= 300 and rule['id'] not in state['rules']:
                        raise ValueError('最多管理300项规则')
                    cfg = self.connector.load()
                    if native_pause_present(self.blocked_settings(cfg).get('schedule')):
                        raise ValueError('AdGuard 已有原生暂停时段，请先在原界面取消该暂停计划')
                    state['baseline'] = sorted(set(state['baseline']) | (set(self.cached['blocked_service_ids']) - set(state['rules'])))
                    candidate = copy.deepcopy(state)
                    candidate['rules'][rule['id']] = rule
                    self.scoped.preflight(cfg, candidate)
                    state = candidate
                    request['rule'] = rule
                elif 'device' in payload:
                    device = validate_device(payload['device'])
                    devices = state.setdefault('devices', {})
                    if any(d['ip'] == device['ip'] and key != device['id'] for key, d in devices.items()):
                        raise ValueError('这个 IP 已在设备列表中')
                    if device['id'] not in devices and len(devices) >= 100:
                        raise ValueError('最多管理100台设备')
                    candidate = copy.deepcopy(state)
                    candidate['devices'][device['id']] = device
                    self.scoped.preflight(self.connector.load(), candidate)
                    state = candidate
                    request['device'] = device
                elif type(payload['security']) is not bool:
                    raise ValueError('安全开关格式不正确')
                else:
                    request['security'] = payload['security']
                if time.time() > expires:
                    raise ValueError('指令已过期，未保存设置')
                state['revision'] += 1
                entry = {'id': command_id, 'status': 'accepted', 'revision': state['revision'],
                         'request': request, 'message': '设置已保存，等待AdGuard执行；恢复后自动重试'}
                state['journal'] = (state['journal'] + [entry])[-64:]
                # Atomic acceptance and version increment precede every side effect.
                self.persist(state)
            except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
                self.cached['command'] = {'id': command_id, 'status': 'failed', 'message': str(exc)[:180]}
                return True
            self.refresh(True)
        return True

    def local_diagnostics(self):
        # HA Ingress, on demand only. Do not attach this result to public_state or MQTT.
        snap = self.public_state()
        cfg = self.connector.validate({}, self.connector.load())
        zone = ZoneInfo(snap['time_zone'])
        now = datetime.now(zone)
        rules = {k:r for k,r in snap['rules'].items() if r['enabled']}
        names = {s['id']:s['name'] for s in snap['services']}
        settings = self.blocked_settings(cfg)
        if not isinstance(settings.get('ids'), list):
            raise ValueError('unknown global list')
        global_ids = set(settings['ids'])
        paused = native_pause_present(settings.get('schedule'))
        clients = []
        if any(r.get('scope') == 'devices' for r in rules.values()):
            try:
                clients = self.scoped.clients(cfg)
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                pass
        protection = None
        try:
            with requests.Session() as session:
                session.trust_env = False
                enabled = self.connector.get(session, cfg, 'status').get('protection_enabled')
                filtering = self.connector.get(session, cfg, 'filtering/status').get('enabled')
                if type(enabled) is bool and type(filtering) is bool:
                    protection = enabled and filtering
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass
        hits = {}
        try:
            with requests.Session() as session:
                session.trust_env = False
                data = self.connector.get(session, cfg, 'querylog?limit=150&reason=FilteredBlockedService')
            if not isinstance(data.get('data'), list):
                raise ValueError()
            for v in data['data'][:150]:
                if not isinstance(v, dict) or v.get('reason') != 'FilteredBlockedService':
                    continue
                try:
                    when = datetime.fromisoformat(v['time'].replace('Z','+00:00'))
                    if when.tzinfo is None or not 0 <= now.timestamp()-when.timestamp() <= 900:
                        continue
                    for ip in (v.get('client'), '*'):
                        service = v['service_name']
                        if service not in names:
                            matches = [k for k,name in names.items() if name == service]
                            if len(matches) != 1:
                                continue
                            service = matches[0]
                        key = (service,ip)
                        hits[key] = max(when,hits.get(key,when))
                except (KeyError, TypeError, AttributeError, ValueError, OverflowError, OSError):
                    continue
            log_ok = True
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            log_ok = False
        rows = []
        for key in sorted(set(rules) | global_ids):
            rule = rules.get(key)
            planned = active(rule,now) if rule else None
            for tid in (rule or {}).get('targets') or [None]:
                target = snap.get('devices',{}).get(tid)
                ip = target['ip'] if tid else '*'
                actual = None if paused else key in global_ids
                if tid:
                    matches = [c for c in clients if c['ids']==[ip]]
                    actual = None
                    if len(matches)==1 and not native_pause_present(matches[0].get('blocked_services_schedule')):
                        c = matches[0]
                        if c.get('use_global_blocked_services') is True and not paused:
                            actual = key in global_ids
                        elif c.get('use_global_blocked_services') is False and isinstance(c.get('blocked_services'),list):
                            actual = key in c['blocked_services']
                hit = hits.get((key,ip))
                rows.append(dict(service=names.get(key,key), target=target['name']+' · '+ip if tid else '全局',
                                 planned=planned, actual=actual, unexpected_global=bool(tid and key in global_ids),
                                 hit=hit.astimezone(zone).strftime('%H:%M:%S') if hit else None))
        if self.public_state().get('revision') != snap.get('revision'):
            raise ValueError('changed')
        return dict(rows=rows, protection=protection, log_ok=log_ok, checked=now.strftime('%Y-%m-%d %H:%M:%S %Z'))

    def worker(self):
        while True:
            self.refresh()
            time.sleep(5)

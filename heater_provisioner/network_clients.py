"""IP-scoped service blocking; existing AdGuard clients are never taken over."""
import copy
import hashlib
import ipaddress
import re
import requests
from adguard_connector import AdGuardError


def validate_device(value):
    if not isinstance(value, dict) or set(value) != {'id', 'name', 'ip'}:
        raise ValueError('设备格式不正确')
    if not isinstance(value['id'], str) or not re.fullmatch(r'[a-f0-9]{32}', value['id']):
        raise ValueError('设备编号不正确')
    name = value['name']
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 48 or any(ord(c) < 32 for c in name):
        raise ValueError('设备名称须为1至48个字符')
    try:
        ip = ipaddress.IPv4Address(value['ip'])
        if not any(ip in ipaddress.ip_network(n) for n in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16')):
            raise ValueError()
    except (ValueError, TypeError, ipaddress.AddressValueError):
        raise ValueError('请填写有效的家庭局域网 IPv4 地址') from None
    return {'id': value['id'], 'name': name.strip(), 'ip': str(ip)}


def validate_targets(rule):
    scope = rule.get('scope', 'all')
    targets = rule.get('targets', [])
    if scope not in ('all','devices') or not isinstance(targets,list) or len(targets)>100:
        raise ValueError('屏蔽人员设置不正确')
    if any(not isinstance(t,str) or not re.fullmatch(r'[a-f0-9]{32}',t) for t in targets):
        raise ValueError('所选设备编号不正确')
    if scope=='devices' and not targets or scope=='all' and targets:
        raise ValueError('请选择指定设备，或改为所有人')
    return {'scope':scope,'targets':sorted(set(targets))} if 'scope' in rule or 'targets' in rule else {}


class ScopedClients:
    def __init__(self, controller): self.c=controller

    def clients(self,cfg):
        with requests.Session() as session:
            session.trust_env=False
            result=self.c.connector.get(session,cfg,'clients')
        if not isinstance(result,dict) or 'clients' not in result:
            raise AdGuardError('AdGuard 客户端列表格式不兼容')
        # AdGuard serializes an empty persistent-client slice as JSON null.
        values=[] if result['clients'] is None else result['clients']
        if not isinstance(values,list) or not all(isinstance(v,dict) and isinstance(v.get('ids'),list) for v in values):
            raise AdGuardError('AdGuard 客户端列表格式不兼容')
        return values

    def targets(self,state):
        result={}
        for rule in state['rules'].values():
            if rule.get('scope')=='devices':
                for key in rule['targets']:
                    device=state.get('devices',{}).get(key)
                    if not device:raise AdGuardError('所选设备不存在，请重新选择')
                    if rule['enabled']:result[device['ip']]=device
        return result

    @staticmethod
    def covers(client,ip):
        for key in client['ids']:
            try:
                if ipaddress.ip_address(ip) in ipaddress.ip_network(key,strict=False):return True
            except (ValueError,TypeError):pass
        return False

    def preflight(self,cfg,state,clients=None):
        targets=self.targets(state)
        if not targets:return
        clients=self.clients(cfg) if clients is None else clients
        owners=state.get('managed_clients',{})
        for ip in targets:
            owner=owners.get(ip)
            for client in clients:
                if self.covers(client,ip) and not (owner and client.get('name')==owner['name'] and client['ids']==[ip]):
                    raise AdGuardError('所选 IP 已有 AdGuard 专用客户端设置，请先在 AdGuard 中核对；平台不会覆盖原配置')

    def apply(self,cfg,state,now,global_ids,active,allow_inherit=True):
        targets=self.targets(state)
        owners=state.get('managed_clients',{})
        if not targets and not owners:return
        clients=self.clients(cfg)
        self.preflight(cfg,state,clients)
        # Persist ownership before any API write so a crash can resume safely.
        changed=False
        for ip,device in targets.items():
            if ip not in owners:
                name='WattWorth-'+hashlib.sha256((self.c.path+'|'+ip).encode()).hexdigest()[:20]
                if any(v.get('name')==name for v in clients):raise AdGuardError('AdGuard 客户端名称冲突，未覆盖原设置')
                owners[ip]={'name':name,'managed':[]};changed=True
        if changed:state['managed_clients']=owners;self.c.persist(state)
        for ip,owner in owners.items():
            matches=[v for v in clients if v.get('name')==owner['name']]
            if matches and matches[0]['ids']!=[ip]:raise AdGuardError('平台客户端标识被修改，停止覆盖并等待核对')
            client=copy.deepcopy(matches[0]) if matches else None
            if client and self.c.native_client_pause(client.get('blocked_services_schedule')):
                raise AdGuardError('平台客户端存在原生暂停计划，请先在 AdGuard 核对')
            specific={key for key,rule in state['rules'].items() if rule.get('scope')=='devices' and active(rule,now) and any(state.get('devices',{}).get(t,{}).get('ip')==ip for t in rule['targets'])}
            extras=set(client.get('blocked_services',[]))-set(owner['managed']) if client else set()
            wanted=set(global_ids)|specific|extras
            inherit=not specific and not extras and allow_inherit
            managed=set(global_ids)|specific
            if not managed.issubset(owner['managed']):
                owner['managed']=sorted(set(owner['managed'])|managed);self.c.persist(state)
            if client is None:
                if ip not in targets:continue
                client={'name':owner['name'],'ids':[ip],'use_global_settings':True,'use_global_blocked_services':inherit,'blocked_services':[] if inherit else sorted(wanted),'upstreams':[],'tags':[],'blocked_services_schedule':{}}
                self.c.write(cfg,'clients/add',client)
            elif client.get('use_global_blocked_services') is not inherit or (not inherit and set(client.get('blocked_services',[]))!=wanted):
                if self.c.native_client_pause(client.get('blocked_services_schedule')):raise AdGuardError('平台客户端存在原生暂停计划，请先在 AdGuard 核对')
                client.update(use_global_blocked_services=inherit,blocked_services=[] if inherit else sorted(wanted))
                self.c.write(cfg,'clients/update',{'name':owner['name'],'data':client})
            else:continue
            readback=next((v for v in self.clients(cfg) if v.get('name')==owner['name']),None)
            if not readback or readback['ids']!=[ip] or readback.get('use_global_blocked_services') is not inherit or not inherit and set(readback.get('blocked_services',[]))!=wanted:
                raise AdGuardError('指定设备屏蔽回读未确认，正在自动重试')

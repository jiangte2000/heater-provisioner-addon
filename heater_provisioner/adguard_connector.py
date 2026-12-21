"""Read-only AdGuard bootstrap. Credentials never leave the local add-on."""
import ipaddress
import json
import math
import os
import tempfile
import threading
from urllib.parse import urlsplit

import requests


class AdGuardError(ValueError):
    pass


class AdGuardConnector:
    def __init__(self, path="/data/wattworth_adguard.json"):
        self.path = path
        self.lock = threading.RLock()

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as stream:
                return json.load(stream)
        except FileNotFoundError:
            return {"url": "", "username": "", "password": ""}

    def public_config(self):
        with self.lock:
            cfg = self.load()
            return {"url": cfg["url"], "username": cfg["username"],
                    "password_saved": bool(cfg["password"]), "mode": "read_only"}

    @staticmethod
    def validate(data, previous):
        if not isinstance(data, dict):
            raise AdGuardError("连接配置格式不正确")
        cfg = {k: data.get(k, previous.get(k, "")) for k in ("url", "username", "password")}
        if not all(isinstance(v, str) for v in cfg.values()):
            raise AdGuardError("地址和账号必须为文本")
        cfg["url"] = cfg["url"].strip().rstrip("/")
        cfg["username"] = cfg["username"].strip()
        try:
            parsed = urlsplit(cfg["url"])
            address = ipaddress.ip_address(parsed.hostname)
            port = parsed.port
            if (parsed.scheme not in ("http", "https") or parsed.username or parsed.password
                    or parsed.path not in ("", "/") or parsed.query or parsed.fragment
                    or address.version != 4 or not any(address in ipaddress.ip_network(n) for n in
                        ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
                    or (port is not None and not 1 <= port <= 65535)):
                raise ValueError()
        except (ValueError, TypeError):
            raise AdGuardError("请使用局域网 IPv4 管理地址，例如 http://192.168.1.150:3000") from None
        if not cfg["password"]:
            if cfg["url"] != previous.get("url") or cfg["username"] != previous.get("username"):
                raise AdGuardError("更换地址或账号时请重新输入密码")
            cfg["password"] = previous.get("password", "")
        if not cfg["username"] or not cfg["password"] or len(cfg["password"]) > 512:
            raise AdGuardError("请填写 AdGuard 管理账号和密码")
        if any(ord(c) < 32 for c in cfg["username"] + cfg["password"]):
            raise AdGuardError("账号密码不能含控制字符")
        return cfg

    @staticmethod
    def get(session, cfg, path):
        # All paths are fixed by this module; no proxy, redirect, or cookie export.
        try:
            response = session.get(cfg["url"] + "/control/" + path,
                                   auth=(cfg["username"], cfg["password"]),
                                   timeout=(3, 8), allow_redirects=False)
            if response.status_code in (401, 403):
                raise AdGuardError("AdGuard 账号或密码未通过验证")
            if response.status_code != 200:
                raise AdGuardError("AdGuard 接口暂不可用（HTTP %s）" % response.status_code)
            return response.json()
        except (requests.RequestException, ValueError) as exc:
            if isinstance(exc, AdGuardError):
                raise
            raise AdGuardError("无法读取 AdGuard，请检查地址、网络或接口响应") from None

    def snapshot(self, cfg):
        with requests.Session() as session:
            session.trust_env = False
            status = self.get(session, cfg, "status")
            stats = self.get(session, cfg, "stats")
            catalog = self.get(session, cfg, "blocked_services/all")
            blocked = self.get(session, cfg, "blocked_services/get")
            filtering = self.get(session, cfg, "filtering/status")
            safety = {key: self.get(session, cfg, path).get("enabled") for key, path in
                      (("adult", "parental/status"), ("malware", "safebrowsing/status"),
                       ("search", "safesearch/status"))}
        if not all(isinstance(v, dict) for v in (status, stats, catalog, blocked)):
            raise AdGuardError("AdGuard 返回格式不兼容")
        # Do not return query logs, client IPs, top domains, rules, SVG, or credentials.
        def count(key):
            value = stats.get(key)
            return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None
        series = {key: [v if type(v) in (int, float) and math.isfinite(v) and v >= 0 else None for v in stats.get(key, [])][-90:] for key in ("dns_queries", "blocked_filtering") if isinstance(stats.get(key), list)}
        units = stats.get("time_units")
        bins = stats.get("dns_queries")
        period_hours = len(bins) * (24 if units == "days" else 1) if units in ("hours", "days") and isinstance(bins, list) else None
        return {"connected": True, "mode": "read_only", "version": str(status.get("version", ""))[:40],
                "protection_enabled": status.get("protection_enabled") is True, "filtering_enabled": filtering.get("enabled") is True, "safety": safety,
                "stats": {**series, "period_hours": period_hours, **{key: count(key) for key in ("num_dns_queries", "num_blocked_filtering",
                          "num_replaced_safebrowsing", "num_replaced_parental", "num_replaced_safesearch", "avg_processing_time")}},
                "services": [{"id": str(v.get("id", ""))[:100], "name": str(v.get("name", ""))[:120],
                              "group_id": str(v.get("group_id", ""))[:100]}
                             for v in catalog.get("blocked_services", []) if isinstance(v, dict)][:500],
                "groups": [{"id": str(v.get("id", ""))[:100], "name": str(v.get("name", ""))[:120]}
                           for v in catalog.get("groups", []) if isinstance(v, dict)][:100],
                "blocked_service_ids": [v for v in blocked.get("ids", []) if isinstance(v, str)][:500]}

    def test(self, data):
        with self.lock:
            cfg = self.validate(data, self.load())
            return self.snapshot(cfg)

    def save_verified(self, data):
        with self.lock:
            cfg = self.validate(data, self.load())
            result = self.snapshot(cfg)  # An unsuccessful test cannot replace a working configuration.
            directory = os.path.dirname(self.path)
            os.makedirs(directory, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=".adguard-", dir=directory)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(cfg, stream, ensure_ascii=False)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.chmod(temporary, 0o600)
                os.replace(temporary, self.path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            return result

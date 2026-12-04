"""Subnet scan input module: discovers devices via SNMP (v2c/v3) and maps them to models by rules"""
import asyncio
import re
from ipaddress import ip_address, ip_network
from logging import getLogger
from typing import List, Optional

from pysnmp.hlapi.v3arch.asyncio import (
    CommunityData, ContextData, ObjectIdentity, ObjectType, SnmpEngine, UdpTransportTarget, UsmUserData, get_cmd,
    usmAesCfb128Protocol, usmAesCfb256Protocol, usmDESPrivProtocol, usmHMAC192SHA256AuthProtocol,
    usmHMAC384SHA512AuthProtocol, usmHMACMD5AuthProtocol, usmHMACSHAAuthProtocol,
)

from classes.device import Device
from classes.input_module import InputModule

logger = getLogger(__name__)

SYS_DESCR = '1.3.6.1.2.1.1.1.0'
SYS_OBJECT_ID = '1.3.6.1.2.1.1.2.0'
SYS_NAME = '1.3.6.1.2.1.1.5.0'

AUTH_PROTOCOLS = {
    'md5': usmHMACMD5AuthProtocol,
    'sha': usmHMACSHAAuthProtocol,
    'sha256': usmHMAC192SHA256AuthProtocol,
    'sha512': usmHMAC384SHA512AuthProtocol,
}
PRIV_PROTOCOLS = {
    'des': usmDESPrivProtocol,
    'aes': usmAesCfb128Protocol,
    'aes256': usmAesCfb256Protocol,
}


def match_rule(rules: list, descr: str, oid: str) -> Optional[dict]:
    """Return the first rule matching sysDescr (regex, case-insensitive) or sysObjectID (prefix)"""
    for rule in rules:
        if 'match' in rule and re.search(rule['match'], descr, re.IGNORECASE):
            return rule
        if 'oid' in rule and (oid == rule['oid'] or oid.startswith(rule['oid'] + '.')):
            return rule
    return None


class Scan(InputModule):
    """Discovers devices by SNMP-scanning subnets"""

    def __init__(self, config):
        super().__init__(config)
        self.subnets = config.get('subnets', [])
        self.exclude = {ip_address(a) for a in config.get('exclude', [])}
        self.rules = config.get('rules', [])
        self.groups = config.get('groups', {})
        self.default_username = config.get('default_username', 'admin')
        self.default_password = config.get('default_password', '')
        self.timeout = config.get('timeout', 1)
        self.concurrency = config.get('concurrency', 64)
        self.auths = [CommunityData(c, mpModel=1) for c in config.get('snmp_communities', [])]
        for user in config.get('snmp_v3', []):
            self.auths.append(UsmUserData(
                user['user'],
                authKey=user.get('auth_key'),
                privKey=user.get('priv_key'),
                authProtocol=AUTH_PROTOCOLS[user.get('auth_protocol', 'sha')] if user.get('auth_key') else None,
                privProtocol=PRIV_PROTOCOLS[user.get('priv_protocol', 'aes')] if user.get('priv_key') else None,
            ))
        if not self.subnets or not self.auths:
            raise ValueError("Scan input requires 'subnets' and at least one of 'snmp_communities' / 'snmp_v3'")
        # Devices answering SNMP but matching no rule, refreshed at each get_devices() (read by the scheduler for the alert email)
        self.unknown = []
        # Devices listed by hand (no SNMP), same shape as rule results: {name, host, model, group}
        self.static = config.get('static', [])

    def _credentials(self, group: Optional[str]):
        creds = self.groups.get(group, {}) if group else {}
        return creds.get('username', self.default_username), creds.get('password', self.default_password)

    async def _probe(self, engine, sem, host: str):
        async with sem:
            target = await UdpTransportTarget.create((host, 161), timeout=self.timeout, retries=0)
            for auth in self.auths:
                err_ind, err_stat, _, var_binds = await get_cmd(
                    engine, auth, target, ContextData(),
                    ObjectType(ObjectIdentity(SYS_DESCR)), ObjectType(ObjectIdentity(SYS_OBJECT_ID)), ObjectType(ObjectIdentity(SYS_NAME)),
                )
                if not err_ind and not err_stat:
                    return host, [str(v[1]) for v in var_binds]
            return host, None

    async def _scan(self):
        engine = SnmpEngine()
        sem = asyncio.Semaphore(self.concurrency)
        hosts = [str(h) for net in self.subnets for h in ip_network(net, strict=False).hosts() if h not in self.exclude]
        try:
            return await asyncio.gather(*(self._probe(engine, sem, h) for h in hosts))
        finally:
            engine.close_dispatcher()

    def get_devices(self) -> List[Device]:
        devices = []
        self.unknown = []
        for host, values in asyncio.run(self._scan()):
            if values is None:
                continue
            descr, oid, sys_name = values
            name = sys_name.split('.')[0] or host
            # Same sysName on two devices (e.g. factory default "MikroTik") would overwrite each other's backups
            if any(d.name == name for d in devices):
                name = f"{name}_{host}"
            rule = match_rule(self.rules, descr, oid)
            if rule is None:
                logger.warning(f"Scan: {host} ({name}) answers SNMP but matches no rule: {descr[:100]!r} / {oid}")
                self.unknown.append((name, host, f"{descr} [{oid}]"))
                continue
            username, password = self._credentials(rule.get('group'))
            devices.append(Device(name=name, host=host, device_type=rule['model'], username=username, password=password))
            logger.debug(f"Scan: found {name} ({host}) model={rule['model']} group={rule.get('group')}")
        for item in self.static:
            username, password = self._credentials(item.get('group'))
            devices.append(Device(name=item['name'], host=item['host'], device_type=item['model'], username=username, password=password))
        logger.info(f"Scan found {len(devices)} devices ({len(self.static)} static), {len(self.unknown)} unknown")
        return devices

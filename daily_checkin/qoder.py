"""Qoder daily campaign status and claim protocol."""
from __future__ import annotations

import hashlib
import asyncio
import json
import os
import platform
import queue
import re
import socket
import sys
from pathlib import Path
import subprocess
import threading
import time
import uuid
from urllib.parse import quote

from buddy_agent_auth.providers.qoder.login import REALMS


def _installation():
    local = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local')
    candidates = [local / 'Programs' / 'Qoder']
    for launcher in ('Qoder Launcher', 'Launcher'):
        ini = local / 'Qoder' / launcher / 'state.ini'
        try:
            raw = ini.read_bytes()
            content = raw.decode('utf-16' if raw.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig')
            state = {}
            for line in content.splitlines():
                key, sep, value = line.partition('=')
                if sep:
                    state[key.strip().lower()] = value.strip().strip('"')
            if state.get('installdir'):
                root = Path(state['installdir'])
                executable = state.get('appexecutable', '').replace('\\', '/')
                if executable:
                    active = (root / executable).resolve()
                    if active.is_relative_to(root.resolve()) and active.is_file():
                        candidates.insert(0, active.parent)
                candidates.append(root)
        except (OSError, UnicodeError):
            continue
    for install in candidates:
        if (install / 'resources').is_dir():
            return install
    return None


def _native_identity(uid):
    install = _installation()
    if install is None:
        return None
    name = 'runtime-info.exe' if os.name == 'nt' else 'runtime-info'
    executable = install / 'resources' / 'umid' / name
    if executable.is_file():
        process = None
        try:
            process = subprocess.Popen([str(executable), '3', '--account-stdin'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding='utf-8', errors='replace', cwd=executable.parent,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            lines = queue.Queue()
            def read_lines():
                try:
                    total = 0
                    for line in iter(lambda: process.stdout.readline(1048577), ''):
                        total += len(line)
                        if total > 1048576:
                            break
                        lines.put(line)
                finally:
                    lines.put(None)
            reader = threading.Thread(target=read_lines, daemon=True)
            reader.start()
            process.stdin.write(json.dumps({'account': uid}) + '\n')
            process.stdin.close()
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                line = lines.get(timeout=max(0.01, deadline - time.monotonic()))
                if line is None or len(line) > 1048576:
                    break
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                if isinstance(value, dict):
                    fields = {key: value.get(key, '').strip() if isinstance(value.get(key), str) else ''
                              for key in ('machineToken', 'machineType', 'machineCode')}
                    if all(len(field) <= 4096 and re.fullmatch(r'[\x21-\x7e](?:[\x20-\x7e]*[\x21-\x7e])?', field) for field in fields.values()):
                        return fields
        except (OSError, UnicodeError, subprocess.SubprocessError, queue.Empty):
            pass
        finally:
            if process is not None:
                try:
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    pass
    return None


def _desktop_info():
    install = _installation()
    version = None
    if install:
        try:
            version = json.loads((install / 'resources' / 'build-manifest.json').read_text(encoding='utf-8')).get('productVersion')
        except (OSError, ValueError, AttributeError):
            pass
    if sys.platform == 'win32':
        appdata = Path(os.environ.get('APPDATA') or Path.home() / 'AppData' / 'Roaming')
    elif sys.platform == 'darwin':
        appdata = Path.home() / 'Library' / 'Application Support'
    else:
        appdata = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    try:
        machine_id = (appdata / 'com.qoder.app.stable' / 'auth.machine-id').read_text(encoding='utf-8').strip()
        if not re.fullmatch(r'[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}', machine_id, re.I):
            machine_id = None
    except (OSError, ValueError, AttributeError):
        machine_id = None
    arch = {'AMD64': 'x86_64', 'x86_64': 'x86_64', 'arm64': 'aarch64', 'aarch64': 'aarch64'}.get(platform.machine(), platform.machine())
    os_name = {'win32': 'win32', 'darwin': 'darwin', 'linux': 'linux'}.get(sys.platform, sys.platform)
    hostname = socket.gethostname().strip()
    if not re.fullmatch(r'[\x21-\x7e](?:[\x20-\x7e]*[\x21-\x7e])?', hostname):
        digest = hashlib.sha256(hostname.encode('utf-8')).hexdigest()[:8]
        clean = re.sub(r'-{2,}', '-', re.sub(r'[^\x21-\x7e]+', '-', hostname)).strip('-')
        hostname = f'{clean or "unknown"}-{digest}' if hostname else ''
    if len(hostname) > 96:
        hostname = hostname[:87].rstrip('- ') + '-' + hashlib.sha256(hostname.encode('utf-8')).hexdigest()[:8]
    return {'version': version, 'machineId': machine_id, 'machineOs': f'{arch}_{os_name}', 'hostname': hostname}


def _headers(account, region='cn', identity=None, desktop=None):
    uid = account['uid']
    website = REALMS[region]['website']
    derive = lambda salt: hashlib.md5(f'{salt}:{uid}'.encode()).hexdigest()
    headers = {'Authorization': 'Bearer ' + account['token'], 'User-Agent': 'Qoder',
            'Accept': 'application/json, text/plain, */*', 'Content-Type': 'application/json',
            'X-Request-ID': str(uuid.uuid4()), 'X-Machine-ID': derive('machine'),
            'X-Session-ID': derive('session'), 'Origin': website, 'Referer': website + '/',
            'cosy-clienttype': '10', 'cosy-version': '0.4.3'}
    if region == 'global':
        desktop = desktop or {}
        headers = {'Authorization': 'Bearer ' + account['token'], 'User-Agent': 'Qoder',
                   'Accept': 'application/json', 'X-Request-ID': str(uuid.uuid4()), 'cosy-clienttype': '10'}
        for name, value in (('cosy-version', desktop.get('version')), ('cosy-machineos', desktop.get('machineOs')),
                            ('cosy-machinehostname', desktop.get('hostname')), ('cosy-machineid', desktop.get('machineId'))):
            if isinstance(value, str) and value and value.isascii() and all(32 <= ord(c) <= 126 for c in value):
                headers[name] = value
        if identity:
            for name, key in (('cosy-machinetoken', 'machineToken'), ('cosy-machinetype', 'machineType'), ('cosy-machinecode', 'machineCode')):
                value = identity.get(key)
                if isinstance(value, str) and value and value.isascii() and all(32 <= ord(c) <= 126 for c in value):
                    headers[name] = value
    elif identity:
        headers.update({'cosy-machineid': derive('machine'), 'cosy-machinetoken': identity['machineToken'],
                        'cosy-machinetype': identity['machineType'], 'cosy-machinecode': identity['machineCode'],
                        'cosy-machineos': 'x86_64_win32', 'cosy-machinehostname': 'DESKTOP-QODER'})
    return headers


def _daily(item, now):
    if not isinstance(item, dict) or (item.get('benefit') is not None and not isinstance(item['benefit'], dict)):
        return False
    if str((item.get('benefit') or {}).get('kind', '')).upper() not in ('', 'CREDITS'):
        return False
    start, end = item.get('startAt', 0), item.get('endAt', 0)
    start = start if isinstance(start, (int, float)) else 0
    end = end if isinstance(end, (int, float)) else 0
    if (start and now < start) or (end and now >= end):
        return False
    text = str(item.get('campaignKey', '')).lower()
    description = ''
    for placement in item.get('placements', []) if isinstance(item.get('placements', []), list) else []:
        if isinstance(placement, dict):
            content = placement.get('content')
            if isinstance(content, dict):
                for lang in ('zh', 'en'):
                    entry = content.get(lang)
                    if isinstance(entry, dict):
                        description += ' ' + str(entry.get('title') or '') + ' ' + str(entry.get('description') or '')
    description = description.lower()
    if any(word in description for word in ('限时体验', '首购', '体验包', '新人', '新手', '升级包', 'trial', 'welcome', 'experience', 'promo', 'package')):
        return False
    return any(word in text or word in description for word in ('每天', '每日', '签到', '打卡', 'daily', 'checkin', 'check-in', 'check in', 'everyday', 'every day')) or (start > 0 and 0 < end - start <= 90000)


async def refresh(account, client, region='cn'):
    realm = REALMS[region]
    token = account.get('refresh_token', '')
    if not isinstance(token, str) or not token.startswith('drt-'):
        raise ValueError('需要重新登录 Qoder 账号')
    response = await client.post(realm['openapi'] + '/api/v1/deviceToken/refresh', json={'refresh_token': token}, headers={'User-Agent': realm['user_agent']})
    if response.status_code == 415:
        response = await client.post(realm['openapi'] + '/api/v1/deviceToken/refresh', data={'refresh_token': token}, headers={'User-Agent': realm['user_agent']})
    response.raise_for_status()
    data = response.json()
    access = data.get('token') or data.get('device_token')
    if not isinstance(access, str) or not access:
        raise ValueError('Qoder 令牌刷新响应无效')
    return {**account, 'token': access, 'refresh_token': data.get('refresh_token') or token}


async def checkin(account, client, claim=False, region='cn'):
    realm = REALMS[region]
    identity = await asyncio.to_thread(_native_identity, account['uid']) if region == 'global' else None
    desktop = await asyncio.to_thread(_desktop_info) if region == 'global' else None
    headers = _headers(account, region, identity, desktop)
    missing = []
    if region == 'global':
        if not identity:
            missing.append('未取得 Qoder 国际版客户端机器身份')
        if not desktop.get('machineId'):
            missing.append('未取得桌面机器 ID')
        if not desktop.get('version'):
            missing.append('未取得客户端版本')
    hint = '；' + '、'.join(missing) + '，活动可能被过滤' if missing else ''
    response = await client.get(realm['openapi'] + '/sash/api/v1/me/campaigns', headers=headers)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get('campaigns'), list):
        raise ValueError('Qoder 活动列表响应无效')
    if payload.get('showCampaign') is False:
        return {'status': 'unknown', 'message': '上游未显示活动，无法判断签到状态' + hint}
    daily = [item for item in payload['campaigns'] if _daily(item, time.time())]
    if not daily:
        return {'status': 'unknown', 'message': '未发现每日签到活动' + hint}
    eligible = [item for item in daily if str(item.get('claimStatus', '')).upper() == 'CLAIMABLE'
                and item.get('actionType', '') in ('', 'CLAIM_BENEFIT') and item.get('campaignId')]
    if not eligible:
        if any(str(item.get('claimStatus', '')).upper() == 'CLAIMED' for item in daily):
            return {'status': 'checked', 'message': '今日已领取'}
        return {'status': 'unknown', 'message': '每日活动当前不可领取'}
    if not claim:
        return {'status': 'unchecked', 'message': '今日可领取'}
    for item in eligible:
        campaign_id = quote(str(item['campaignId']), safe='')
        result = await client.post(realm['openapi'] + f'/sash/api/v1/me/campaigns/{campaign_id}/claim', headers=headers, json={})
        if result.status_code == 409:
            try:
                conflict = result.json()
            except ValueError:
                conflict = {}
            if isinstance(conflict, dict) and str(conflict.get('errorCode', '')).upper() in ('ALREADY_CLAIMED', 'REPLAYED'):
                continue
            return {'status': 'unknown', 'message': '活动领取冲突，上游未确认已领取'}
        result.raise_for_status()
        body = result.json()
        if not isinstance(body, dict) or body.get('success') is False or body.get('failureCode'):
            return {'status': 'unknown', 'message': '上游未确认领取成功'}
        status = str(body.get('status', '')).upper()
        if not body.get('replayed') and status not in ('CLAIMED', 'GRANTED', 'SUCCESS'):
            return {'status': 'unknown', 'message': '上游未确认领取成功'}
    return {'status': 'checked', 'message': '领取成功或上游确认已领取'}

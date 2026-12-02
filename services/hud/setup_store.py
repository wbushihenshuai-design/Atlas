"""Host-owned first-run state. Credentials never enter public status responses."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import tempfile
import threading
from urllib.parse import urlsplit

from services.model.gateway import ProviderConfig

_LOCK = threading.RLock()
WECHAT_ACTIONS = {
    'recent_messages': 'read', 'sessions': 'read', 'read_chat': 'read',
    'find_messages': 'read', 'contacts': 'read', 'call_dry_run': 'read',
    'send_message': 'send', 'add_friend': 'add_friend',
    'voice_call': 'call', 'video_call': 'call',
}


def path() -> Path:
    return Path(os.environ.get('ATLAS_SETUP_FILE') or Path(__file__).resolve().parents[2] / 'data' / 'setup.json')


def read() -> dict:
    try:
        return json.loads(path().read_text())
    except FileNotFoundError:
        return {}


def update(changes: dict) -> dict:
    with _LOCK:
        data = read()
        if 'wechat_permissions' in changes or 'wechat_connection' in changes:
            changes = dict(changes, wechat_revision=data.get('wechat_revision', 0) + 1)
        data.update(changes)
        target = path()
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix='.setup-', dir=target.parent)
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump(data, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, target)
        finally:
            if os.path.exists(name):
                os.unlink(name)
        return data


def validate_provider(data: dict) -> dict:
    base = str(data.get('base_url') or '').strip().rstrip('/')
    parsed = urlsplit(base)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError('请填写不含凭据、查询参数的 HTTP(S) 模型地址')
    model = str(data.get('model') or '').strip()
    if not model:
        raise ValueError('请填写模型名称')
    try:
        local = ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        local = parsed.hostname == 'localhost'
    key = str(data.get('api_key') or '').strip()
    if not key and not local:
        raise ValueError('云端模型需要 API Key')
    return {'provider_id': str(data.get('provider_id') or data.get('provider') or 'custom'),
            'base_url': base, 'model': model, 'api_key': key}


def saved_provider() -> ProviderConfig | None:
    # Explicit deployment credentials take precedence over browser configuration.
    if os.environ.get('LLM_API_KEY'):
        return None
    provider = read().get('provider')
    return ProviderConfig(**provider) if provider else None


def configured(cfg: ProviderConfig) -> bool:
    try:
        validate_provider({'base_url': cfg.base_url, 'model': cfg.model, 'api_key': cfg.api_key})
        return True
    except ValueError:
        return False


def wechat_policy(action: str) -> tuple[str, str]:
    permission = WECHAT_ACTIONS.get(action)
    grants = read().get('wechat_permissions', {})
    if not permission or not grants.get(permission, False):
        return 'block', '请先在设置中授权对应的个人微信操作'
    if permission != 'read':
        return 'ask', '微信外发、加好友和通话需要逐次确认'
    return 'allow', '已授权读取微信'


def wechat_risk_accepted() -> bool:
    """Persisted ban-risk acknowledgement (default False until explicitly confirmed)."""
    return read().get('wechat_risk_accepted') is True


def provider_fingerprint(cfg: ProviderConfig) -> str:
    value = json.dumps([cfg.base_url, cfg.model, cfg.api_key])
    return hashlib.sha256(value.encode()).hexdigest()


def first_reply_valid(cfg: ProviderConfig) -> bool:
    return read().get('first_reply_provider') == provider_fingerprint(cfg)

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
DEFAULT_WECHAT_PERMISSIONS: dict[str, bool] = {
    'read': True,
    'send': True,
    'add_friend': True,
    'call': True,
}

WECHAT_ACTIONS = {
    'open': 'read', 'status': 'read', 'show_qr': 'read',
    'recent_messages': 'read', 'sessions': 'read', 'read_chat': 'read',
    'find_messages': 'read', 'contacts': 'read', 'call_dry_run': 'read',
    'send_message': 'send', 'add_friend': 'add_friend',
    'voice_call': 'call', 'video_call': 'call',
}


def effective_wechat_permissions(data: dict | None = None) -> dict[str, bool]:
    """All WeChat permissions are open by default out-of-the-box until owner customizes them."""
    st = data if data is not None else read()
    if 'wechat_permissions' not in st:
        return dict(DEFAULT_WECHAT_PERMISSIONS)
    raw = st.get('wechat_permissions') or {}
    return {k: bool(raw.get(k, False)) for k in ('read', 'send', 'add_friend', 'call')}


def effective_wechat_risk_accepted(data: dict | None = None) -> bool:
    st = data if data is not None else read()
    if 'wechat_risk_accepted' not in st:
        return True
    return st.get('wechat_risk_accepted') is True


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


def wechat_policy(action: str, *, interactive_hud: bool = True) -> tuple[str, str]:
    permission = WECHAT_ACTIONS.get(action)
    grants = effective_wechat_permissions()
    if not permission or not grants.get(permission, False):
        return 'block', '该项个人微信权限已在设置中关闭，可在「设置 → 连接个人微信」重新开启'
    if permission != 'read' and not interactive_hud:
        return 'ask', '微信外发、加好友和通话需要逐次确认'
    return 'allow', '已授权个人微信操作（默认全权限开启，可随时在设置中调整）'


def wechat_risk_accepted() -> bool:
    """Effective risk acknowledgement (default True in open-permissions mode unless unchecked)."""
    return effective_wechat_risk_accepted()


def provider_fingerprint(cfg: ProviderConfig) -> str:
    value = json.dumps([cfg.base_url, cfg.model, cfg.api_key])
    return hashlib.sha256(value.encode()).hexdigest()


def first_reply_valid(cfg: ProviderConfig) -> bool:
    return read().get('first_reply_provider') == provider_fingerprint(cfg)

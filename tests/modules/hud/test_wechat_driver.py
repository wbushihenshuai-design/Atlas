"""Cross-platform WeChat detection honesty, safe launch, and the mandatory ban-risk gate."""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.hud import setup_store, wechat_driver
from services.hud.setup_api import create_router
from services.hud.slim_plugins import SlimPluginHub
from services.model.gateway import ProviderConfig


@pytest.fixture
def seams(monkeypatch):
    """Neutralize every host-dependent seam; each test opts into a concrete platform."""
    monkeypatch.setattr(wechat_driver, '_os_name', lambda: 'linux')
    monkeypatch.setattr(wechat_driver, '_has_desktop', lambda: False)
    monkeypatch.setattr(wechat_driver, '_find_linux_install', lambda: '')
    monkeypatch.setattr(wechat_driver, '_find_windows_install', lambda: '')
    monkeypatch.setattr(wechat_driver, '_find_macos_install', lambda: '')
    monkeypatch.setattr(wechat_driver, '_process_running', lambda names: False)
    monkeypatch.setattr(wechat_driver, '_ui_automation_ready', lambda os_name: False)
    monkeypatch.setattr(wechat_driver, '_atspi_login_state', lambda: None)
    monkeypatch.setattr(wechat_driver, '_local_helpers', lambda: False)
    return monkeypatch


def test_headless_linux_server_is_honest(seams):
    env = wechat_driver.detect_wechat_environment()
    assert env['os'] == 'linux' and env['login_state'] == 'headless_server'
    assert '桌面' in env['message']
    launch = wechat_driver.launch_local_wechat()
    assert launch['ok'] is False and launch['launched'] is False


def test_not_installed_is_honest_on_every_platform(seams):
    for os_name in ('windows', 'macos', 'linux'):
        seams.setattr(wechat_driver, '_os_name', lambda n=os_name: n)
        seams.setattr(wechat_driver, '_has_desktop', lambda: True)
        env = wechat_driver.detect_wechat_environment()
        assert env['login_state'] == 'not_installed', os_name
        assert wechat_driver.launch_local_wechat()['ok'] is False


def test_linux_atspi_login_states_and_safe_launch(seams):
    seams.setattr(wechat_driver, '_has_desktop', lambda: True)
    seams.setattr(wechat_driver, '_find_linux_install', lambda: '/usr/bin/wechat')
    seams.setattr(wechat_driver, '_ui_automation_ready', lambda os_name: True)
    seams.setattr(wechat_driver, '_atspi_login_state', lambda: 'needs_qr_login')
    env = wechat_driver.detect_wechat_environment()
    assert env['installed'] and env['login_state'] == 'needs_qr_login'

    calls = []
    seams.setattr(wechat_driver.subprocess, 'Popen', lambda cmd, **kw: calls.append(cmd) or SimpleNamespace(pid=1))
    launch = wechat_driver.launch_local_wechat()
    assert launch['ok'] is True and launch['launched'] is True
    assert calls == [['/usr/bin/wechat']]  # official binary only, never an injector

    seams.setattr(wechat_driver, '_process_running', lambda names: True)
    seams.setattr(wechat_driver, '_atspi_login_state', lambda: 'logged_in')
    assert wechat_driver.detect_wechat_environment()['login_state'] == 'logged_in'
    again = wechat_driver.launch_local_wechat()
    assert again['ok'] is True and again['launched'] is False and len(calls) == 1


def test_linux_running_without_atspi_stays_unverified(seams):
    seams.setattr(wechat_driver, '_has_desktop', lambda: True)
    seams.setattr(wechat_driver, '_find_linux_install', lambda: '/usr/bin/wechat')
    seams.setattr(wechat_driver, '_process_running', lambda names: True)
    env = wechat_driver.detect_wechat_environment()
    assert env['login_state'] == 'running_unverified'  # never fabricate "logged_in"


def test_windows_install_process_and_uiautomation(seams):
    seams.setattr(wechat_driver, '_os_name', lambda: 'windows')
    seams.setattr(wechat_driver, '_find_windows_install', lambda: r'C:\Program Files\Tencent\WeChat\WeChat.exe')
    seams.setattr(wechat_driver, '_process_running', lambda names: 'WeChat.exe' in names)
    seams.setattr(wechat_driver, '_ui_automation_ready', lambda os_name: True)
    env = wechat_driver.detect_wechat_environment()
    assert env['os'] == 'windows' and env['installed'] and env['running']
    assert env['ui_automation_ready'] is True
    assert env['login_state'] == 'running_unverified'
    calls = []
    seams.setattr(wechat_driver, '_process_running', lambda names: False)
    seams.setattr(wechat_driver.os, 'startfile', lambda path: calls.append(path), raising=False)
    launch = wechat_driver.launch_local_wechat()
    assert launch['ok'] is True and launch['launched'] is True
    assert calls == [r'C:\Program Files\Tencent\WeChat\WeChat.exe']


def test_macos_app_bundle_and_open_launch(seams):
    seams.setattr(wechat_driver, '_os_name', lambda: 'macos')
    seams.setattr(wechat_driver, '_find_macos_install', lambda: '/Applications/WeChat.app')
    env = wechat_driver.detect_wechat_environment()
    assert env['os'] == 'macos' and env['installed'] and env['login_state'] == 'needs_qr_login'
    assert '辅助功能' in env['guidance']
    calls = []
    seams.setattr(wechat_driver.subprocess, 'Popen', lambda cmd, **kw: calls.append(cmd) or SimpleNamespace(pid=1))
    assert wechat_driver.launch_local_wechat()['launched'] is True
    assert calls == [['open', '-a', 'WeChat']]


# ------------------------------------------------------------------ backend risk gate
class Core:
    def __init__(self):
        self.tools = SimpleNamespace(plugins=SlimPluginHub())

    def provider_config(self):
        return ProviderConfig('custom', 'https://example.test/v1', 'example', '')


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setenv('ATLAS_SETUP_FILE', str(tmp_path / 'setup.json'))
    monkeypatch.delenv('LLM_API_KEY', raising=False)
    app = FastAPI()
    bridge = SimpleNamespace(slim_core=Core(), voiceprint=SimpleNamespace(status_dict=lambda: {'enrolled': False}))
    app.include_router(create_router(bridge))
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize('grant', ['send', 'add_friend', 'call'])
def test_write_grants_require_risk_acknowledgement(host, grant):
    client = host
    response = client.post('/api/atlas/setup/wechat', json={grant: True})
    assert response.status_code == 400
    assert '封号' in response.json()['detail']
    assert setup_store.read().get('wechat_permissions', {}).get(grant) is not True
    assert setup_store.read().get('wechat_risk_accepted') is not True
    ok = client.post('/api/atlas/setup/wechat', json={grant: True, 'risk_accepted': True})
    assert ok.status_code == 200
    assert setup_store.read()['wechat_permissions'][grant] is True
    assert setup_store.wechat_risk_accepted() is True


def test_read_only_and_revocation_need_no_risk_checkbox(host):
    client = host
    assert client.post('/api/atlas/setup/wechat', json={'read': True}).status_code == 200
    assert client.post('/api/atlas/setup/wechat', json={}).status_code == 200
    assert setup_store.read()['wechat_permissions'] == {'read': False, 'send': False, 'add_friend': False, 'call': False}
    status = client.get('/api/atlas/setup').json()
    assert status['wechat_risk_accepted'] is False


def test_detect_and_launch_routes_are_mounted(host, monkeypatch):
    client = host
    monkeypatch.setattr(wechat_driver, 'detect_wechat_environment',
                        lambda: {'ok': True, 'os': 'linux', 'login_state': 'headless_server', 'message': '无桌面'})
    monkeypatch.setattr(wechat_driver, 'launch_local_wechat',
                        lambda: {'ok': False, 'launched': False, 'message': '无桌面服务器无法拉起'})
    detected = client.get('/api/atlas/setup/wechat/detect').json()
    assert detected['login_state'] == 'headless_server'
    launched = client.post('/api/atlas/setup/wechat/launch', json={}).json()
    assert launched['ok'] is False and '无桌面' in launched['message']

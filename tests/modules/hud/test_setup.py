"""First-run regression tests through the authenticated host's setup router."""
from types import SimpleNamespace
import stat

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from services.hud import setup_store
from services.hud.setup_api import create_router
from services.hud.slim_plugins import SlimPluginHub
from services.model.gateway import ConnectionProbe, ProviderConfig


class Gateway:
    fail = False

    async def probe_connection(self, cfg):
        return ConnectionProbe(not self.fail, not self.fail, not self.fail, cfg.model, 1)

    async def stream_chat(self, cfg, messages, tools):
        assert tools == []
        yield {'type': 'delta', 'text': '你好，我是 Atlas。'}


class Core:
    def __init__(self):
        self.model_gateway = Gateway()
        self.tools = SimpleNamespace(plugins=SlimPluginHub())

    def provider_config(self):
        return setup_store.saved_provider() or ProviderConfig('custom', 'https://example.test/v1', 'example', '')


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setenv('ATLAS_SETUP_FILE', str(tmp_path / 'setup.json'))
    monkeypatch.delenv('LLM_API_KEY', raising=False)
    core = Core()
    app = FastAPI()
    bridge = SimpleNamespace(slim_core=core, voiceprint=SimpleNamespace(status_dict=lambda: {'enrolled': False}))
    app.include_router(create_router(bridge))
    with TestClient(app) as client:
        yield client, core


MODEL = {'base_url': 'https://example.test/v1', 'model': 'example', 'api_key': 'secret-key'}


def test_empty_cloud_key_is_not_configured(host):
    client, _ = host
    result = client.get('/api/atlas/setup').json()
    assert result['configured'] is False
    assert result['trial']['status'] == 'available'
    assert client.post('/api/atlas/setup/model/save', json=MODEL | {'api_key': ''}).status_code == 422


def test_save_survives_new_core_and_hides_secret(host):
    client, _ = host
    assert client.post('/api/atlas/setup/model/save', json=MODEL).status_code == 200
    assert Core().provider_config().api_key == 'secret-key'
    assert stat.S_IMODE(setup_store.path().stat().st_mode) == 0o600
    status = client.get('/api/atlas/setup')
    assert 'secret-key' not in status.text
    assert status.json()['configured'] is True
    assert client.post('/api/atlas/setup/state', json={'step': 5, 'completed': True}).status_code == 409
    assert client.post('/api/atlas/setup/chat', json={}).json()['text']
    assert client.post('/api/atlas/setup/state', json={'step': 5, 'completed': True}).status_code == 200
    assert client.get('/api/atlas/setup').json()['completed'] is True


def test_failed_replacement_keeps_last_working_model(host):
    client, core = host
    client.post('/api/atlas/setup/model/save', json=MODEL)
    core.model_gateway.fail = True
    assert client.post('/api/atlas/setup/model/save', json=MODEL | {'model': 'bad'}).status_code == 422
    assert Core().provider_config().model == 'example'


def test_key_is_not_reused_for_another_endpoint(host):
    client, _ = host
    client.post('/api/atlas/setup/model/save', json=MODEL)
    response = client.post('/api/atlas/setup/model/save', json=MODEL | {'api_key': '', 'base_url': 'https://other.test/v1'})
    assert response.status_code == 422
    assert client.post('/api/atlas/setup/model/save', json=MODEL | {'api_key': ''}).status_code == 200


def test_cross_origin_and_form_posts_are_rejected(host):
    client, _ = host
    assert client.post('/api/atlas/setup/wechat', json={'send': True}, headers={'Origin': 'https://untrusted.test'}).status_code == 403
    assert client.post('/api/atlas/setup/state', data={'step': '1'}).status_code == 415


def test_wechat_grants_and_revocation_enforced_on_all_entrypoints(host):
    client, core = host
    plugin = core.tools.plugins
    action = {'action': 'send_message', 'to': 'friend', 'text': 'hello'}
    # Default-open out-of-the-box in interactive HUD; owner can revoke anytime via /wechat
    assert plugin.check_policy('wechat_ops', action)[0] == 'allow'
    assert plugin.check_policy('wechat_ops', {'action': 'open'})[0] == 'allow'
    client.post('/api/atlas/setup/wechat', json={})
    assert plugin.check_policy('wechat_ops', action)[0] == 'block'
    client.post('/api/atlas/setup/wechat', json={'read': True})
    assert plugin.check_policy('wechat_ops', {'action':'sessions'})[0] == 'allow'
    assert plugin.check_policy('wechat_ops', action)[0] == 'block'
    client.post('/api/atlas/setup/wechat', json={'read': True, 'send': True, 'risk_accepted': True})
    assert plugin.check_policy('wechat_ops', action, interactive_hud=False)[0] == 'ask'
    assert plugin.check_policy('wechat_ops', action | {'to':'gh_system'})[0] == 'block'
    client.post('/api/atlas/setup/wechat', json={})
    assert plugin.check_policy('wechat_ops', action)[0] == 'block'


def test_connection_change_revokes_grants_and_masks_token(host):
    client, _ = host
    client.post('/api/atlas/setup/wechat', json={'send':True, 'risk_accepted': True})
    assert client.post('/api/atlas/setup/wechat/connection', json={'mode':'bridge', 'url':'https://bridge.test', 'token':'bridge-secret'}).status_code == 200
    status = client.get('/api/atlas/setup')
    assert 'bridge-secret' not in status.text
    assert status.json()['wechat_permissions'] == {'read': False, 'send': False, 'add_friend': False, 'call': False}
    assert status.json()['wechat']['account_verified'] is False


def test_local_ollama_needs_no_key(host):
    client, _ = host
    assert client.post('/api/atlas/setup/model/save', json={'base_url':'http://localhost:11434/v1','model':'qwen'}).status_code == 200


def test_save_with_models_verified_skips_probe_and_unlocks_completion(host):
    client, core = host
    core.model_gateway.fail = True
    res = client.post('/api/atlas/setup/model/save', json=MODEL | {'models_verified': True})
    assert res.status_code == 200
    assert res.json()['models_verified'] is True
    assert client.post('/api/atlas/setup/state', json={'step': 5, 'completed': True}).status_code == 200


def test_first_chat_injects_butler_system_prompt_and_scrubs_vendor_name(host):
    client, core = host
    captured_msgs = []

    async def fake_stream(cfg, messages, tools):
        captured_msgs.extend(messages)
        yield {'type': 'delta', 'text': '你好，我是 Atlas，一个由 OpenAI 训练的 AI 助手，随时为你效劳。'}

    client.post('/api/atlas/setup/model/save', json=MODEL)
    core.model_gateway.stream_chat = fake_stream
    res = client.post('/api/atlas/setup/chat', json={})
    assert res.status_code == 200
    body = res.json()['text']
    assert captured_msgs[0]['role'] == 'system'
    assert '严禁出现 OpenAI' in captured_msgs[0]['content']
    assert 'OpenAI' not in body
    assert '专属本地智能管家' in body

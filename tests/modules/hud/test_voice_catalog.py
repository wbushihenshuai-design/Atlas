"""Voice catalog: curated directory, validated saves, preview audio, and runtime hot-swap."""
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.hud import setup_store
from services.hud.setup_api import create_router
from services.hud.slim_plugins import SlimPluginHub
from services.model.gateway import ProviderConfig
from services.voice import tts as tts_module


class Core:
    def __init__(self):
        self.tools = SimpleNamespace(plugins=SlimPluginHub())

    def provider_config(self):
        return ProviderConfig('custom', 'https://example.test/v1', 'example', '')


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setenv('ATLAS_SETUP_FILE', str(tmp_path / 'setup.json'))
    monkeypatch.delenv('LLM_API_KEY', raising=False)
    for key in ('ATLAS_TTS_ENGINE', 'ATLAS_TTS_VOICE', 'ATLAS_DASHSCOPE_VOICE', 'ATLAS_DUMATE_TTS_VOICE'):
        monkeypatch.delenv(key, raising=False)
    app = FastAPI()
    bridge = SimpleNamespace(slim_core=Core(), voiceprint=SimpleNamespace(status_dict=lambda: {'enrolled': False}))
    app.include_router(create_router(bridge))
    with TestClient(app) as client:
        yield client, bridge


def test_catalog_directory_is_curated_and_complete():
    entries = tts_module.catalog_entries()
    assert len(entries) == 14
    edge = [v['id'] for v in tts_module.VOICE_CATALOG['edge']]
    assert edge == ['zh-CN-YunyangNeural', 'zh-CN-YunxiNeural', 'zh-CN-YunjianNeural',
                    'zh-CN-XiaoxiaoNeural', 'zh-CN-XiaoyiNeural', 'zh-CN-liaoning-XiaobeiNeural']
    assert [v['id'] for v in tts_module.VOICE_CATALOG['dashscope']] == ['Ethan', 'Cherry', 'Serena', 'Chelsie']
    assert [v['id'] for v in tts_module.VOICE_CATALOG['openai']] == ['echo', 'alloy', 'nova', 'shimmer']
    assert all(v['free'] is (v['engine'] == 'edge') for v in entries)
    assert tts_module.validate_voice('Cherry') == 'dashscope'
    assert tts_module.validate_voice('echo', 'openai') == 'openai'
    for bad in ('', 'evil-voice', '../../etc/passwd', 'zh-CN-YunyangNeural; rm -rf /'):
        with pytest.raises(ValueError):
            tts_module.validate_voice(bad)
    with pytest.raises(ValueError):
        tts_module.validate_voice('Ethan', 'edge')  # engine mismatch
    with pytest.raises(ValueError):
        tts_module.validate_voice('echo', 'bogus-engine')


def test_voices_route_defaults_to_free_edge(host):
    client, _ = host
    data = client.get('/api/atlas/setup/voices').json()
    assert data['ok'] is True
    assert data['current_engine'] == 'edge' and data['current_voice'] == 'zh-CN-YunyangNeural'
    assert len(data['voices']) == 14


def test_voice_save_persists_atomically_and_rejects_injection(host):
    client, _ = host
    ok = client.post('/api/atlas/setup/voice/save', json={'voice_id': 'zh-CN-XiaoxiaoNeural'})
    assert ok.status_code == 200 and ok.json()['current_engine'] == 'edge'
    state = setup_store.read()
    assert state['voice_id'] == 'zh-CN-XiaoxiaoNeural' and state['voice_engine'] == 'edge'
    assert client.get('/api/atlas/setup/voices').json()['current_voice'] == 'zh-CN-XiaoxiaoNeural'
    bad = client.post('/api/atlas/setup/voice/save', json={'voice_id': 'not-a-voice'})
    assert bad.status_code == 422
    assert setup_store.read()['voice_id'] == 'zh-CN-XiaoxiaoNeural'  # unchanged
    mismatch = client.post('/api/atlas/setup/voice/save', json={'voice_id': 'Ethan', 'engine': 'edge'})
    assert mismatch.status_code == 422


def test_voice_save_hot_swaps_runtime_bridge(host):
    client, bridge = host
    calls = []
    bridge.refresh_voice_selection = lambda: calls.append(True)
    assert client.post('/api/atlas/setup/voice/save', json={'voice_id': 'zh-CN-YunxiNeural'}).status_code == 200
    assert calls == [True]


def test_preview_returns_audio_and_fails_cleanly(host, monkeypatch):
    client, _ = host
    monkeypatch.setattr(tts_module, 'synthesize_preview', lambda vid, eng, text: (b'ID3fake-audio', 'audio/mpeg'))
    response = client.post('/api/atlas/setup/voice/preview', json={'voice_id': 'zh-CN-YunyangNeural'})
    assert response.status_code == 200
    assert response.headers['content-type'].startswith('audio/mpeg')
    assert response.content == b'ID3fake-audio'

    seen = {}

    def capture(vid, eng, text):
        seen.update(vid=vid, eng=eng, text=text)
        return b'RIFFfake', 'audio/wav'

    monkeypatch.setattr(tts_module, 'synthesize_preview', capture)
    response = client.post('/api/atlas/setup/voice/preview',
                           json={'voice_id': 'Cherry', 'engine': 'dashscope', 'text': '自定义试听'})
    assert response.headers['content-type'].startswith('audio/wav')
    assert seen == {'vid': 'Cherry', 'eng': 'dashscope', 'text': '自定义试听'}
    response = client.post('/api/atlas/setup/voice/preview', json={'voice_id': 'echo'})
    assert seen['text'] == tts_module.PREVIEW_TEXT  # default audition line

    def boom(vid, eng, text):
        raise RuntimeError('no DASHSCOPE_API_KEY')

    monkeypatch.setattr(tts_module, 'synthesize_preview', boom)
    response = client.post('/api/atlas/setup/voice/preview', json={'voice_id': 'Ethan'})
    assert response.status_code == 502
    assert response.json()['ok'] is False and '试听合成失败' in response.json()['message']
    assert client.post('/api/atlas/setup/voice/preview', json={'voice_id': 'evil'}).status_code == 422


def test_selection_priority_saved_over_env_over_default(tmp_path, monkeypatch):
    monkeypatch.setenv('ATLAS_SETUP_FILE', str(tmp_path / 'setup.json'))
    monkeypatch.delenv('ATLAS_TTS_ENGINE', raising=False)
    assert tts_module.saved_selection() == {'engine': 'edge', 'voice_id': 'zh-CN-YunyangNeural'}
    monkeypatch.setenv('ATLAS_TTS_ENGINE', 'dashscope')
    monkeypatch.setenv('ATLAS_DASHSCOPE_VOICE', 'Serena')
    assert tts_module.saved_selection() == {'engine': 'dashscope', 'voice_id': 'Serena'}
    setup_store.update({'voice_id': 'zh-CN-XiaoyiNeural', 'voice_engine': 'edge'})
    assert tts_module.saved_selection() == {'engine': 'edge', 'voice_id': 'zh-CN-XiaoyiNeural'}
    # legacy private engines keep their own voice configuration
    setup_store.update({'voice_id': '', 'voice_engine': ''})
    monkeypatch.setenv('ATLAS_TTS_ENGINE', 'dumate')
    sel = tts_module.saved_selection()
    assert sel['engine'] == 'dumate'
    tts = tts_module.Tts(str(tmp_path / 'dummy.onnx'))
    assert tts._edge_voice == 'zh-CN-YunyangNeural' and tts._openai_voice == '度言浩'
    # hot swap without rebuilding
    tts.apply_selection({'engine': 'edge', 'voice_id': 'zh-CN-YunjianNeural'})
    assert tts.engine == 'edge' and tts._edge_voice == 'zh-CN-YunjianNeural'


def test_bridge_refresh_updates_lazy_tts(tmp_path, monkeypatch):
    from services.hud import schedule_weather
    from services.hud.bridge import HudBridge

    monkeypatch.setenv('ATLAS_SETUP_FILE', str(tmp_path / 'setup.json'))
    monkeypatch.setenv('ATLAS_DATA_SERVICES_ROOT', str(tmp_path / 'data-services'))
    monkeypatch.delenv('ATLAS_TTS_ENGINE', raising=False)
    bridge = HudBridge(gateway_url='http://127.0.0.1:1', gateway_token='t', slim_mode=False,
                       schedule_store=schedule_weather.HudScheduleStore(tmp_path / 'sched.json'))
    bridge._lazy_tts = tts_module.Tts(str(tmp_path / 'dummy.onnx'))
    setup_store.update({'voice_id': 'zh-CN-liaoning-XiaobeiNeural', 'voice_engine': 'edge'})
    bridge.refresh_voice_selection()
    assert bridge._lazy_tts._edge_voice == 'zh-CN-liaoning-XiaobeiNeural'
    injected = lambda text: (b'', 24000)  # noqa: E731
    bridge._tts_fn = injected
    bridge.refresh_voice_selection()  # injected seam keeps owning its voice; must not raise
    assert bridge._tts_fn is injected

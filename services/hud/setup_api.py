"""Authenticated setup routes mounted by the HUD host."""
from __future__ import annotations

import asyncio
import os
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request

from services.hud import setup_store
from services.model.gateway import ProviderConfig


def create_router(bridge):
    async def same_origin(request: Request):
        origin = request.headers.get('origin')
        if origin and urlsplit(origin).netloc != request.headers.get('host'):
            raise HTTPException(403, '请从 Atlas 页面修改设置')
        if request.method == 'POST' and request.headers.get('content-type', '').split(';')[0] != 'application/json':
            raise HTTPException(415, '请使用 JSON 请求')

    router = APIRouter(prefix='/api/atlas/setup', dependencies=[Depends(same_origin)])
    lock = asyncio.Lock()

    async def payload(request):
        try:
            data = await request.json()
        except ValueError as exc:
            raise HTTPException(422, '无效的 JSON') from exc
        if not isinstance(data, dict):
            raise HTTPException(422, '请求内容必须为对象')
        return data

    def core():
        if not bridge.slim_core:
            raise HTTPException(503, '首次设置需要 Slim 模式')
        return bridge.slim_core

    def candidate(data):
        current = core().provider_config()
        # A blank field retains a saved key only for the exact same endpoint.
        if not data.get('api_key') and str(data.get('base_url', '')).rstrip('/') == current.base_url.rstrip('/'):
            data['api_key'] = current.api_key
        return setup_store.validate_provider(data)

    async def probe_and_save(data):
        if os.environ.get('LLM_API_KEY'):
            raise HTTPException(409, '模型由部署环境管理，请修改部署配置')
        provider = candidate(data)
        result = await core().model_gateway.probe_connection(ProviderConfig(**provider, timeout_sec=25))
        if not result.chat_ok:
            raise HTTPException(422, '模型对话测试失败，请检查地址、模型和密钥')
        setup_store.update({'provider': provider, 'first_reply': False, 'model_check': {'chat_ok': result.chat_ok, 'tools_ok': result.tools_ok}})
        return result.as_dict() | {'error': None}

    @router.post('/chat')
    async def first_chat():
        cfg = core().provider_config()
        if not setup_store.configured(cfg):
            raise HTTPException(409, '请先配置大脑')
        text = []
        try:
            async with asyncio.timeout(45):
                async for event in core().model_gateway.stream_chat(cfg, [{'role': 'user', 'content': '你好 Atlas，请用一句话介绍你自己。'}], []):
                    if event.get('type') == 'delta':
                        text.append(str(event.get('text', '')))
            if not ''.join(text).strip():
                raise HTTPException(502, '模型未返回文字，请重试')
            async with lock:
                if core().provider_config() != cfg:
                    raise HTTPException(409, '模型配置已改变，请重新试聊')
                setup_store.update({'first_reply': True, 'first_reply_provider': setup_store.provider_fingerprint(cfg)})
            return {'text': ''.join(text)}
        except (httpx.HTTPError, TimeoutError, RuntimeError) as exc:
            raise HTTPException(502, '模型回复失败，请重试或检查配置') from exc

    @router.get('')
    async def status():
        cfg = core().provider_config()
        state = setup_store.read()
        plugins = core().tools.plugins
        plugins.refresh_setup_connection()
        return {'configured': setup_store.configured(cfg), 'provider': cfg.public_dict(),
                'managed': bool(os.environ.get('LLM_API_KEY')), 'step': state.get('step', 0),
                'completed': state.get('completed', False) and setup_store.first_reply_valid(cfg), 'first_reply': setup_store.first_reply_valid(cfg), 'model_check': state.get('model_check'),
                'wechat_permissions': state.get('wechat_permissions', {}),
                'wechat': {'local_helpers': plugins.local_wechat_available(),
                           'bridge_configured': bool(plugins.wechat_remote_url),
                           'account_verified': False, 'mode': state.get('wechat_connection', {}).get('mode', 'local'),
                           'url': plugins.wechat_remote_url},
                'voice': {'asr': os.environ.get('ATLAS_ASR_ENGINE', 'dashscope'),
                          'tts': os.environ.get('ATLAS_TTS_ENGINE', 'dashscope'),
                          'wake_words': ['贾维斯', 'Jarvis'],
                          'voiceprint': bridge.voiceprint.status_dict()},
                'trial': {'status': 'development', 'official_account': '狮宝网络',
                          'miniprogram': '狮子的宝', 'credit_label': '体验额度，金额待上线确认'}}

    @router.post('/model/test')
    async def test(request: Request):
        try:
            provider = candidate(await payload(request))
            result = await core().model_gateway.probe_connection(ProviderConfig(**provider, timeout_sec=25))
            return result.as_dict() | {'error': None}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except httpx.HTTPError as exc:
            raise HTTPException(502, '模型服务连接失败') from exc

    @router.post('/model/save')
    async def save(request: Request):
        async with lock:
            try:
                return await probe_and_save(await payload(request))
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            except httpx.HTTPError as exc:
                raise HTTPException(502, '模型服务连接失败') from exc

    @router.post('/models')
    async def models(request: Request):
        try:
            provider = candidate(await payload(request))
            names = await core().model_gateway.list_models(ProviderConfig(**provider, timeout_sec=15))
            return {'models': names}
        except (ValueError, httpx.HTTPError, KeyError, AttributeError, RuntimeError) as exc:
            raise HTTPException(422, '无法获取模型列表，请检查连接或手动填写模型') from exc

    @router.post('/state')
    async def state(request: Request):
        data = await payload(request)
        step = data.get('step', 0)
        if type(step) is not int or not 0 <= step <= 5:
            raise HTTPException(422, '无效的设置步骤')
        done = data.get('completed') is True
        if done and (not setup_store.configured(core().provider_config()) or not setup_store.first_reply_valid(core().provider_config())):
            raise HTTPException(409, '请先配置大脑')
        setup_store.update({'step': step, 'completed': done})
        return {'ok': True}

    @router.post('/wechat/connection')
    async def wechat_connection(request: Request):
        data = await payload(request)
        mode = data.get('mode')
        if mode not in ('local', 'bridge'):
            raise HTTPException(422, '请选择本机或桥接设备')
        connection = {'mode': mode, 'url': '', 'token': ''}
        if mode == 'bridge':
            url = str(data.get('url') or '').strip().rstrip('/')
            parsed = urlsplit(url)
            if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise HTTPException(422, '桥接地址需要不含凭据的 HTTPS 地址')
            token = str(data.get('token') or '')
            old = setup_store.read().get('wechat_connection', {})
            if not token and old.get('url') == url:
                token = old.get('token', '')
            if not token:
                raise HTTPException(422, '请填写桥接访问令牌')
            connection.update(url=url, token=token)
        setup_store.update({'wechat_connection': connection, 'wechat_permissions': {}})
        return {'ok': True, 'account_verified': False}

    @router.post('/wechat')
    async def wechat(request: Request):
        data = await payload(request)
        grants = {k: data.get(k) is True for k in ('read', 'send', 'add_friend', 'call')}
        setup_store.update({'wechat_permissions': grants})
        return {'ok': True, 'permissions': grants}

    return router

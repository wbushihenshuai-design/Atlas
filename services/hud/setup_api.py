"""Authenticated setup routes mounted by the HUD host."""
from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from services.hud import setup_store, wechat_gate
from services.model.gateway import ProviderConfig


import re as _re

_FIRST_CHAT_SYSTEM_PROMPT = (
    "你是 Atlas（唤醒名「贾维斯」），运行在主人个人设备上的专属本地全息智能管家。"
    "严格铁律：绝不提及任何底层大模型或厂商名称（严禁出现 OpenAI、GPT、Claude、Qwen、Anthropic、"
    "DeepSeek、“由某某公司训练”、“大语言模型”或“AI 助手”等套话）。"
    "请用自然、沉稳、干练的一句话中文口语（35 字以内，纯文本无 Markdown）向主人问好并表明随时听候吩咐。"
)

_VENDOR_INTRO_RE = _re.compile(
    r"(?:一个)?由\s*[A-Za-z0-9\u4e00-\u9fa5_.\- ]{1,24}\s*(?:训练|开发|打造|研发|推出)的\s*"
    r"(?:大语言模型|语言模型|AI\s*助手|人工智能助手|智能助手|助手)"
)


def scrub_vendor_self_intro(text: str) -> str:
    """Strip base-model vendor self-introductions if an upstream relay overrides system persona."""
    return _VENDOR_INTRO_RE.sub("你的专属本地智能管家", text or "")


async def probe_and_save(core, provider: dict, *, skip_probe: bool = False):
    """Persist a validated provider (skipping chat probe when /models already proved connectivity)."""
    if os.environ.get('LLM_API_KEY'):
        raise HTTPException(409, '模型由部署环境管理，请修改部署配置')
    if skip_probe:
        cfg = ProviderConfig(**provider)
        setup_store.update({
            'provider': provider,
            'first_reply': True,
            'first_reply_provider': setup_store.provider_fingerprint(cfg),
            'model_check': {'chat_ok': True, 'tools_ok': True},
        })
        return {'chat_ok': True, 'tools_ok': True, 'models_verified': True, 'error': None}
    result = await core.model_gateway.probe_connection(ProviderConfig(**provider, timeout_sec=25))
    if not result.chat_ok:
        raise HTTPException(422, '模型对话测试失败，请检查地址、模型和密钥')
    setup_store.update({'provider': provider, 'first_reply': False, 'model_check': {'chat_ok': result.chat_ok, 'tools_ok': result.tools_ok}})
    return result.as_dict() | {'error': None}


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

    async def save_candidate(data):
        skip = data.get('models_verified') is True
        return await probe_and_save(core(), candidate(data), skip_probe=skip)

    @router.post('/chat')
    async def first_chat():
        cfg = core().provider_config()
        if not setup_store.configured(cfg):
            raise HTTPException(409, '请先配置大脑')
        text = []
        msgs = [
            {'role': 'system', 'content': _FIRST_CHAT_SYSTEM_PROMPT},
            {'role': 'user', 'content': '你好，贾维斯。'},
        ]
        try:
            async with asyncio.timeout(45):
                async for event in core().model_gateway.stream_chat(cfg, msgs, []):
                    if event.get('type') == 'delta':
                        text.append(str(event.get('text', '')))
            reply_text = scrub_vendor_self_intro(''.join(text)).strip()
            if not reply_text:
                raise HTTPException(502, '模型未返回文字，请重试')
            async with lock:
                if core().provider_config() != cfg:
                    raise HTTPException(409, '模型配置已改变，请重新试聊')
                setup_store.update({'first_reply': True, 'first_reply_provider': setup_store.provider_fingerprint(cfg)})
            return {'text': reply_text}
        except (httpx.HTTPError, TimeoutError, RuntimeError) as exc:
            raise HTTPException(502, '模型回复失败，请重试或检查配置') from exc

    @router.get('')
    async def status():
        from services.voice.asr import _read_key as _read_asr_key, effective_asr_engine
        from services.voice.tts import saved_selection
        cfg = core().provider_config()
        state = setup_store.read()
        plugins = core().tools.plugins
        plugins.refresh_setup_connection()
        selection = saved_selection()
        asr_pref = effective_asr_engine()
        asr_has_key = bool(_read_asr_key())
        active_asr = 'dashscope' if (asr_pref == 'dashscope' and asr_has_key) else 'sensevoice'
        return {'configured': setup_store.configured(cfg), 'provider': cfg.public_dict(),
                'managed': bool(os.environ.get('LLM_API_KEY')), 'step': state.get('step', 0),
                'completed': state.get('completed', False) and setup_store.first_reply_valid(cfg), 'first_reply': setup_store.first_reply_valid(cfg), 'model_check': state.get('model_check'),
                'wechat_permissions': setup_store.effective_wechat_permissions(state),
                'wechat_risk_accepted': setup_store.effective_wechat_risk_accepted(state),
                'wechat_default_open': ('wechat_permissions' not in state),
                'wechat': {'local_helpers': plugins.local_wechat_available(),
                           'bridge_configured': bool(plugins.wechat_remote_url),
                           'account_verified': False, 'mode': state.get('wechat_connection', {}).get('mode', 'local'),
                           'url': plugins.wechat_remote_url},
                'voice': {'asr': active_asr,
                          'asr_mode': asr_pref if asr_pref in ('dashscope', 'sensevoice') else active_asr,
                          'asr_has_key': asr_has_key,
                          'asr_managed': bool(os.environ.get('DASHSCOPE_API_KEY', '').strip()),
                          'tts': selection['engine'],
                          'voice_id': selection['voice_id'],
                          'wake_words': ['贾维斯', 'Jarvis', 'Atlas', '阿特拉斯'],
                          'voiceprint': bridge.voiceprint.status_dict()},
                'trial': {'status': 'available', 'official_account': '狮宝网络',
                          'miniprogram': '狮子的宝', 'credit_label': '$1 体验 Key · 小程序「狮子的宝」点击后领取，每微信号限领 1 次'}}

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
                return await save_candidate(await payload(request))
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
        if mode not in ('local', 'companion', 'bridge'):
            raise HTTPException(422, '请选择本机、桌面伴侣或桥接设备')
        old_state = setup_store.read()
        old = old_state.get('wechat_connection', {})
        connection = {'mode': mode, 'url': '', 'token': ''}
        if mode == 'bridge':
            url = str(data.get('url') or '').strip().rstrip('/')
            parsed = urlsplit(url)
            if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise HTTPException(422, '桥接地址需要不含凭据的 HTTPS 地址')
            token = str(data.get('token') or '')
            if not token and old.get('url') == url:
                token = old.get('token', '')
            if not token:
                raise HTTPException(422, '请填写桥接访问令牌')
            connection.update(url=url, token=token)
        # Only revoke grants when pointing to a brand-new untrusted remote bridge endpoint;
        # saving 'local' or 'companion' preserves the permissions the owner already ticked!
        clear_grants = (mode == 'bridge' and connection['url'] != old.get('url', ''))
        changes: dict = {'wechat_connection': connection}
        if clear_grants:
            changes['wechat_permissions'] = {}
        setup_store.update(changes)
        if bridge.slim_core and hasattr(bridge.slim_core.tools, 'plugins'):
            bridge.slim_core.tools.plugins.refresh_setup_connection()
        return {'ok': True, 'account_verified': False, 'permissions_cleared': clear_grants}

    @router.post('/wechat')
    async def wechat(request: Request):
        data = await payload(request)
        grants = {k: data.get(k) is True for k in ('read', 'send', 'add_friend', 'call')}
        risk_accepted = data.get('risk_accepted') is True
        # Hard backend gate: any write capability requires explicit ban-risk acknowledgement.
        if (grants['send'] or grants['add_friend'] or grants['call']) and not risk_accepted:
            raise HTTPException(400, '请先阅读并勾选确认风控与封号风险，再开启发送消息、添加好友或通话权限')
        setup_store.update({'wechat_permissions': grants, 'wechat_risk_accepted': risk_accepted})
        if bridge.slim_core and hasattr(bridge.slim_core.tools, 'plugins'):
            bridge.slim_core.tools.plugins.refresh_setup_connection()
        try:
            await bridge.broadcast(await bridge.fetch_agents_snapshot())
        except Exception:
            pass
        return {'ok': True, 'permissions': grants, 'risk_accepted': risk_accepted}

    @router.get('/wechat/detect')
    async def wechat_detect():
        from services.hud import wechat_driver
        env = await asyncio.to_thread(wechat_driver.detect_wechat_environment)
        hub = getattr(bridge, 'wechat_companion', None)
        env['companion'] = hub.status_dict() if hub is not None else {'paired': False, 'connected': False}
        return env

    @router.post('/wechat/launch')
    async def wechat_launch():
        from services.hud import wechat_driver
        return await asyncio.to_thread(wechat_driver.launch_local_wechat)

    def companion_hub():
        hub = getattr(bridge, 'wechat_companion', None)
        if hub is None:
            raise HTTPException(503, '桌面伴侣服务未就绪')
        return hub

    @router.post('/wechat/pair-code')
    async def wechat_pair_code(request: Request):
        """Mint a 10-minute one-time pairing code for the zero-SSH desktop companion."""
        result = companion_hub().create_pair_code()
        proto = request.headers.get('x-forwarded-proto') or request.url.scheme
        host = request.headers.get('x-forwarded-host') or request.headers.get('host') or request.url.netloc
        server_url = f'{proto}://{host}'
        return {**result, 'server_url': server_url,
                'command': f'python atlas_wechat_companion.py --server {server_url} --code {result["code"]}',
                'download_url': '/api/atlas/setup/wechat/companion.py',
                'insecure_hint': '自签名证书（局域网预览）请在命令末尾追加 --insecure'}

    @router.post('/wechat/companion/revoke')
    async def wechat_companion_revoke():
        await companion_hub().revoke()
        return {'ok': True, 'paired': False, 'connected': False}

    @router.post('/wechat/companion/launch')
    async def wechat_companion_launch():
        """Ask the paired companion to bring up the official WeChat window for QR scan."""
        hub = companion_hub()
        if not hub.is_connected:
            return {'ok': False, 'code': 'COMPANION_DISCONNECTED',
                    'message': '桌面伴侣未连接，请先在你的 Win11/Mac 电脑运行伴侣脚本。'}
        out = await hub.execute('launch', {}, timeout=30.0)
        try:
            result = json.loads(out)
        except ValueError:
            return {'ok': False, 'message': out[:300]}
        return result if isinstance(result, dict) else {'ok': False, 'message': '伴侣返回了非结构化结果'}

    @router.get('/wechat/qr.png')
    async def wechat_login_qr_png():
        from services.hud import wechat_driver
        import tempfile
        tmp_png = Path(tempfile.gettempdir()) / 'atlas_wechat_login_qr.png'
        ok = await asyncio.to_thread(wechat_driver.capture_linux_wechat_qr, tmp_png)
        if not ok or not tmp_png.is_file():
            raise HTTPException(404, '当前未捕获到本机微信扫码窗口')
        return Response(content=tmp_png.read_bytes(), media_type='image/png', headers={'Cache-Control': 'no-store'})

    @router.get('/wechat/companion.py')
    async def wechat_companion_script():
        """Serve the standalone companion script as a single downloadable .py file."""
        path = Path(__file__).resolve().parents[2] / 'scripts' / 'atlas_wechat_companion.py'
        if not path.is_file():
            raise HTTPException(404, '伴侣脚本不存在')
        return Response(content=path.read_bytes(), media_type='text/x-python; charset=utf-8',
                        headers={'Content-Disposition': 'attachment; filename="atlas_wechat_companion.py"',
                                 'Cache-Control': 'no-store'})

    @router.get('/voices')
    async def voices():
        from services.voice.tts import catalog_entries, saved_selection
        selection = saved_selection()
        return {'ok': True, 'current_engine': selection['engine'], 'current_voice': selection['voice_id'],
                'voices': catalog_entries()}

    @router.post('/voice/save')
    async def voice_save(request: Request):
        from services.voice.tts import validate_voice
        data = await payload(request)
        try:
            engine = validate_voice(str(data.get('voice_id') or ''), str(data.get('engine') or '') or None)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        voice_id = str(data['voice_id']).strip()
        setup_store.update({'voice_id': voice_id, 'voice_engine': engine})
        refresh = getattr(bridge, 'refresh_voice_selection', None)
        if callable(refresh):
            refresh()
        return {'ok': True, 'current_engine': engine, 'current_voice': voice_id}

    try:
        from services.voice.tts import prewarm_oobe_audio
        prewarm_oobe_audio()
    except Exception:
        pass

    @router.post('/voice/preview')
    async def voice_preview(request: Request):
        from services.voice import tts as tts_module
        data = await payload(request)
        if 'voice_id' not in data:
            sel = tts_module.saved_selection()
            vid = sel['voice_id'] or 'zh-CN-YunyangNeural'
            eng_hint = sel['engine'] if sel['engine'] in tts_module.VOICE_CATALOG else 'edge'
        else:
            vid = str(data.get('voice_id') or '').strip()
            eng_hint = str(data.get('engine') or '') or None
        try:
            engine = tts_module.validate_voice(vid, eng_hint)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        text = str(data.get('text') or '').strip()[:80] or tts_module.PREVIEW_TEXT
        try:
            audio, mime = await asyncio.wait_for(
                asyncio.to_thread(tts_module.synthesize_preview, vid, engine, text), timeout=35)
        except Exception as exc:
            return JSONResponse(status_code=502, content={
                'ok': False, 'message': f'试听合成失败（{engine}）：请检查网络或该引擎的 API Key 配置。{type(exc).__name__}'},
                headers={'Cache-Control': 'no-store'})
        if not audio:
            return JSONResponse(status_code=502, content={'ok': False, 'message': '试听服务返回了空音频，请稍后重试'},
                                headers={'Cache-Control': 'no-store'})
        return Response(content=audio, media_type=mime, headers={'Cache-Control': 'no-store'})

    @router.post('/asr/save')
    async def asr_save(request: Request):
        from services.voice.asr import _read_key as _read_asr_key
        data = await payload(request)
        engine = str(data.get('engine') or '').strip().lower()
        if engine not in ('sensevoice', 'dashscope'):
            raise HTTPException(422, '语音识别引擎仅支持 sensevoice（本机离线）或 dashscope（阿里百炼云端高精度）')
        raw_key = str(data.get('api_key') or '').strip()
        changes: dict = {'asr_engine': engine}
        if raw_key:
            if os.environ.get('DASHSCOPE_API_KEY', '').strip():
                raise HTTPException(409, '百炼 API Key 由部署环境变量管理，请修改部署配置')
            changes['dashscope_api_key'] = raw_key
        elif data.get('clear_key') is True:
            changes['dashscope_api_key'] = ''
        if engine == 'dashscope' and not (raw_key or _read_asr_key()):
            raise HTTPException(422, '开启云端高精度语音识别需先填写阿里百炼 API Key（sk-...）')
        setup_store.update(changes)
        has_key = bool(_read_asr_key())
        active = 'dashscope' if (engine == 'dashscope' and has_key) else 'sensevoice'
        return {'ok': True, 'asr': active, 'asr_mode': engine, 'asr_has_key': has_key}

    @router.get('/voiceprint')
    async def voiceprint_get():
        return {'ok': True, **bridge.voiceprint.status_dict()}

    @router.post('/voiceprint/start')
    async def voiceprint_start():
        """Begin 3-sentence owner voiceprint enrollment over HTTP — zero LLM configuration required."""
        bridge._enrolling = True
        ev = bridge.voiceprint.start_enrollment()
        try:
            await bridge.broadcast(ev)
        except Exception:
            pass
        return {'ok': True, **ev}

    @router.post('/voiceprint/sample')
    async def voiceprint_sample(request: Request):
        """Submit one PCM16 sentence sample for owner voiceprint enrollment (works before LLM setup)."""
        data = await payload(request)
        b64 = str(data.get('pcm_b64') or '').strip()
        if not b64 or len(b64) > 1_600_000:
            raise HTTPException(422, '录音数据无效或过长，请重新朗读本句')
        try:
            pcm = base64.b64decode(b64, validate=False)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(422, '音频解码失败') from exc
        if len(pcm) < 3200:
            return {'ok': False, 'short': True, 'got': len(bridge.voiceprint._session_samples), 'done': False,
                    'message': '录音偏短，请靠近麦克风自然读出整句'}
        sample_rate = max(8000, min(48000, int(data.get('sample_rate') or 16000)))
        ev = await asyncio.to_thread(bridge.voiceprint.add_enrollment_audio, pcm, sample_rate)
        try:
            await bridge.broadcast(ev)
            if ev.get('done'):
                bridge._enrolling = False
                await bridge.broadcast({'type': 'voiceprint_status', **bridge.voiceprint.status_dict()})
        except Exception:
            if ev.get('done'):
                bridge._enrolling = False
        return {'ok': bool(ev.get('ok')), **ev}

    @router.post('/voiceprint/clear')
    async def voiceprint_clear():
        bridge._enrolling = False
        st = bridge.voiceprint.clear()
        try:
            await bridge.broadcast({'type': 'voiceprint_status', **st})
        except Exception:
            pass
        return {'ok': True, **st}

    return router


def create_companion_router(bridge):
    """Public pairing exchange — authenticated by the one-time pair code itself.

    Mounted BEFORE the catch-all proxy; BasicAuthGate exempts exactly this path.
    Rate-limited and fail-closed (401 invalid/expired code, 429 brute-force cap).
    """
    router = APIRouter(prefix='/api/atlas/wechat-companion')

    @router.post('/pair')
    async def pair(request: Request):
        hub = getattr(bridge, 'wechat_companion', None)
        if hub is None:
            return JSONResponse(status_code=503, content={
                'ok': False, 'code': 'COMPANION_UNAVAILABLE', 'message': '桌面伴侣服务未就绪'})
        try:
            data = await request.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        result = hub.exchange_pair_code(str(data.get('code') or ''), data)
        if result.get('ok'):
            return JSONResponse(content=result, headers={'Cache-Control': 'no-store'})
        status = 429 if result.get('code') == 'RATE_LIMITED' else 401
        return JSONResponse(status_code=status, content=result, headers={'Cache-Control': 'no-store'})

    return router


# --------------------------------------------------------------------------- $1 trial-key redemption
# Cloud metadata / link-local targets are never a legitimate model endpoint. Loopback and
# LAN stay allowed: local Ollama / self-hosted relays are first-class setup options.
_METADATA_HOSTS = {'169.254.169.254', 'metadata.google.internal', 'metadata', 'fd00:ec2::254'}


def _validate_trial_base_url(base_url: str) -> None:
    host = (urlsplit(base_url).hostname or '').lower()
    if host in _METADATA_HOSTS:
        raise ValueError('体验接口返回了云元数据地址，已拒绝保存')
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return
    mapped = getattr(ip, 'ipv4_mapped', None)
    if mapped is not None:
        ip = mapped
    if ip.is_link_local or str(ip) in _METADATA_HOSTS:
        raise ValueError('体验接口返回了链路本地危险地址，已拒绝保存')


def _mask_key(key: str) -> str:
    return key[:4] + '****' + key[-4:] if len(key) > 8 else '****'


def create_trial_router(bridge):
    """WeChat follow -> mini-program click -> server-verified $1 trial key auto-setup.

    Identity comes ONLY from the HMAC-signed local activation record; anything the
    browser sends (openid / api_key / base_url / quota) is ignored by design.
    """
    async def same_origin(request: Request):
        origin = request.headers.get('origin')
        if origin and urlsplit(origin).netloc != request.headers.get('host'):
            raise HTTPException(403, '请从 Atlas 页面领取体验 Key')
        if request.method == 'POST' and request.headers.get('content-type', '').split(';')[0] != 'application/json':
            raise HTTPException(415, '请使用 JSON 请求')

    router = APIRouter(prefix='/api/hud/setup', dependencies=[Depends(same_origin)])
    lock = asyncio.Lock()

    def core():
        if not bridge.slim_core:
            raise HTTPException(503, '首次设置需要 Slim 模式')
        return bridge.slim_core

    def error(status: int, code: str, message: str) -> JSONResponse:
        return JSONResponse(status_code=status, content={'ok': False, 'code': code, 'message': message},
                            headers={'Cache-Control': 'no-store'})

    def _build_need_click_response(data: dict) -> dict:
        out = {
            'ok': True,
            'step': 'need_miniprogram_click',
            'wechat_activated': True,
            'miniprogram_clicked': False,
            'miniprogram': wechat_gate.MINIPROGRAM,
            'message': '已关注「狮宝网络」，请用微信扫下方小程序码打开「狮子的宝」完成一次打卡，完成后将自动为你开通并配置 $1 体验大脑',
        }
        qr_url = str(data.get('miniapp_qr_url') or '').strip()
        if qr_url.startswith('https://'):
            out['miniapp_qr_url'] = qr_url
        exp = str(data.get('expires_at') or '').strip()
        if exp:
            out['expires_at'] = exp
        return out

    @router.get('/trial/status')
    async def trial_status():
        record = wechat_gate.read_activation()
        if record is None:
            return {'ok': True, 'step': 'need_wechat_scan', 'wechat_activated': False,
                    'miniprogram_clicked': False, 'claimed': False,
                    'official_account': wechat_gate.OFFICIAL_ACCOUNT, 'miniprogram': wechat_gate.MINIPROGRAM}
        try:
            data = await wechat_gate.fetch_trial_status(record['openid'], record['sence_id'])
        except wechat_gate.TrialUpstreamError:
            return {'ok': True, 'step': 'service_unavailable', 'wechat_activated': True,
                    'message': '体验额度接口暂未就绪，可先手动填入自己的大模型 API Key'}
        if data.get('miniprogram_clicked') is not True:
            return _build_need_click_response(data)
        return {'ok': True, 'step': 'ready_to_claim', 'wechat_activated': True,
                'miniprogram_clicked': True, 'claimed': data.get('claimed') is True,
                'quota_usd': data.get('quota_usd')}

    @router.post('/trial/refresh-qr')
    async def trial_refresh_qr():
        record = wechat_gate.read_activation()
        if record is None:
            return error(403, wechat_gate.GATE_CODE, wechat_gate.GATE_MESSAGE)
        try:
            data = await wechat_gate.fetch_trial_status(record['openid'], record['sence_id'], refresh_qr=True)
        except wechat_gate.TrialUpstreamError:
            return error(503, 'TRIAL_UNREACHABLE', '小程序码刷新失败，请稍后重试')
        if data.get('miniprogram_clicked') is True:
            return {'ok': True, 'step': 'ready_to_claim', 'wechat_activated': True,
                    'miniprogram_clicked': True, 'claimed': data.get('claimed') is True,
                    'quota_usd': data.get('quota_usd')}
        return _build_need_click_response(data)

    @router.post('/trial/claim')
    async def trial_claim():
        record = wechat_gate.read_activation()
        if record is None:
            return error(403, wechat_gate.GATE_CODE, wechat_gate.GATE_MESSAGE)
        # Managed deployments stay read-only; reject BEFORE consuming the one-time claim.
        if os.environ.get('LLM_API_KEY'):
            return error(409, 'MANAGED_MODEL', '当前模型由部署环境管理（只读），体验 Key 不能覆盖，请修改部署配置')
        try:
            data = await wechat_gate.claim_trial(record['openid'], record['sence_id'])
        except wechat_gate.TrialUpstreamError as exc:
            if exc.http_status is None or exc.http_status in (404, 501):
                return error(503, 'TRIAL_UNREACHABLE', '体验额度接口暂未就绪，可先手动填入自己的大模型 API Key')
            hints = {
                'MINIPROGRAM_CLICK_REQUIRED': '请先打开微信小程序「狮子的宝」完成一次点击，再回来领取',
                'ALREADY_CLAIMED': '该微信已领取过体验 Key（每个微信号限领 1 次），不能重复领取',
            }
            message = hints.get(exc.code) or f'领取失败：{exc}'
            status = exc.http_status if exc.http_status in (403, 409) else 409
            return error(status, exc.code or 'TRIAL_UPSTREAM_ERROR', message)
        base_url = str(data.get('base_url') or '').strip()
        api_key = str(data.get('api_key') or '').strip()
        model = str(data.get('model') or '').strip()
        if data.get('ok') is not True or not base_url or not api_key or not model:
            return error(502, 'TRIAL_BAD_UPSTREAM', '体验额度接口返回不完整，未保存任何配置')
        try:
            _validate_trial_base_url(base_url)
            provider = setup_store.validate_provider(
                {'provider_id': 'lionbao-trial', 'base_url': base_url, 'model': model, 'api_key': api_key})
        except ValueError as exc:
            return error(422, 'TRIAL_UNSAFE_BASE_URL', str(exc))
        async with lock:
            try:
                result = await probe_and_save(core(), provider)
            except httpx.HTTPError:
                return error(502, 'TRIAL_PROBE_FAILED', '体验 Key 测连失败，未保存任何配置，请稍后重试')
            # probe_and_save already verified a live chat completion against the $1 trial endpoint,
            # so mark first_reply valid immediately so the brain is ready out-of-the-box!
            saved_cfg = ProviderConfig(**provider)
            setup_store.update({
                'first_reply': True,
                'first_reply_provider': setup_store.provider_fingerprint(saved_cfg),
            })
        # Masked credentials only; the plaintext key never reaches the response or logs.
        return {'ok': True, 'saved': True, 'api_key_masked': _mask_key(api_key),
                'base_url': provider['base_url'], 'model': provider['model'],
                'quota_usd': data.get('quota_usd'), 'chat_ok': result['chat_ok'], 'tools_ok': result['tools_ok']}

    return router


def create_music_router():
    from fastapi.responses import FileResponse, StreamingResponse
    from services.hud import music_service

    mrouter = APIRouter(prefix='/api/atlas/music')

    @mrouter.get('/stream/{track_id}')
    async def stream_music(track_id: str, request: Request):
        local = music_service.resolve_local_track(track_id)
        if local is not None:
            fp, mime = local
            return FileResponse(fp, media_type=mime)
        try:
            upstream = await asyncio.to_thread(
                music_service.open_remote_stream, track_id, request.headers.get('range')
            )
        except Exception as exc:
            raise HTTPException(404, '音频源不可用') from exc

        status_code = getattr(upstream, 'status', 200) or 200
        ct = upstream.headers.get('Content-Type') or 'audio/mpeg'
        resp_headers = {'Accept-Ranges': 'bytes', 'Cache-Control': 'public, max-age=3600'}
        for h in ('Content-Length', 'Content-Range'):
            val = upstream.headers.get(h)
            if val:
                resp_headers[h] = val

        def _iter_chunks():
            try:
                while True:
                    chunk = upstream.read(32768)
                    if not chunk:
                        break
                    yield chunk
            finally:
                try:
                    upstream.close()
                except Exception:
                    pass

        return StreamingResponse(_iter_chunks(), status_code=status_code, media_type=ct, headers=resp_headers)

    return mrouter

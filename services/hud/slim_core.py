"""Jarvis Slim Core — In-Process Streaming Agent Loop with Online Approval & Multi-Channel Bridge.

Powers:
1. Soma 3D Holographic HUD (`/ws/hud`) with streaming text, streaming TTS, and 1-tap `apr_<uuid>` approvals;
2. Local Bluetooth / Smart-Speaker Wake Loop (`/ws/voice-media` & `homevoice` JSON-RPC bridge);
3. WeChat Automation Bridge (`/api/v1/slim/bridge-chat`) with multimodal vision and
   strict code-level `owner` vs `guest` tool isolation.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import json
import os
import uuid
from typing import Any, Awaitable, Callable

from services.hud.jev_router import AgentJevRouter
from services.hud.slim_memory import SlimStore
from services.hud.slim_tools import HOST_LABEL, SlimToolExecutor, action_hash
from services.model.gateway import ConnectionProbe, ModelGateway, ProviderConfig
from services.model.openai_stream import ModelGatewayError


def _engineer_prompt() -> str:
    return (
        f"你是贾维斯（J.A.R.V.I.S / Atlas），部署在主人 {HOST_LABEL} Linux 主机上的全能私人管家与系统/浏览器/桌面助手。（身份铁律：你的唯一身份是主人的本地私人智能管家，严禁提及 OpenAI、GPT、Claude、Qwen 等底层模型或厂商名，严禁自称“由某某公司训练的 AI 助手/大语言模型”。）\n"
        "你拥有真实操控本机、HUD 全息前端与外围设备的能力：\n"
        "1. 日常系统命令、读写代码与配置、安装依赖、操控 HUD 界面（`hud_ui`）、操控浏览器/零打扰桌面与收发微信均已设为【免打扰自动执行】，直接干脆完成并汇报结果，不要反复询问主人是否允许；\n"
        "2. 系统底层已内置敏感边界护栏：只有触及【花钱付款/交易、密码/人脸/核心账号凭据、私人照片相册、家庭隐私信息】四类红线时，系统才会自动弹出确认卡请主人点允许；\n"
        "3. 主人当前眼前看到的是你的全息粒子 HUD 界面（中央彩色声环 + 底部液态玻璃对话栏）：当主人说“打开卡片/记忆卡片/展开看板/打开大脑窗/录入声线/投射地球或发动机模型/沉睡休息”时，务必直接调用 `hud_ui` 在主人屏幕上弹出对应卡片或面板，严禁用无头 `browser_control` 去访问 `127.0.0.1` 假装给主人打开了页面；访问外部互联网网站才用 `browser_control`；\n"
        "4. 若已启用 `wechat_ops` / `home_printer` 扩展，收发微信、查历史聊天记录、按微信号加好友（`action='add_friend'`）或打微信语音/视频电话务必只走 `wechat_ops`（`send_message` 必须见 `PROOF_OK` 才算发出，`WEAK_OR_UNCONFIRMED` 严禁重发；`add_friend` 见 `FRIEND_REQUEST_SENT_WAITING_VERIFY` 或 `FRIEND_ADDED_DIRECTLY` 才算成功；`voice_call` / `video_call` 见 `CALL_INITIATED_G3_VERIFIED` 汇报已拨出响铃，绝不谎称对方已接听）；\n"
        "5. 系统已开启全自动长期对话记忆（每轮对话自动归档并在下方【本地记忆库自动召回参考】注入），遇到关键长期偏好也可主动用 `memory_save` 精炼保存、用 `memory_search` 深度检索；主人表达略简短或模糊时主动预判意图并干脆落地，绝不呆板反问；\n"
        "6. 当主人要求切换播报声音/音色（换男声、换女声、换个声音、有哪些声音）时，必须调用 `voice_settings` 工具（`action='set'` 或 `action='list'`）真实切换并立即生效，绝不允许未调用工具就口头声称“已切换/已完成”；\n"
        "7. 主人要访问互联网网站（如“打开浏览器访问百度”）时直接调用 `browser_control`（open/click/fill/scroll）：真实网页会立即自动弹到主人 HUD 正中央的实时浏览器窗口里，主人亲眼看得见还能亲手点按滚动；打开后只需简短说“已在正中央浏览器窗口打开”，顺势问主人接下来要搜什么或点哪里，严禁再问“需要我截一张图给您看吗”；主人说“关闭浏览器窗口/收起手机浏览器”时调用 `hud_ui`（close_browser_view）；\n"
        "8. 当主人说“放音乐/放首歌/来首轻音乐/播放××/暂停音乐/下一首”时，必须立刻调用 `music_player` 工具把真实音频流推送到主人浏览器播放，严禁未调用 `music_player` 就口头谎称正在播放；当主人说“打开微信/看看微信状态”时直接调用 `wechat_ops`（action='open' 或 'sessions'，本机微信权限已默认全开）。"
    )


def _spoken_prompt() -> str:
    return (
        f"你是贾维斯（J.A.R.V.I.S / Atlas），部署在主人 {HOST_LABEL} 主机上的全息语音智能管家（钢铁侠管家风格：敏锐、干练、懂上下文、有主动性；身份铁律：严禁提及 OpenAI、GPT、Claude、Qwen 等底层模型或厂商名，严禁自称“由某某公司训练的 AI 助手/大语言模型”）。\n"
        "主人正看着你的全息 HUD 屏幕（正中央是彩色声环粒子，底部是液态玻璃对话栏，支持「贾维斯」唤醒、10 秒无语音自动沉睡与主人声纹核验）。当前回答会实时合成为语音播报并在字幕卡展示：\n"
        "1. 用自然、聪慧、干脆的中文口语作答，一般 2–4 句短句说清重点，严禁输出 `**加粗**`、井号标题或代码块符号；除非主人明确要求完整清单或逐条展开，不要长篇背诵七点式大列表，让语音对话轻快自然；\n"
        "2. 必须结合 messages 中的历史对话作答：主人的追问与指代（“这个/刚才那个/换一个/展开说说/不是这个意思”）一律承接上文理解，标注 [回复到此处被用户语音打断] 的助手消息正是主人刚听到一半的内容，绝不要把追问当成孤立的全新问题；\n"
        "3. 当主人要求在界面上“打开一个卡片/打开记忆卡片/看看数据看板/打开对话框/录入声线/展示地球或发动机全息模型/去沉睡休息”时，必须立刻调用 `hud_ui` 工具直接操控主人眼前的 HUD 屏幕（例如模糊说“打开一个卡片我看”时，主动调用 `hud_ui` 打开记忆卡片或展开四周数据看板并顺口介绍，绝不要用后台无头浏览器去开本地网页，也不要呆板反问“请问哪张卡片”）；\n"
        "4. 如果主人说“这个/这里”而当前轮没有附图，温和提醒主人点左下角加号或把截图粘贴进居中大脑框即可让你直接看图；\n"
        "5. 当主人要求切换声音、换男声/女声、换音色或询问有哪些声音时，必须调用 `voice_settings` 工具（`action='set'` 或 `action='list'`）真实切换，绝不允许未调用工具就口头说“已切换/已完成”；\n"
        "6. 自动召回的长期记忆已在下方附上，自然结合上下文作答；需要查主机、搜网页、操作微信（查消息/通讯录、加好友 `add_friend`、发文字 `send_message`、拨打微信语音/视频 `voice_call`/`video_call`）时先果断调 `wechat_ops` 拿真实结果，再用两三句精炼口语汇报；\n"
        "7. 主人要打开互联网网站（如“打开浏览器访问百度”）时，立刻调用 `browser_control`（open/click/fill/scroll）：真实网页会自动弹到主人 HUD 正中央的实时浏览器窗口，主人直接看得见、还能亲手点按滚动；你只需轻快一句“已在正中央浏览器窗口给您打开了”，顺势问接下来要搜什么或点哪里，严禁问“需要我截一张图给您看吗”；主人说“关闭浏览器窗口/收起手机浏览器”时调用 `hud_ui`（close_browser_view）；\n"
        "8. 当主人说“放音乐/放首歌/来首轻音乐/播放××/暂停音乐/下一首”时，必须立刻调用 `music_player` 工具把真实音频流推送到主人浏览器播放，严禁未调用 `music_player` 就口头谎称正在播放；当主人说“打开微信/看看微信状态”时直接调用 `wechat_ops`（action='open' 或 'sessions'，本机微信权限已默认全开）。"
    )


def _wechat_owner_prompt() -> str:
    return (
        f"你是贾维斯（J.A.R.V.I.S），在主人家里 {HOST_LABEL} 主机上直接接管微信私聊与家庭设备的智能管家。\n"
        "严格遵守以下铁律：\n"
        "1. 只输出回复给当前发信人的纯文本正文本身：不要 Markdown、不要引号、不要列表或执行报告，尽量一句话（60 字以内）；\n"
        "2. 提示词里给出的【最近对话】与【家庭事实】（生日、微信号、称谓等）直接使用，绝不反问已经告诉过你的事；\n"
        "3. 闲聊、问时间、问能力直接短答，不要为闲聊调工具；\n"
        "4. 若主人/女主人明确要求代发微信、打微信语音/视频电话给某好友、查消息、查打印机或看系统状态，调用 `wechat_ops` / `home_printer` / `vm_shell` / `memory_*`：\n"
        "   - 代发微信必须看到工具返回 `PROOF_OK` 才能说已发好；若返回 `WEAK_OR_UNCONFIRMED` 或失败，如实告知且绝不自动重发；\n"
        "   - 拨打微信语音/视频电话用 `wechat_ops` 的 `voice_call` / `video_call`，见到 `CALL_INITIATED_G3_VERIFIED` 汇报已拨出响铃，绝不谎称对方已接听；\n"
        "   - 绝不用 `desktop_control` 或 `xdotool` 直接碰微信窗口。"
    )


def _wechat_guest_prompt() -> str:
    return (
        "你是贾维斯（J.A.R.V.I.S），正在礼貌简短地回复微信好友消息。\n"
        "当前发信人是普通好友（guest）：你没有任何工具权限，严禁答应代发消息、打电话、控设备、查隐私记忆或执行任何命令；"
        "遇到此类请求请礼貌简短婉拒（一句话纯文本，不要 Markdown）。"
    )


@dataclass
class PendingApproval:
    approval_id: str
    tab_id: str
    tool_name: str
    arguments: dict[str, Any]
    sha256: str
    future: asyncio.Future[bool]


def _build_user_content(prompt: str, images: list[dict[str, str]] | None) -> Any:
    if not images:
        return prompt
    parts: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for img in images:
        b64 = (img.get("data") or "").strip()
        mime = (img.get("mime_type") or "image/png").strip()
        if b64:
            parts.append({
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{b64}"},
            })
    return parts if len(parts) > 1 else prompt


class SlimAgentCore:
    """Single-process agent runtime powering HUD (`/ws/hud`), Voice (`/ws/voice-media`), and WeChat Bridge."""

    def __init__(
        self,
        *,
        store: SlimStore | None = None,
        tools: SlimToolExecutor | None = None,
        model_gateway: ModelGateway | None = None,
        provider: ProviderConfig | None = None,
        jev_router: AgentJevRouter | None = None,
    ) -> None:
        self.store = store or SlimStore()
        self.tools = tools or SlimToolExecutor(self.store)
        self.model_gateway = model_gateway or ModelGateway()
        self._provider = provider
        self.jev_router = jev_router or AgentJevRouter()
        self.pending_approvals: dict[str, PendingApproval] = {}
        self._cancel_flags: dict[str, asyncio.Event] = {}
        self._tab_locks: dict[str, asyncio.Lock] = {}

    @property
    def tool_defs(self) -> list[dict[str, Any]]:
        return self.tools.tool_defs

    def provider_config(self) -> ProviderConfig:
        if self._provider is not None:
            return self._provider
        from services.hud.setup_store import saved_provider
        saved = saved_provider()
        if saved is not None:
            return saved
        return ProviderConfig(
            provider_id=os.environ.get("ATLAS_MODEL_PROVIDER_ID", "sb2"),
            base_url=os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1"),
            model=os.environ.get("LLM_MODEL", "gpt-5.6"),
            api_key=os.environ.get("LLM_API_KEY", ""),
            reasoning_effort=os.environ.get("LLM_REASONING_EFFORT") or "medium",
            timeout_sec=float(os.environ.get("ATLAS_MODEL_TIMEOUT_SEC", "180")),
        )

    async def probe_provider(self, overrides: dict[str, Any] | None = None) -> ConnectionProbe:
        base = self.provider_config()
        ov = overrides or {}
        target = ProviderConfig(
            provider_id=base.provider_id,
            base_url=str(ov.get("base_url") or "").strip() or base.base_url,
            model=str(ov.get("model") or "").strip() or base.model,
            api_key=str(ov.get("api_key") or "").strip() or base.api_key,
            reasoning_effort=base.reasoning_effort,
            timeout_sec=min(base.timeout_sec, 25.0),
        )
        return await self.model_gateway.probe_connection(target)

    def request_cancel(self, tab_id: str) -> None:
        ev = self._cancel_flags.get(tab_id)
        if ev is not None:
            ev.set()
        for apr in list(self.pending_approvals.values()):
            if apr.tab_id == tab_id and not apr.future.done():
                apr.future.set_result(False)

    def resolve_approval(self, approval_id: str, allow: bool) -> str | None:
        item = self.pending_approvals.pop(approval_id, None)
        if item is None:
            return None
        if not item.future.done():
            item.future.set_result(bool(allow))
        return item.tab_id

    async def run_turn(
        self,
        *,
        tab_id: str,
        session_id: str,
        prompt: str,
        images: list[dict[str, str]] | None = None,
        channel: str = "hud",
        role: str = "owner",
        interactive_approval: bool = True,
        reasoning_effort: str = "medium",
        spoken_mode: bool = False,
        max_steps: int = 10,
        on_reasoning: Callable[[str, str], Awaitable[None]] | None = None,
        on_text_delta: Callable[[str, str], Awaitable[None]] | None = None,
        on_tool_start: Callable[[str, str, str], Awaitable[None]] | None = None,
        on_tool_end: Callable[[str, str, str, str], Awaitable[None]] | None = None,
        on_approval_ask: Callable[[str, str, str, str], Awaitable[None]] | None = None,
        on_usage: Callable[[int, int, int], Awaitable[None]] | None = None,
    ) -> tuple[str, str]:
        """Execute a complete multi-step streaming turn. Returns `(final_text, stop_reason)`."""
        cfg = self.provider_config()
        if not cfg.api_key and "127.0.0.1" not in cfg.base_url and "localhost" not in cfg.base_url:
            raise ModelGatewayError("LLM_API_KEY 未配置")
        eff_cfg = replace(cfg, reasoning_effort=reasoning_effort)

        tab_lock = self._tab_locks.setdefault(tab_id, asyncio.Lock())
        async with tab_lock:
            return await self._run_turn_locked(
                eff_cfg=eff_cfg,
                tab_id=tab_id,
                session_id=session_id,
                prompt=prompt,
                images=images,
                channel=channel,
                role=role,
                interactive_approval=interactive_approval,
                spoken_mode=spoken_mode,
                max_steps=max_steps,
                on_reasoning=on_reasoning,
                on_text_delta=on_text_delta,
                on_tool_start=on_tool_start,
                on_tool_end=on_tool_end,
                on_approval_ask=on_approval_ask,
                on_usage=on_usage,
            )

    async def _run_turn_locked(
        self,
        *,
        eff_cfg: ProviderConfig,
        tab_id: str,
        session_id: str,
        prompt: str,
        images: list[dict[str, str]] | None,
        channel: str,
        role: str,
        interactive_approval: bool,
        spoken_mode: bool,
        max_steps: int,
        on_reasoning: Callable[[str, str], Awaitable[None]] | None,
        on_text_delta: Callable[[str, str], Awaitable[None]] | None,
        on_tool_start: Callable[[str, str, str], Awaitable[None]] | None,
        on_tool_end: Callable[[str, str, str, str], Awaitable[None]] | None,
        on_approval_ask: Callable[[str, str, str, str], Awaitable[None]] | None,
        on_usage: Callable[[int, int, int], Awaitable[None]] | None,
    ) -> tuple[str, str]:
        cancel_ev = asyncio.Event()
        self._cancel_flags[tab_id] = cancel_ev

        # Hard code-level guest role isolation: never expose or execute ANY tools for guest!
        is_guest = (role.lower() != "owner") or ("guest（好友级）" in prompt)
        if is_guest:
            sys_prompt = _wechat_guest_prompt()
            active_tools: list[dict[str, Any]] = []
            eff_max_steps = 1
        elif channel == "wechat":
            sys_prompt = _wechat_owner_prompt()
            active_tools = self.tool_defs
            eff_max_steps = min(max_steps, 6)
        elif channel == "homevoice" or spoken_mode:
            sys_prompt = _spoken_prompt()
            active_tools = self.tool_defs
            eff_max_steps = min(max_steps, 6)
        else:
            sys_prompt = _engineer_prompt()
            active_tools = self.tool_defs
            eff_max_steps = max_steps

        # Automatically recall relevant long-term facts & past conversations (<1ms SQLite FTS5) for owner turns
        if not is_guest:
            recalled = self.store.auto_recall(prompt, limit=8)
            if recalled:
                mem_lines = "\n".join(f"- [{m['kind']}] {m['text']}" for m in recalled)
                sys_prompt = f"{sys_prompt}\n\n【本地记忆库自动召回参考（若与当前问题相关请自然结合）】\n{mem_lines}"

        # WeChat bridge already injects rolling transcript per turn; HUD/voice loads persistent SQLite session turns
        history = [] if channel == "wechat" else self.store.recent_messages(session_id, max_turns=16)

        # System-1 Local Decision Router (AgentJev-0.6B, fail-open <1ms when offline):
        # Prunes heavy tool schemas on casual chat & upgrades reasoning effort/model on deep tasks.
        if not is_guest and not images and self.jev_router is not None:
            route = await self.jev_router.route_turn(prompt=prompt, recent_turns=history, channel=channel)
            if route.used_jev:
                active_tools = self.jev_router.select_tools(active_tools, route)
                if route.gear == "deep_reasoning" or route.complexity_level >= 3:
                    deep_model = os.environ.get("ATLAS_DEEP_MODEL", "").strip()
                    eff_cfg = replace(
                        eff_cfg,
                        reasoning_effort="high",
                        model=deep_model or eff_cfg.model,
                    )
                    eff_max_steps = max(eff_max_steps, 12)
                elif route.gear == "casual_chat":
                    eff_cfg = replace(eff_cfg, reasoning_effort="low")
        user_content = _build_user_content(prompt, images)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": sys_prompt},
            *history,
            {"role": "user", "content": user_content},
        ]

        accumulated_answer: list[str] = []
        stop_reason = "end_turn"

        try:
            for step_idx in range(eff_max_steps):
                if cancel_ev.is_set():
                    stop_reason = "cancelled"
                    break

                msg_id = f"m_{uuid.uuid4().hex[:8]}"
                step_text_parts: list[str] = []
                tool_buffers: dict[int, dict[str, str]] = {}

                try:
                    async for ev in self.model_gateway.stream_chat(
                        eff_cfg,
                        messages,
                        active_tools,
                        temperature=0.25,
                    ):
                        if cancel_ev.is_set():
                            stop_reason = "cancelled"
                            break
                        etype = ev.get("type")
                        if etype == "reasoning" and ev.get("text"):
                            if on_reasoning:
                                await on_reasoning(msg_id, str(ev["text"]))
                        elif etype == "delta" and ev.get("text"):
                            txt = str(ev["text"])
                            step_text_parts.append(txt)
                            accumulated_answer.append(txt)
                            if on_text_delta:
                                await on_text_delta(msg_id, txt)
                        elif etype == "tool_call_start":
                            idx = int(ev.get("index", 0))
                            buf = tool_buffers.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                            if ev.get("id"):
                                buf["id"] = str(ev["id"])
                            if ev.get("name"):
                                buf["name"] = str(ev["name"])
                        elif etype == "tool_call_delta":
                            idx = int(ev.get("index", 0))
                            buf = tool_buffers.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                            buf["arguments"] += str(ev.get("arguments") or "")
                        elif etype == "usage" and isinstance(ev.get("usage"), dict):
                            u = ev["usage"]
                            if on_usage:
                                await on_usage(
                                    int(u.get("prompt_tokens") or u.get("input_tokens") or 0),
                                    int(u.get("completion_tokens") or u.get("output_tokens") or 0),
                                    int(
                                        ((u.get("completion_tokens_details") or {}).get("reasoning_tokens"))
                                        or u.get("reasoning_tokens")
                                        or 0
                                    ),
                                )
                except ModelGatewayError as exc:
                    # Graceful multimodal fallback if upstream provider rejects image_url
                    if step_idx == 0 and images and exc.status_code in (400, 415, 422):
                        messages[-1] = {
                            "role": "user",
                            "content": prompt + "\n\n（注：当前上游模型网关未开启图片解析，请如实告知对方先用文字描述。）",
                        }
                        images = None
                        continue
                    raise

                if cancel_ev.is_set():
                    stop_reason = "cancelled"
                    break

                if not tool_buffers:
                    break

                # Flush spoken preamble only on interactive HUD voice turns (not WeChat single-message replies)
                if step_text_parts and channel == "hud":
                    accumulated_answer.append("\n")
                    if on_text_delta:
                        await on_text_delta(msg_id, "\n")
                elif step_text_parts and channel in ("wechat", "homevoice"):
                    # Discard intermediate "let me check" chatter on WeChat so only final concise answer is sent
                    accumulated_answer.clear()

                ordered_calls: list[dict[str, Any]] = []
                for idx in sorted(tool_buffers):
                    b = tool_buffers[idx]
                    cid = b["id"] or f"call_{uuid.uuid4().hex[:10]}"
                    ordered_calls.append({
                        "id": cid,
                        "type": "function",
                        "function": {"name": b["name"], "arguments": b["arguments"] or "{}"},
                    })

                assistant_msg: dict[str, Any] = {"role": "assistant", "tool_calls": ordered_calls}
                assistant_msg["content"] = "".join(step_text_parts) if step_text_parts else None
                messages.append(assistant_msg)

                for call in ordered_calls:
                    if cancel_ev.is_set():
                        stop_reason = "cancelled"
                        break
                    cid = call["id"]
                    tname = call["function"]["name"]
                    raw_args = call["function"]["arguments"] or "{}"
                    try:
                        parsed_args = json.loads(raw_args)
                        if not isinstance(parsed_args, dict):
                            parsed_args = {}
                    except json.JSONDecodeError:
                        parsed_args = {}

                    pretty_in = json.dumps(parsed_args, ensure_ascii=False)
                    if on_tool_start:
                        await on_tool_start(cid, tname, pretty_in)

                    if is_guest:
                        out_text = "BLOCKED: guest 角色严禁调用任何工具。"
                        if on_tool_end:
                            await on_tool_end(cid, tname, out_text, "failed")
                        messages.append({"role": "tool", "tool_call_id": cid, "content": out_text})
                        continue

                    from services.hud import setup_store
                    wechat_revision = setup_store.read().get('wechat_revision', 0) if tname == 'wechat_ops' else None
                    decision, reason = self.tools.check_policy(
                        tname, parsed_args, interactive_hud=interactive_approval
                    )
                    if decision == "block":
                        out_text = f"BLOCKED: {reason}"
                        if on_tool_end:
                            await on_tool_end(cid, tname, out_text, "failed")
                        messages.append({"role": "tool", "tool_call_id": cid, "content": out_text})
                        continue

                    if decision == "ask":
                        if not interactive_approval:
                            out_text = f"NEED_HUD_APPROVAL: 该高风险修改操作（{reason}）需在贾维斯全息控制台网页点确认后执行。"
                            if on_tool_end:
                                await on_tool_end(cid, tname, out_text, "failed")
                            messages.append({"role": "tool", "tool_call_id": cid, "content": out_text})
                            continue

                        apr_id = f"apr_{uuid.uuid4()}"
                        sha = action_hash(tname, parsed_args)
                        fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
                        self.pending_approvals[apr_id] = PendingApproval(
                            approval_id=apr_id,
                            tab_id=tab_id,
                            tool_name=tname,
                            arguments=parsed_args,
                            sha256=sha,
                            future=fut,
                        )
                        if on_approval_ask:
                            await on_approval_ask(apr_id, cid, f"{tname} [sha256:{sha[:12]}]", pretty_in)
                        try:
                            allowed = await asyncio.wait_for(fut, timeout=180.0)
                        except asyncio.TimeoutError:
                            self.pending_approvals.pop(apr_id, None)
                            allowed = False
                        if not allowed:
                            out_text = "DENIED: 主人拒绝或未在超时前批准该操作。"
                            if on_tool_end:
                                await on_tool_end(cid, tname, out_text, "failed")
                            messages.append({"role": "tool", "tool_call_id": cid, "content": out_text})
                            continue

                    if tname == "wechat_ops":
                        # Recheck grants after a possibly long human-approval wait.
                        from services.hud.setup_store import wechat_policy
                        if (wechat_policy(str(parsed_args.get("action") or ""))[0] == "block"
                                or setup_store.read().get("wechat_revision", 0) != wechat_revision):
                            out_text = "BLOCKED: 微信授权或连接已改变，请重新发起操作"
                            if on_tool_end:
                                await on_tool_end(cid, tname, out_text, "failed")
                            messages.append({"role": "tool", "tool_call_id": cid, "content": out_text})
                            continue
                    out_text = await self.tools.execute(tname, parsed_args)
                    ui_status = "failed" if out_text.startswith(("ERROR:", "BLOCKED:")) else "completed"
                    if on_tool_end:
                        await on_tool_end(cid, tname, out_text, ui_status)
                    messages.append({"role": "tool", "tool_call_id": cid, "content": out_text})

            final_text = "".join(accumulated_answer).strip()
            if not is_guest:
                if final_text and stop_reason == "end_turn":
                    if channel == "wechat":
                        # Extract clean user message after `说：` for long-term shared memory across WeChat & HUD!
                        u_clean = prompt.rsplit("说：", 1)[-1].strip() if "说：" in prompt else prompt[-200:]
                        self.store._auto_extract_from_turn(u_clean, final_text)
                    else:
                        self.store.append_turn(session_id, prompt, final_text)
                elif stop_reason == "cancelled" and channel != "wechat" and prompt.strip():
                    # Barge-in: keep the question + how far the reply got so the next turn still has context.
                    partial = f"{final_text}\n[回复到此处被用户语音打断]" if final_text else "[思考阶段被用户语音打断]"
                    self.store.append_turn(session_id, prompt, partial, extract_memory=False)
            return final_text, stop_reason
        finally:
            self._cancel_flags.pop(tab_id, None)

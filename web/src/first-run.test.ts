import {afterEach, expect, it, vi} from 'vitest';
import {readFileSync} from 'node:fs';
import {within} from '@testing-library/react';
const source = readFileSync('../hud/js/onboard.js', 'utf8');
const flush = async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); };
afterEach(() => { document.body.innerHTML = ''; vi.unstubAllGlobals(); });
it('requires saved configuration and a reply, preserves disabled credit entry, and completes six screens', async () => {
  document.body.innerHTML = '<div id="menuPop"></div>';
  const state = {configured:false, completed:false, first_reply:false, step:0, managed:false,
    provider:{provider_id:'custom',base_url:'https://example.test/v1',model:'example',has_key:false},
    wechat_permissions:{},wechat:{mode:'local',local_helpers:false,bridge_configured:false,url:''},
    voice:{asr:'dashscope',tts:'dashscope'},model_check:{tools_ok:true}};
  vi.stubGlobal('fetch', vi.fn(async (url: string, opts?: {body?:string}) => {
    let result: unknown = state;
    if (url.endsWith('/state')) Object.assign(state, JSON.parse(opts?.body || '{}'));
    if (url.endsWith('/model/save')) { state.configured = true; result = {chat_ok:true,tools_ok:true}; }
    if (url.endsWith('/chat')) { state.first_reply = true; result = {text:'接口回复'}; }
    return {ok:true,json:async () => structuredClone(result)};
  }));
  Element.prototype.scrollIntoView = vi.fn();
  window.eval(source); await flush();
  const root = document.querySelector<HTMLElement>('#atlasSetup')!;
  const click = async (text: string) => {
    const button = [...root.querySelectorAll<HTMLButtonElement>('button')].find(b => b.textContent === text)!;
    expect(button).toBeTruthy(); button.click(); await flush();
  };
  expect(root.hidden).toBe(false);
  await click('继续'); await click('公众号体验额度');
  const trial = [...root.querySelectorAll<HTMLButtonElement>('button')].find(b=>b.textContent?.startsWith('小程序领取'))!;
  expect(trial.disabled).toBe(true);
  await click('继续'); expect(root.textContent).toContain('请先保存'); expect(trial.disabled).toBe(true);
  await click('使用自己的模型'); await click('保存'); await click('继续');
  await click('继续'); expect(root.textContent).toContain('请先发送第一句话');
  await click('发送第一句话'); expect(root.textContent).toContain('接口回复');
  await click('继续'); expect(root.textContent).toContain('让 Atlas 听见你');
  await click('继续'); expect(root.textContent).toContain('连接个人微信');
  await click('继续'); expect(root.textContent).toContain('你的 Atlas 准备好了');
  await click('进入 HUD'); expect(root.hidden).toBe(true); expect(state.completed).toBe(true);
});

it.each([false, true])('handles saved and managed model edits correctly (managed=%s)', async managed => {
  document.body.innerHTML = '<div id="menuPop"></div>';
  const state = {configured:true, completed:false, first_reply:true, step:1, managed,
    provider:{provider_id:'custom',base_url:'https://example.test/v1',model:'saved-model',has_key:true},
    wechat_permissions:{},wechat:{mode:'local',local_helpers:false,bridge_configured:false,url:''},
    voice:{asr:'dashscope',tts:'dashscope'},model_check:{tools_ok:true}};
  vi.stubGlobal('fetch', vi.fn(async (url: string, opts?: {body?:string}) => {
    if (url.endsWith('/state')) Object.assign(state, JSON.parse(opts?.body || '{}'));
    return {ok:true,json:async () => structuredClone(state)};
  }));
  Element.prototype.scrollIntoView = vi.fn();
  window.eval(source); await flush();
  const root = document.querySelector<HTMLElement>('#atlasSetup')!;
  const model = within(root).getByLabelText<HTMLInputElement>('模型名称');
  if (managed) {
    expect(model.readOnly).toBe(true);
    expect(within(root).getByRole('button', {name:'本机 Ollama'})).toBeDisabled();
    expect(within(root).queryByRole('button', {name:'保存'})).toBeNull();
    return;
  }
  model.value = 'unsaved-model'; model.dispatchEvent(new Event('input', {bubbles:true}));
  const next = within(root).getByRole('button', {name:'继续'});
  next.focus(); next.click(); await flush();
  expect(state.step).toBe(1);
  expect(root.textContent).toContain('未保存的修改');
  expect(document.activeElement).toBe(next);
  model.value = 'saved-model'; model.dispatchEvent(new Event('input', {bubbles:true}));
  within(root).getByRole('button', {name:'继续'}).click(); await flush();
  expect(state.step).toBe(2);
  expect(root.textContent).toContain('这套配置已收到真实回复');
});

it('locks navigation while loading and ignores a response after the panel was closed', async () => {
  document.body.innerHTML = '<button id="opener">设置</button><div id="menuPop"></div>';
  let finish: ((value: unknown) => void) | undefined;
  let calls = 0;
  vi.stubGlobal('fetch', vi.fn(async () => {
    if (++calls === 1) return {ok:true,json:async () => ({configured:true,completed:true})};
    return await new Promise(resolve => { finish = resolve; });
  }));
  Element.prototype.scrollIntoView = vi.fn();
  window.eval(source); await flush();
  document.querySelector<HTMLButtonElement>('#opener')!.focus();
  const panel = (window as unknown as {ONBOARD:{open:()=>Promise<void>}}).ONBOARD.open();
  const root = document.querySelector<HTMLElement>('#atlasSetup')!;
  expect(root.textContent).toContain('正在读取设置');
  expect(within(root).getByRole('button', {name:'继续'})).toBeDisabled();
  within(root).getByRole('button', {name:'稍后继续设置'}).click();
  finish!({ok:true,json:async () => ({configured:true,completed:true})});
  await panel; await flush();
  expect(root.hidden).toBe(true);
  expect(document.activeElement?.id).toBe('opener');
});

it('opens official-account trial credit tab by default when unconfigured and auto-saves WeChat checkboxes', async () => {
  document.body.innerHTML = '<div id="menuPop"></div>';
  const savedWechatCalls: Array<Record<string, unknown>> = [];
  const state = {
    configured: false, completed: false, first_reply: false, step: 0, managed: false,
    provider: { provider_id: 'custom', base_url: 'https://example.test/v1', model: 'example', has_key: false },
    wechat_permissions: {}, wechat_risk_accepted: false,
    wechat: { mode: 'local', local_helpers: true, bridge_configured: false, url: '' },
    voice: { asr: 'sensevoice', tts: 'edge', voiceprint: { enrolled: false, samples: 0 } },
    model_check: { tools_ok: true },
  };
  vi.stubGlobal('fetch', vi.fn(async (url: string, opts?: { body?: string }) => {
    if (url.endsWith('/state')) Object.assign(state, JSON.parse(opts?.body || '{}'));
    if (url.endsWith('/trial/status')) {
      return { ok: true, json: async () => ({ ok: true, step: 'need_wechat_scan', wechat_activated: false }) };
    }
    if (url.endsWith('/wechat')) {
      const body = JSON.parse(opts?.body || '{}');
      savedWechatCalls.push(body);
      state.wechat_risk_accepted = !!body.risk_accepted;
      state.wechat_permissions = { read: !!body.read, send: !!body.send, add_friend: !!body.add_friend, call: !!body.call };
      return { ok: true, json: async () => ({ ok: true, permissions: state.wechat_permissions }) };
    }
    if (url.endsWith('/wechat/detect')) {
      return { ok: true, json: async () => ({ ok: true, os: 'linux', desktop: true, installed: true, running: true, ui_automation_ready: true, login_state: 'logged_in', message: '已登录' }) };
    }
    return { ok: true, json: async () => structuredClone(state) };
  }));
  Element.prototype.scrollIntoView = vi.fn();
  window.eval(source); await flush();
  const root = document.querySelector<HTMLElement>('#atlasSetup')!;
  // Step 0 shows pre-LLM voiceprint enrollment button immediately
  expect(within(root).getByRole('button', { name: '立即录入三句声纹' })).toBeTruthy();

  // Advance to Step 1 -> '公众号体验额度' must be pressed by default!
  within(root).getByRole('button', { name: '继续' }).click(); await flush();
  const trialTab = within(root).getByRole('button', { name: '公众号体验额度' });
  expect(trialTab.getAttribute('aria-pressed')).toBe('true');

  // Jump to Step 4 via clickable step dot and verify ticking checkboxes auto-saves immediately
  const dots = root.querySelectorAll<HTMLElement>('#setupDots i');
  dots[4].click(); await flush();
  expect(root.textContent).toContain('连接个人微信');

  const riskBox = root.querySelector<HTMLInputElement>('#riskAccept')!;
  riskBox.checked = true;
  riskBox.dispatchEvent(new Event('change', { bubbles: true }));
  await flush();

  const sendBox = within(root).getByLabelText<HTMLInputElement>('发送消息（逐次确认）');
  expect(sendBox.disabled).toBe(false);
  sendBox.checked = true;
  sendBox.dispatchEvent(new Event('change', { bubbles: true }));
  await flush();

  expect(savedWechatCalls.at(-1)).toMatchObject({ risk_accepted: true, send: true });
});

it('saves directly without re-verification once model list is fetched and skips to WeChat step', async () => {
  document.body.innerHTML = '<div id="menuPop"></div>';
  const savedPayloads: Record<string, unknown>[] = [];
  const state = {configured:false, completed:false, first_reply:false, step:1, managed:false,
    provider:{provider_id:'custom',base_url:'https://api.example.test/v1',model:'gpt-demo',has_key:false},
    wechat_permissions:{read:true,send:true,add_friend:true,call:true},wechat_risk_accepted:true,
    wechat:{mode:'local',local_helpers:true,bridge_configured:false,url:''},
    voice:{asr:'sensevoice',tts:'edge',voice_id:'zh-CN-YunyangNeural'},model_check:null};
  vi.stubGlobal('fetch', vi.fn(async (url: string, opts?: {body?:string}) => {
    const body = opts?.body ? JSON.parse(opts.body) : {};
    if (url.endsWith('/models')) return {ok:true,json:async () => ({models:['gpt-demo','gpt-fast']})};
    if (url.endsWith('/model/save')) {
      savedPayloads.push(body);
      state.configured = true;
      state.first_reply = !!body.models_verified;
      state.provider = {provider_id:'custom',base_url:body.base_url,model:body.model,has_key:true};
      return {ok:true,json:async () => ({chat_ok:true,tools_ok:true,models_verified:true})};
    }
    if (url.endsWith('/state')) Object.assign(state, body);
    if (url.endsWith('/voice/preview')) return {ok:false,status:502,json:async()=>({ok:false})};
    return {ok:true,json:async () => structuredClone(state)};
  }));
  Element.prototype.scrollIntoView = vi.fn();
  window.eval(source); await flush();
  const root = document.querySelector<HTMLElement>('#atlasSetup')!;
  const click = async (text: string) => {
    const btn = [...root.querySelectorAll<HTMLButtonElement>('button')].find(b => b.textContent === text)!;
    expect(btn).toBeTruthy(); btn.click(); await flush();
  };
  await click('使用自己的模型');
  const keyInput = root.querySelector<HTMLInputElement>('input[data-field="api_key"]')!;
  keyInput.value = 'sk-test-123'; keyInput.dispatchEvent(new Event('input', {bubbles:true}));
  const urlInput = root.querySelector<HTMLInputElement>('input[data-field="base_url"]')!;
  urlInput.value = 'https://api.example.test/v1'; urlInput.dispatchEvent(new Event('input', {bubbles:true}));
  await click('获取模型列表');
  expect(root.textContent).not.toContain('保存并重新验证');
  await click('保存');
  expect(savedPayloads).toHaveLength(1);
  expect(savedPayloads[0].models_verified).toBe(true);
  await click('继续');
  expect(state.step).toBe(4);
  expect(root.textContent).toContain('默认全权限已开启');
});

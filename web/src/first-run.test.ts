import {afterEach, expect, it, vi} from 'vitest';
import {readFileSync} from 'node:fs';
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
  await click('使用自己的模型'); await click('保存并重新验证'); await click('继续');
  await click('继续'); expect(root.textContent).toContain('请先发送第一句话');
  await click('发送第一句话'); expect(root.textContent).toContain('接口回复');
  await click('继续'); expect(root.textContent).toContain('让 Atlas 听见你');
  await click('继续'); expect(root.textContent).toContain('连接个人微信');
  await click('继续'); expect(root.textContent).toContain('你的 Atlas 准备好了');
  await click('进入 HUD'); expect(root.hidden).toBe(true); expect(state.completed).toBe(true);
});

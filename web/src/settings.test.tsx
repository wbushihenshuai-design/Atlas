import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { UserEvent } from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import App from './App';
import { LegacyClient } from './api/legacy';
import { FakeLegacyTransport } from './api/mock/legacy';
import { createMockClient } from './api/mock/server';
import { ApiError } from './api/transport';

/**
 * 设置 / onboarding（开源单机「接入大脑」）。
 *
 * 面板只投影 `POST /internal/v1/model/test-connection` 的属主响应：
 * ok / chat_ok / tools_ok 逐项按原值显示，缺失即「未声明」，错误按原文透出。
 * 这些用例钉住三件事：成功、工具不支持（chat 可用但 tools 不可用）、失败,
 * 以及 api_key 不落盘/不回显。
 */

function renderApp() {
  const { client, transport } = createMockClient(4, 10);
  render(<App client={client} mockTransport={transport} mode="mock" />);
  return { client, transport };
}

async function openSettings() {
  const { client, transport } = renderApp();
  const user = userEvent.setup();
  await screen.findByText('发布前检查与简报');
  await user.click(screen.getByRole('button', { name: '设置' }));
  await screen.findByRole('heading', { name: '接入大脑' });
  return { user, client, transport };
}

async function fillAndTest(user: UserEvent, input: { baseUrl: string; model: string; key?: string }) {
  await user.type(screen.getByLabelText('Provider base_url'), input.baseUrl);
  await user.type(screen.getByLabelText('模型 id'), input.model);
  await user.type(screen.getByLabelText('API key'), input.key ?? 'mock-connection-key');
  await user.click(screen.getByRole('button', { name: /测试连接/ }));
}

describe('设置 / onboarding 面板（mock 契约模式）', () => {
  it('侧栏「设置」进入设置页：接入大脑表单、BYO 密钥与语音可选说明，未测试不伪造结果', async () => {
    await openSettings();

    expect(screen.getByLabelText('Provider base_url')).toHaveValue('');
    expect(screen.getByLabelText('模型 id')).toHaveValue('');
    expect(screen.getByLabelText('API key')).toHaveValue('');
    expect(screen.getByLabelText('API key')).toHaveAttribute('type', 'password');
    // 三项没填全前按钮禁用：不发一次注定 400 的请求。
    expect(screen.getByRole('button', { name: /测试连接/ })).toBeDisabled();

    expect(screen.getByText('密钥只保存在本机（BYO）')).toBeInTheDocument();
    expect(screen.getByText('语音是可选项')).toBeInTheDocument();
    expect(screen.getByText('能力以探测为准')).toBeInTheDocument();
    expect(screen.getByText(/还没有测试结果/)).toBeInTheDocument();
    expect(screen.queryByText('测试结果')).toBeNull();
  });

  it('顶栏齿轮（打开设置）导航到同一设置页，标题取设置页投影', async () => {
    renderApp();
    const user = userEvent.setup();
    await screen.findByText('发布前检查与简报');
    await user.click(screen.getByRole('button', { name: '打开设置' }));

    await screen.findByRole('heading', { name: '接入大脑' });
    expect(screen.getByRole('heading', { name: '设置与接入' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '接入大脑' })).toBeInTheDocument();
  });

  it('测试连接成功：chat / tools 徽章、model 与 latency 全部来自属主响应；api_key 不回显', async () => {
    const { user } = await openSettings();
    await fillAndTest(user, { baseUrl: 'https://api.example.com/v1', model: 'example-chat', key: 'sk-do-not-echo' });

    await screen.findByRole('heading', { name: '测试结果' });
    expect(screen.getByText('连接 连通')).toBeInTheDocument();
    expect(screen.getByText('聊天 chat')).toBeInTheDocument();
    expect(screen.getByText('工具 tools')).toBeInTheDocument();
    expect(screen.getAllByText('支持')).toHaveLength(2);
    expect(screen.queryByText('不支持')).toBeNull();
    // model 是属主回传值；latency 来自响应，不是本地编造。
    expect(screen.getByText('example-chat')).toBeInTheDocument();
    expect(screen.getByText(/^\d+ ms$/)).toBeInTheDocument();
    expect(screen.queryByRole('alert')).toBeNull();
    // 密钥只随请求发送：结果与页面文本里都不出现。
    expect(document.body.textContent).not.toContain('sk-do-not-echo');
  });

  it('工具不支持：chat 支持 / tools 不支持，如实标注且不报错、不伪造工具支持', async () => {
    const { user } = await openSettings();
    await fillAndTest(user, { baseUrl: 'https://no-tools.example.com/v1', model: 'chat-only' });

    await screen.findByRole('heading', { name: '测试结果' });
    expect(screen.getByText('连接 连通')).toBeInTheDocument();
    expect(screen.getByText('支持')).toBeInTheDocument();
    expect(screen.getByText('不支持')).toBeInTheDocument();
    expect(screen.getByText(/tools_ok=false/)).toBeInTheDocument();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('属主返回 ok=false + error：显示未连通与原文错误，不显示成功徽章', async () => {
    const { user } = await openSettings();
    await fillAndTest(user, { baseUrl: 'https://unreachable.example.com/v1', model: 'offline-model' });

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('connect failed');
    await screen.findByRole('heading', { name: '测试结果' });
    expect(screen.getByText('连接 未连通')).toBeInTheDocument();
    expect(screen.getAllByText('不支持')).toHaveLength(2);
    expect(screen.queryByText('连接 连通')).toBeNull();
    expect(screen.queryByText('支持')).toBeNull();
  });

  it('请求本身失败（非 2xx）：透出契约错误，不渲染结果、不补成功', async () => {
    const { user, client } = await openSettings();
    vi.spyOn(client, 'testModelConnection').mockRejectedValue(new ApiError(503, {
      code: 'UPSTREAM_UNAVAILABLE', message: 'model owner is not configured', retryable: true, request_id: 'req_x',
    }));

    await fillAndTest(user, { baseUrl: 'https://api.example.com/v1', model: 'example-chat' });

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('model owner is not configured');
    expect(screen.queryByText('测试结果')).toBeNull();
    expect(screen.queryByText(/还没有测试结果/)).toBeNull();
  });

  it('base_url 不是 http(s) URL：本地拦下，不发请求', async () => {
    const { user, client } = await openSettings();
    const spy = vi.spyOn(client, 'testModelConnection');

    await fillAndTest(user, { baseUrl: 'api.example.com/v1', model: 'example-chat' });

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('base_url 必须是带 http:// 或 https:// 的完整 URL');
    expect(spy).not.toHaveBeenCalled();
    expect(screen.queryByText('测试结果')).toBeNull();
  });

  it('属主未声明 ok/chat/tools：逐项显示「未声明」，不把缺省渲染成成功', async () => {
    const { user, client } = await openSettings();
    vi.spyOn(client, 'testModelConnection').mockResolvedValue({
      ok: null, chat_ok: null, tools_ok: null, model: '', latency_ms: null, error: null,
    });

    await fillAndTest(user, { baseUrl: 'https://api.example.com/v1', model: 'example-chat' });

    await screen.findByRole('heading', { name: '测试结果' });
    expect(screen.getByText('连接 未声明')).toBeInTheDocument();
    // chat / tools / latency 三处都是未声明；不出现任何「支持」或「连通」。
    expect(screen.getAllByText('未声明').length).toBeGreaterThanOrEqual(3);
    expect(screen.queryByText('支持')).toBeNull();
    expect(screen.queryByText('连接 连通')).toBeNull();
    expect(screen.getByText('属主未返回')).toBeInTheDocument();
  });

  it('legacy 模式：设置页降级说明，不提供假的连接测试', async () => {
    const client = new LegacyClient(new FakeLegacyTransport());
    render(<App client={client} mode="legacy" />);
    const user = userEvent.setup();
    await screen.findByText('legacy 会话');
    await user.click(screen.getByRole('button', { name: '设置' }));

    expect(screen.getByText('legacy 模式不提供模型连接测试')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /测试连接/ })).toBeNull();
  });
});
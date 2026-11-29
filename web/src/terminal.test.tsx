import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import App from './App';
import { WorkbenchClient } from './api/client';
import { createMockClient } from './api/mock/server';
import { ApiError } from './api/transport';
import type { ApiTransport } from './api/transport';

const REQUEST_ID = 'req_019b0000-0000-7000-8000-000000000001';

function renderMockApp() {
  const { client, transport } = createMockClient(4, 10);
  render(<App client={client} mockTransport={transport} mode="mock" />);
  return { client, transport };
}

async function openIde() {
  const user = userEvent.setup();
  await screen.findByText('发布前检查与简报');
  await user.click(screen.getByRole('button', { name: 'IDE' }));
  await screen.findByLabelText('编辑 README.md', {}, { timeout: 6000 });
  return user;
}

/**
 * 真实 gateway 形状 fake：除终端面外都正常应答（会话/状态/模型/工具/记忆扩展面），
 * 终端前缀一律 404 —— 与「gateway 还没代理 terminal 路由」的 HTTP 模式一致。
 */
class TerminalUnwiredTransport implements ApiTransport {
  async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const method = (init.method ?? 'GET').toUpperCase();
    const [pathname] = path.split('?');
    if (method === 'GET' && pathname === '/api/sessions') {
      return [{ id: 'ses_019b0000-0000-7000-8000-000000000010', title: '真实会话', updated_at: 1784000000, has_summary: false, compacted_upto: 0 }] as T;
    }
    if (method === 'GET' && /^\/api\/sessions\/[^/]+\/messages$/.test(pathname)) return [] as T;
    if (method === 'GET' && pathname === '/api/v1/status') {
      return {
        status: 'ok', service: 'gateway', version: '0.1.0', schema_version: '1',
        time: '2026-11-23T10:00:00Z', replay_window_seconds: 3600, replay_capacity: 10000, feature_flags: {},
      } as T;
    }
    if (method === 'GET' && pathname === '/internal/v1/models') return { data: [{ id: 'dumate-lite' }] } as T;
    if (method === 'GET' && pathname === '/internal/v1/tools') return { tools: [] } as T;
    if (method === 'GET' && pathname === '/internal/v1/memory-candidates') return { candidates: [] } as T;
    if (method === 'GET' && pathname === '/internal/v1/embedding-profiles') return { profiles: [] } as T;
    throw this.notFound(`${method} ${pathname}`);
  }

  async requestText(path: string): Promise<string> {
    throw this.notFound(`GET ${path}`);
  }

  async stream(path: string): Promise<Response> {
    throw this.notFound(`STREAM ${path}`);
  }

  private notFound(target: string): ApiError {
    return new ApiError(404, {
      code: 'NOT_FOUND',
      message: `gateway 无该路由：${target}`,
      retryable: false,
      request_id: REQUEST_ID,
    });
  }
}

describe('IDE 终端面板（契约假设，additive）', () => {
  it('面板渲染：文件编辑器保留，新增终端会话区（会话栏/输出/输入）', async () => {
    renderMockApp();
    await openIde();

    // 既有 IDE 文件编辑入口未被改动。
    expect(screen.getByLabelText('编辑 README.md')).toBeInTheDocument();
    expect(screen.getByText('revision 1')).toBeInTheDocument();

    // 新增终端会话控件。
    expect(screen.getByRole('button', { name: '新建终端会话' })).toBeInTheDocument();
    expect(screen.getByLabelText('终端输入')).toBeInTheDocument();
    expect(screen.getByLabelText('终端输出')).toBeInTheDocument();
    expect(screen.getByText('无终端会话')).toBeInTheDocument();
    expect(screen.getByText('契约 mock · 不执行 shell')).toBeInTheDocument();
  });

  it('mock 契约往返：新建会话 → 写入 → 输出尾部显示 → 关闭会话', async () => {
    renderMockApp();
    const user = await openIde();

    await user.click(screen.getByRole('button', { name: '新建终端会话' }));
    // 右栏也有 role=tab，这里按会话内容（mock-shell）限定终端会话 tab。
    const tab = await screen.findByRole('tab', { name: /mock-shell/ }, { timeout: 6000 });
    expect(tab).toHaveTextContent('运行中');

    const output = screen.getByLabelText('终端输出');
    await waitFor(() => expect(output.textContent).toContain('[mock] 终端会话已创建'), { timeout: 6000 });

    const input = screen.getByLabelText('终端输入');
    await waitFor(() => expect(input).toBeEnabled(), { timeout: 6000 });
    await user.type(input, 'echo hello');
    await user.click(screen.getByRole('button', { name: '发送终端输入' }));

    await waitFor(() => {
      const text = screen.getByLabelText('终端输出').textContent ?? '';
      expect(text).toContain('$ echo hello');
      expect(text).toContain('[mock] 未执行真实 shell：echo hello');
    }, { timeout: 6000 });

    await user.click(screen.getByRole('button', { name: '关闭终端会话' }));
    await waitFor(() => expect(screen.queryByRole('tab', { name: /mock-shell/ })).toBeNull(), { timeout: 6000 });
    expect(screen.getByText('无终端会话')).toBeInTheDocument();
    expect(screen.getByLabelText('终端输出').textContent).not.toContain('$ echo hello');
  });

  it('http 模式 404：如实显示「终端 API 未接线」，不渲染任何伪造输出', async () => {
    const client = new WorkbenchClient(new TerminalUnwiredTransport());
    render(<App client={client} mode="http" />);
    const user = userEvent.setup();
    await screen.findByText('真实会话');
    await user.click(screen.getByRole('button', { name: 'IDE' }));

    expect(screen.getByText('无终端会话')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '新建终端会话' }));

    const alert = await screen.findByText(/终端 API 未接线/, {}, { timeout: 6000 });
    expect(alert).toBeInTheDocument();
    expect(alert.textContent).toContain('404');
    expect(alert.textContent).toContain('契约假设');
    // 未接线 = 无会话、无输出：不拿 mock 文本或本地提示行冒充终端。
    expect(screen.getByText('无终端会话')).toBeInTheDocument();
    expect(screen.queryByRole('tab', { name: /mock-shell|shell 未声明/ })).toBeNull();
    expect(screen.queryByText(/\[mock\]/)).toBeNull();
    expect(screen.getByLabelText('终端输出').textContent).not.toContain('[mock]');
    expect(screen.getByLabelText('终端输入')).toBeDisabled();
  });
});
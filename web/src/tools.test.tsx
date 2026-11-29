import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import App from './App';
import { LegacyClient } from './api/legacy';
import { FakeLegacyTransport } from './api/mock/legacy';
import { createMockClient } from './api/mock/server';
import { tools as toolSpecs, toolsPayload } from './api/mock/fixtures';
import { normalizeTools } from './api/normalize';
import { ApiError } from './api/transport';
import type { ToolSpec } from './api/types';

/**
 * 工具面板（GET /internal/v1/tools）。
 *
 * 真实 tools 属主只透传 name/description/parameters/permissions/side_effecting，
 * 契约完整 ToolSpec 才带 owner/risk/approval/idempotency/timeout_ms。面板必须诚实投影：
 * 缺失字段显示「未声明」，side_effecting 未声明时不按 risk 猜副作用。
 */

function renderApp() {
  const { client, transport } = createMockClient(4, 10);
  render(<App client={client} mockTransport={transport} mode="mock" />);
  return { client, transport };
}

async function openTools() {
  const utils = renderApp();
  const user = userEvent.setup();
  await screen.findByText('发布前检查与简报');
  await user.click(screen.getByRole('button', { name: '工具' }));
  await screen.findByText('工具注册表');
  return { ...utils, user };
}

/** 行级断言：工具名所在的 article 是这条 ToolSpec 的渲染单元。 */
function rowOf(name: string): HTMLElement {
  const row = screen.getByText(name).closest('article');
  if (!row) throw new Error(`未找到 ${name} 的行`);
  return row;
}

describe('normalizeTools（真实 tools 信封形状）', () => {
  it('{"tools":[…]} 信封解包；完整条目原样保留；最小条目诚实回退', () => {
    const normalized = normalizeTools(toolsPayload);
    expect(normalized.map((tool) => tool.name)).toEqual([
      'read_file', 'write_file', 'search_files', 'web_search', 'run_shell', 'desktop_click',
    ]);
    // 契约完整条目：所有字段原样保留（schema 同时落在 parameters 与 input_schema）。
    expect(normalized[0]).toEqual(toolSpecs[0]);
    // 最小条目只有 name/description/parameters/permissions/side_effecting。
    expect(normalized.find((tool) => tool.name === 'desktop_click')).toMatchObject({
      owner: 'unknown', risk: 'unknown', approval: 'unknown', idempotency: 'unknown',
      version: '', side_effecting: true, legacy: null,
      timeout_ms: { default: 0, maximum: 0 },
      permissions: { required_scopes: ['desktop:control'], workspace: 'unknown' },
      parameters: {
        type: 'object',
        properties: { x: { type: 'integer' }, y: { type: 'integer' } },
        required: ['x', 'y'],
      },
    });
  });

  it('缺 name 的条目丢弃；side_effecting 缺失归一化为 null；非数组回退空数组', () => {
    const normalized = normalizeTools({
      tools: [
        { description: '没有名字' },
        { id: 'ping', risk: 'read', parameters: { type: 'object', properties: { host: { type: 'string' } } } },
      ],
    });
    expect(normalized).toHaveLength(1);
    expect(normalized[0]).toMatchObject({ name: 'ping', risk: 'read', side_effecting: null });
    expect(normalizeTools(null)).toEqual([]);
    expect(normalizeTools({ tools: 'not-array' })).toEqual([]);
    expect(normalizeTools({ other: [] })).toEqual([]);
  });
});

describe('WorkbenchClient.listTools（复用既有客户端）', () => {
  it('走 /internal/v1/tools：信封解包 + 字段归一化，side_effecting 可直接渲染', async () => {
    const { client } = renderApp();
    const tools = await client.listTools();
    expect(tools.map((tool) => tool.name)).toContain('desktop_click');
    expect(tools.filter((tool) => tool.side_effecting === true).map((tool) => tool.name))
      .toEqual(['write_file', 'run_shell', 'desktop_click']);
    expect(tools.find((tool) => tool.name === 'read_file')).toMatchObject({
      side_effecting: false, risk: 'read', approval: 'never',
    });
  });
});

describe('工具面板（mock 契约模式）', () => {
  it('列出工具：name/description/权限徽章/参数摘要，只读与副作用计数如实', async () => {
    await openTools();

    expect(screen.getByRole('heading', { name: '工具' })).toBeInTheDocument();
    expect(screen.getByText('只读 ToolSpec 注册表 · 副作用徽章只看属主声明的 side_effecting')).toBeInTheDocument();
    expect(screen.getByText('6 个 · 3 个只读 · 3 个有副作用 · 0 个副作用未声明')).toBeInTheDocument();

    const readFile = rowOf('read_file');
    expect(readFile).toHaveTextContent('读取 workspace 内文本文件');
    expect(within(readFile).getByText('v1.0.0')).toBeInTheDocument();
    expect(within(readFile).getByText('artifacts')).toBeInTheDocument();
    expect(within(readFile).getByText('artifacts:read')).toBeInTheDocument();
    expect(within(readFile).getByText('workspace read')).toBeInTheDocument();
    expect(within(readFile).getByText('risk read')).toBeInTheDocument();
    expect(within(readFile).getByText('审批 never')).toBeInTheDocument();
    expect(within(readFile).getByText('幂等 idempotent')).toBeInTheDocument();
    expect(within(readFile).getByText('超时 10s（上限 30s）')).toBeInTheDocument();
    expect(within(readFile).getByText('参数 path*（* 必填）')).toBeInTheDocument();
    expect(within(readFile).getByText('legacy 别名 read_file · 返回字符串结果')).toBeInTheDocument();

    const writeFile = rowOf('write_file');
    expect(within(writeFile).getByText('artifacts:write')).toBeInTheDocument();
    expect(within(writeFile).getByText('审批 policy')).toBeInTheDocument();
    expect(within(writeFile).getByText('参数 path*、content*（* 必填）')).toBeInTheDocument();
  });

  it('副作用徽章：write_file/run_shell/desktop_click 标「有副作用」，只读工具标「只读」', async () => {
    await openTools();

    for (const name of ['write_file', 'run_shell', 'desktop_click']) {
      const badge = within(rowOf(name)).getByText('有副作用');
      expect(badge).toHaveClass('voice-flag', 'bad');
    }
    for (const name of ['read_file', 'search_files', 'web_search']) {
      expect(within(rowOf(name)).getByText('只读')).toHaveClass('voice-flag', 'ok');
    }
    expect(screen.getAllByText('有副作用')).toHaveLength(3);
    expect(screen.getAllByText('只读')).toHaveLength(3);
  });

  it('最小条目：owner/risk/审批/幂等/超时/workspace 全显示「未声明」，不按 risk 猜', async () => {
    await openTools();
    const minimal = rowOf('desktop_click');

    expect(minimal).toHaveTextContent('模拟桌面点击坐标');
    expect(within(minimal).getByText('owner 未声明')).toBeInTheDocument();
    expect(within(minimal).getByText('risk 未声明')).toBeInTheDocument();
    expect(within(minimal).getByText('审批 未声明')).toBeInTheDocument();
    expect(within(minimal).getByText('幂等 未声明')).toBeInTheDocument();
    expect(within(minimal).getByText('超时 未声明')).toBeInTheDocument();
    expect(within(minimal).getByText('workspace 未声明')).toBeInTheDocument();
    expect(within(minimal).getByText('desktop:control')).toBeInTheDocument();
    expect(within(minimal).getByText('参数 x*、y*（* 必填）')).toBeInTheDocument();
    // side_effecting 是属主显式声明的 true，不是从 risk 推导出来的。
    expect(within(minimal).getByText('有副作用')).toBeInTheDocument();
  });

  it('刷新重读注册表：外部变更后列表与计数随之更新', async () => {
    const { user, client } = await openTools();
    vi.spyOn(client, 'listTools').mockResolvedValue([{ ...toolSpecs[0], name: 'ping', description: '只读探针' }]);

    await user.click(screen.getByRole('button', { name: '刷新' }));

    await screen.findByText('ping');
    expect(screen.getByText('1 个 · 1 个只读 · 0 个有副作用 · 0 个副作用未声明')).toBeInTheDocument();
    expect(screen.queryByText('write_file')).toBeNull();
    expect(within(rowOf('ping')).getByText('只读探针')).toBeInTheDocument();
  });

  it('刷新失败：清空清单并报契约错误，不保留旧快照冒充当前注册表', async () => {
    const { user, client } = await openTools();
    vi.spyOn(client, 'listTools').mockRejectedValue(new ApiError(503, {
      code: 'UPSTREAM_UNAVAILABLE', message: 'tools upstream is not configured', retryable: true, request_id: 'req_x',
    }));

    await user.click(screen.getByRole('button', { name: '刷新' }));

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('tools upstream is not configured');
    expect(screen.queryByText('write_file')).toBeNull();
    expect(screen.queryByText(/个有副作用/)).toBeNull();
    // 有错误时不显示空表：empty state 只在「读取成功且为空」时出现。
    expect(screen.queryByText('工具清单为空')).toBeNull();
  });

  it('首读中：显示 loading，不用空表冒充空注册表', async () => {
    const { client, transport } = createMockClient(4, 10);
    let release: (tools: ToolSpec[]) => void = () => undefined;
    vi.spyOn(client, 'listTools').mockImplementation(() => new Promise<ToolSpec[]>((resolve) => { release = resolve; }));
    render(<App client={client} mockTransport={transport} mode="mock" />);
    const user = userEvent.setup();
    await screen.findByText('发布前检查与简报');
    await user.click(screen.getByRole('button', { name: '工具' }));

    expect(await screen.findByText('正在读取工具清单…')).toBeInTheDocument();
    expect(screen.queryByText('工具清单为空')).toBeNull();

    release([toolSpecs[0]]);
    await screen.findByText('工具注册表');
    expect(screen.getByText('1 个 · 1 个只读 · 0 个有副作用 · 0 个副作用未声明')).toBeInTheDocument();
  });

  it('空清单：如实显示「工具清单为空」，不补假条目', async () => {
    const { client, transport } = createMockClient(4, 10);
    vi.spyOn(client, 'listTools').mockResolvedValue([]);
    render(<App client={client} mockTransport={transport} mode="mock" />);
    const user = userEvent.setup();
    await screen.findByText('发布前检查与简报');
    await user.click(screen.getByRole('button', { name: '工具' }));

    await screen.findByText('工具清单为空');
    expect(screen.getByText(/这里不补假条目/)).toBeInTheDocument();
    expect(screen.queryByText('read_file')).toBeNull();
    expect(screen.queryByText('工具注册表')).toBeNull();
  });

  it('启动读取失败：只降级工具面，展示契约错误且不渲染假条目', async () => {
    const { client, transport } = createMockClient(4, 10);
    vi.spyOn(client, 'listTools').mockRejectedValue(new ApiError(503, {
      code: 'UPSTREAM_UNAVAILABLE', message: 'GET /internal/v1/tools is not wired', retryable: true, request_id: 'req_x',
    }));
    render(<App client={client} mockTransport={transport} mode="mock" />);
    const user = userEvent.setup();
    await screen.findByText('发布前检查与简报');
    await user.click(screen.getByRole('button', { name: '工具' }));

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('GET /internal/v1/tools is not wired');
    expect(screen.queryByText('read_file')).toBeNull();
    expect(screen.queryByText('工具清单为空')).toBeNull();
    await waitFor(() => expect(screen.getByRole('button', { name: '刷新' })).toBeEnabled());
  });

  it('总览面板可跳转到工具面板（不重复两套注册表）', async () => {
    renderApp();
    const user = userEvent.setup();
    await screen.findByText('发布前检查与简报');
    await user.click(screen.getByRole('button', { name: '技能与 MCP' }));
    await user.click(screen.getByRole('button', { name: '打开工具面板（副作用与参数摘要）' }));
    await screen.findByText('工具注册表');
    expect(screen.getByRole('heading', { name: '工具' })).toBeInTheDocument();
  });

  it('legacy 模式：只投影 name/description，明确声明其余字段不可知', async () => {
    const client = new LegacyClient(new FakeLegacyTransport());
    render(<App client={client} mode="legacy" />);
    const user = userEvent.setup();
    await screen.findByText('legacy 会话');
    await user.click(screen.getByRole('button', { name: '工具' }));

    expect(screen.getByText('工具列表（legacy 投影）')).toBeInTheDocument();
    expect(screen.getByText('读取文件')).toBeInTheDocument();
    expect(screen.getByText('list_dir')).toBeInTheDocument();
    expect(screen.getAllByText('副作用未声明')).toHaveLength(2);
    expect(screen.getAllByText(/legacy 应答不含参数 schema \/ permissions \/ risk \/ 审批/)).toHaveLength(2);
    expect(screen.queryByText('工具注册表')).toBeNull();
    expect(screen.queryByText('只读')).toBeNull();
  });
});
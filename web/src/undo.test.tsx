import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import App from './App';
import { LegacyClient } from './api/legacy';
import { FakeLegacyTransport } from './api/mock/legacy';
import { createMockClient } from './api/mock/server';
import { ApiError } from './api/transport';

const ACTION_FILE = 'act_019b0000-0000-7000-8000-00000000a001';
const ACTION_SKILL = 'act_019b0000-0000-7000-8000-00000000a002';
const ACTION_MEMORY = 'act_019b0000-0000-7000-8000-00000000a003';

function renderApp() {
  const { client, transport } = createMockClient(4, 10);
  render(<App client={client} mockTransport={transport} mode="mock" />);
  return { client, transport };
}

async function openUndo() {
  const { client, transport } = renderApp();
  const user = userEvent.setup();
  await screen.findByText('发布前检查与简报');
  await user.click(screen.getByRole('button', { name: '撤销' }));
  await screen.findByText('reports/release-brief.md');
  return { user, client, transport };
}

/** 行级断言：target 所在的 article 是这一条动作的渲染单元。 */
function rowOf(target: string): HTMLElement {
  const row = screen.getByText(target).closest('article');
  if (!row) throw new Error(`未找到 ${target} 的行`);
  return row;
}

describe('撤销面板（mock 契约模式）', () => {
  it('列出可逆动作：target/kind/applied_at/undone 徽章与可撤销计数', async () => {
    await openUndo();

    expect(screen.getByText('撤销与重做')).toBeInTheDocument();
    expect(screen.getByText('3 条 · 2 条可撤销 · 1 条可重做')).toBeInTheDocument();
    expect(screen.getByText('file.write')).toBeInTheDocument();
    expect(screen.getByText('skills.toggle')).toBeInTheDocument();
    expect(screen.getByText('memory.forget')).toBeInTheDocument();
    expect(screen.getByText('fixture.writer')).toBeInTheDocument();
    expect(screen.getByText('mem_019b0000-0000-7000-8000-0000000000b1')).toBeInTheDocument();
    expect(screen.getAllByText('未撤销')).toHaveLength(2);
    expect(screen.getAllByText('已撤销')).toHaveLength(1);

    // before/after 只给形状摘要，不整段打印 payload
    expect(screen.getByText(/before \{revision, sha256\} → after \{revision, sha256\}/)).toBeInTheDocument();
    expect(screen.getByText(/before \{text, revision\} → after null/)).toBeInTheDocument();
    expect(screen.getByText(/applied_at 2026-11-21T10:12:00Z · run run_019b0000-0000-7000-8000-000000000003/)).toBeInTheDocument();
    // 无 run 上下文的旁路动作如实说明
    expect(screen.getByText(/run 无 run 上下文/)).toBeInTheDocument();

    // 方向由 undone 决定：已应用的只能撤销，已撤销的只能重做
    expect(within(rowOf('reports/release-brief.md')).getByRole('button', { name: `撤销 ${ACTION_FILE}` })).toBeEnabled();
    expect(within(rowOf('reports/release-brief.md')).getByRole('button', { name: `重做 ${ACTION_FILE}` })).toBeDisabled();
    expect(within(rowOf('fixture.writer')).getByRole('button', { name: `重做 ${ACTION_SKILL}` })).toBeEnabled();
    expect(within(rowOf('fixture.writer')).getByRole('button', { name: `撤销 ${ACTION_SKILL}` })).toBeDisabled();
    expect(within(rowOf('mem_019b0000-0000-7000-8000-0000000000b1')).getByRole('button', { name: `撤销 ${ACTION_MEMORY}` })).toBeEnabled();

    // 诚实边界：说明恢复的是 before 快照、冲突必须重读
    expect(screen.getByText('撤销语义（诚实边界）')).toBeInTheDocument();
    expect(screen.getByText(/undo 只把 target 写回日志里记下的 before 快照/)).toBeInTheDocument();
    expect(screen.getByText(/属主以冲突拒绝而不是静默覆盖/)).toBeInTheDocument();
  });

  it('撤销一条：走 POST undo，随后重读日志，行徽章与计数同步翻转', async () => {
    const { user } = await openUndo();
    await user.click(screen.getByRole('button', { name: `撤销 ${ACTION_FILE}` }));

    await waitFor(() => expect(within(rowOf('reports/release-brief.md')).getByText('已撤销')).toBeInTheDocument());
    expect(screen.getByText('3 条 · 1 条可撤销 · 2 条可重做')).toBeInTheDocument();
    expect(within(rowOf('reports/release-brief.md')).getByRole('button', { name: `撤销 ${ACTION_FILE}` })).toBeDisabled();
    expect(within(rowOf('reports/release-brief.md')).getByRole('button', { name: `重做 ${ACTION_FILE}` })).toBeEnabled();
    expect(await screen.findByText(`已撤销 ${ACTION_FILE}`)).toBeInTheDocument();
  });

  it('重做一条：走 POST redo，回到未撤销', async () => {
    const { user } = await openUndo();
    await user.click(screen.getByRole('button', { name: `重做 ${ACTION_SKILL}` }));

    await waitFor(() => expect(within(rowOf('fixture.writer')).getByText('未撤销')).toBeInTheDocument());
    // 重做后三条都处于「已应用」：3 条可撤销、0 条可重做
    expect(screen.getByText('3 条 · 3 条可撤销 · 0 条可重做')).toBeInTheDocument();
    expect(within(rowOf('fixture.writer')).getByRole('button', { name: `重做 ${ACTION_SKILL}` })).toBeDisabled();
    expect(within(rowOf('fixture.writer')).getByRole('button', { name: `撤销 ${ACTION_SKILL}` })).toBeEnabled();
    expect(await screen.findByText(`已重做 ${ACTION_SKILL}`)).toBeInTheDocument();
  });

  it('busy 态按行：该行按钮变成「撤销中…」并禁用，其他行仍可操作', async () => {
    const { user, client } = await openUndo();
    let release: () => void = () => undefined;
    vi.spyOn(client, 'undoAction').mockImplementation(() => new Promise<void>((resolve) => { release = resolve; }));

    await user.click(screen.getByRole('button', { name: `撤销 ${ACTION_FILE}` }));
    await screen.findByText('撤销中…');
    expect(screen.getByRole('button', { name: `撤销 ${ACTION_FILE}` })).toBeDisabled();
    expect(screen.getByRole('button', { name: `重做 ${ACTION_FILE}` })).toBeDisabled();
    // 其他行不受这一行的 busy 影响（撤销/重做是逐 action 的）
    expect(screen.getByRole('button', { name: `撤销 ${ACTION_MEMORY}` })).toBeEnabled();
    expect(screen.getByRole('button', { name: `重做 ${ACTION_SKILL}` })).toBeEnabled();

    release();
    await waitFor(() => expect(screen.queryByText('撤销中…')).toBeNull());
  });

  it('撤销被属主拒绝（409 冲突）：展示错误并要求重读，不伪造成功', async () => {
    const { user, client } = await openUndo();
    vi.spyOn(client, 'undoAction').mockRejectedValue(new ApiError(409, {
      code: 'CONFLICT', message: 'target changed since applied_at', retryable: false, request_id: 'req_x',
    }));
    await user.click(screen.getByRole('button', { name: `撤销 ${ACTION_FILE}` }));

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('target changed since applied_at');
    expect(alert).toHaveTextContent('列表未更新，请点「刷新」重新读取后再试');
    // 清单没被本地改写：这一行仍是未撤销
    expect(within(rowOf('reports/release-brief.md')).getByText('未撤销')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '刷新' })).toBeEnabled();
  });

  it('读取失败：展示契约错误，不渲染假条目', async () => {
    const { client } = renderApp();
    const user = userEvent.setup();
    vi.spyOn(client, 'listUndo').mockRejectedValue(new ApiError(503, {
      code: 'UPSTREAM_UNAVAILABLE', message: 'undo log upstream is not configured', retryable: true, request_id: 'req_x',
    }));
    await screen.findByText('发布前检查与简报');
    await user.click(screen.getByRole('button', { name: '撤销' }));

    const alert = await screen.findByRole('alert', {}, { timeout: 6000 });
    expect(alert).toHaveTextContent('undo log upstream is not configured');
    expect(screen.queryByText('reports/release-brief.md')).toBeNull();
    expect(screen.queryByText(/条可撤销/)).toBeNull();
  });

  it('空清单：如实显示撤销日志为空，不补假条目', async () => {
    const { client } = renderApp();
    const user = userEvent.setup();
    vi.spyOn(client, 'listUndo').mockResolvedValue([]);
    await screen.findByText('发布前检查与简报');
    await user.click(screen.getByRole('button', { name: '撤销' }));

    await screen.findByText('撤销日志为空');
    expect(screen.getByText(/这里不补假条目/)).toBeInTheDocument();
    expect(screen.queryByText('可逆动作')).toBeNull();
  });

  it('刷新重新读日志：外部变更后列表随之更新', async () => {
    const { user, client } = await openUndo();
    const spy = vi.spyOn(client, 'listUndo').mockResolvedValue([{
      action_id: ACTION_FILE, workspace_id: 'ws_019b0000-0000-7000-8000-000000000002', run_id: null,
      kind: 'file.write', target: 'reports/release-brief.md',
      before: { revision: 0 }, after: { revision: 1 },
      applied_at: '2026-11-21T10:12:00Z', undone: true,
    }]);
    await user.click(screen.getByRole('button', { name: '刷新' }));

    await waitFor(() => expect(spy).toHaveBeenCalledTimes(1));
    await screen.findByText('1 条 · 0 条可撤销 · 1 条可重做');
    expect(screen.getByText('已撤销')).toBeInTheDocument();
  });

  it('legacy 模式：撤销面板降级提示', async () => {
    const client = new LegacyClient(new FakeLegacyTransport());
    render(<App client={client} mode="legacy" />);
    const user = userEvent.setup();
    await screen.findByText('legacy 会话');
    await user.click(screen.getByRole('button', { name: '撤销' }));
    expect(screen.getByText('legacy 模式不提供撤销面')).toBeInTheDocument();
  });
});
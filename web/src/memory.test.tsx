import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import App from './App';
import { LegacyClient } from './api/legacy';
import { FakeLegacyTransport } from './api/mock/legacy';
import { createMockClient } from './api/mock/server';
import { ApiError } from './api/transport';
import type { MemorySearchResponse } from './api/types';

const HIT_TEXT = '发布简报必须列出构建、测试和未验收项，不把 mock 结果称为真实验收。';
const PROPOSED_ID = 'cand_019b0000-0000-7000-8000-000000000041';

function renderApp() {
  const { client, transport } = createMockClient(4, 10);
  render(<App client={client} mockTransport={transport} mode="mock" />);
  return { client, transport };
}

async function openMemory() {
  const context = renderApp();
  const user = userEvent.setup();
  await screen.findByText('发布前检查与简报');
  await user.click(screen.getByRole('button', { name: '记忆' }));
  await screen.findByText(HIT_TEXT);
  return { ...context, user };
}

const EMOTION_NOT_WIRED = new ApiError(404, {
  code: 'NOT_FOUND',
  message: 'Mock 未实现该契约路径：GET /internal/v1/emotion-state',
  retryable: false,
  request_id: 'req_x',
});

describe('记忆面板（mock 契约模式）', () => {
  it('召回结果 + 候选状态计数 + 情绪状态维度全部如实渲染', async () => {
    await openMemory();
    expect(screen.getByText('2 条 · 待确认 2 · 已采纳 0 · 已拒绝 0')).toBeInTheDocument();
    expect(screen.getByText('12 个维度 · GET /internal/v1/emotion-state')).toBeInTheDocument();
    // 5 激素 + 7 关系维：中文标签由面板词表映射，数值来自属主（两位小数）。
    expect(screen.getByText('催产素 0.63')).toBeInTheDocument();
    expect(screen.getByText('多巴胺 0.41')).toBeInTheDocument();
    expect(screen.getByText('死亡恐惧 0.08')).toBeInTheDocument();
    expect(screen.getByText(/最近一次显式变化 2026-11-21T08:00:00.000Z/)).toBeInTheDocument();
    expect(screen.getByText(/基线 0.50/)).toBeInTheDocument();
    expect(screen.getByText(/半衰期 12\.0h 惰性衰减/)).toBeInTheDocument();
    // 衰减不落盘：显式存储值与衰减后读值分开呈现。
    expect(screen.getByText(/显式存储值（未衰减）：催产素 0\.80/)).toBeInTheDocument();
  });

  it('情绪状态 API 未接线：如实报错，不显示任何激素/关系数值', async () => {
    const { client } = renderApp();
    const user = userEvent.setup();
    await screen.findByText('发布前检查与简报');
    vi.spyOn(client, 'emotionState').mockRejectedValue(EMOTION_NOT_WIRED);
    await user.click(screen.getByRole('button', { name: '记忆' }));
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('情绪状态不可用：Mock 未实现该契约路径：GET /internal/v1/emotion-state');
    expect(screen.queryByText('催产素 0.63')).toBeNull();
    expect(screen.getByText(/不回退成本地编造的激素数值/)).toBeInTheDocument();
  });

  it('属主未返回任何维度：诚实空态，不补基线数值', async () => {
    const { client } = renderApp();
    const user = userEvent.setup();
    await screen.findByText('发布前检查与简报');
    vi.spyOn(client, 'emotionState').mockResolvedValue({
      workspace_id: '', owner_principal_id: '', values: {}, stored_values: null,
      changed_at: null, seconds_since_change: null, baseline: null, decay_half_life_seconds: null,
    });
    await user.click(screen.getByRole('button', { name: '记忆' }));
    await screen.findByText('属主未返回任何激素/关系维度');
    expect(screen.getByText('0 个维度 · GET /internal/v1/emotion-state')).toBeInTheDocument();
    expect(screen.getByText(/不补基线、不推算/)).toBeInTheDocument();
  });

  it('候选状态：拒绝与采纳后计数与徽章同步（promoted / rejected）', async () => {
    const { client, transport } = createMockClient(4, 10);
    await client.rejectCandidate(PROPOSED_ID, 1);
    await client.approveCandidate('cand_019b0000-0000-7000-8000-000000000042', 2);
    render(<App client={client} mockTransport={transport} mode="mock" />);
    const user = userEvent.setup();
    await screen.findByText('发布前检查与简报');
    await user.click(screen.getByRole('button', { name: '记忆' }));
    await screen.findByText('2 条 · 待确认 0 · 已采纳 1 · 已拒绝 1');
    expect(screen.getByText('已拒绝')).toBeInTheDocument();
    expect(screen.getByText('已采纳')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '采纳' })).toBeNull();
  });

  it('召回空结果：空态说明，不用最近记忆填充', async () => {
    const { user } = await openMemory();
    const input = screen.getByLabelText('检索记忆');
    await user.clear(input);
    await user.type(input, 'zzzz');
    await user.click(screen.getByRole('button', { name: '检索' }));
    await screen.findByText('没有匹配记忆');
    expect(screen.getByText(/不会用无关的最近记忆填充结果/)).toBeInTheDocument();
  });

  it('召回字段缺失：ID/revision/score/text/kind 诚实回退，不伪造值', async () => {
    const { client } = renderApp();
    const user = userEvent.setup();
    await screen.findByText('发布前检查与简报');
    const malformed = {
      query: '发布', mode: 'hybrid', embedding_profile_id: null,
      hits: [{ memory_id: '', text: '', kind: 'unknown', score: Number.NaN, revision: Number.NaN }],
    } as unknown as MemorySearchResponse;
    vi.spyOn(client, 'searchMemories').mockResolvedValue(malformed);
    await user.click(screen.getByRole('button', { name: '记忆' }));
    await screen.findByText('（属主未返回 text）');
    expect(screen.getByText('未声明类型（unknown）')).toBeInTheDocument();
    expect(screen.getByText('memory_id 未声明')).toBeInTheDocument();
    expect(screen.getByText('revision 未声明')).toBeInTheDocument();
    expect(screen.getByText(/score 未声明 · 无法跨 mode\/profile 比较/)).toBeInTheDocument();
    // memory_id 缺失时不能发遗忘请求：按钮 fail-closed。
    expect(screen.getByRole('button', { name: '遗忘' })).toBeDisabled();
  });

  it('legacy 模式：只有文本投影，候选与情绪状态标明不可用', async () => {
    render(<App client={new LegacyClient(new FakeLegacyTransport())} mode="legacy" />);
    const user = userEvent.setup();
    await screen.findByText('legacy 会话');
    await user.click(screen.getByRole('button', { name: '记忆' }));
    await screen.findByText('legacy 记忆：发布前要跑测试');
    expect(screen.getByText(/遗忘、候选与情绪状态都需要 \/api\/v1 模式/)).toBeInTheDocument();
    expect(screen.queryByText('情绪状态（memory 属主）')).toBeNull();
  });
});
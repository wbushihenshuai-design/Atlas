import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import App from './App';
import { LegacyClient } from './api/legacy';
import { FakeLegacyTransport } from './api/mock/legacy';
import type { LegacyScenario } from './api/mock/legacy';

function renderLegacy(scenario: LegacyScenario = 'ok') {
  const transport = new FakeLegacyTransport();
  transport.scenario = scenario;
  const client = new LegacyClient(transport);
  render(<App client={client} mode="legacy" />);
  return { transport, client };
}

async function sendLegacy(text: string) {
  const user = userEvent.setup();
  await screen.findByText('legacy 会话');
  await user.type(screen.getByLabelText('给 Atlas 发送任务'), text);
  await user.click(screen.getByRole('button', { name: '发送任务' }));
  return user;
}

describe('Workbench（legacy /api/chat 兼容模式）', () => {
  it('legacy 聊天：delta 流式 → done 后以服务端历史为准；时间线标注本地投影', async () => {
    const { transport } = renderLegacy();
    await sendLegacy('你好 legacy');
    await screen.findByText('legacy 正文第一段。legacy 正文第二段。', {}, { timeout: 6000 });
    expect(screen.getByText('legacy 本地投影 · 无重放')).toBeInTheDocument();
    expect(screen.getByText(/legacy \/api\/chat 兼容模式/)).toBeInTheDocument();
    expect(screen.getByText('HTTP · legacy /api/chat')).toBeInTheDocument();
    expect(transport.chatRequests).toHaveLength(1);
  });

  it('legacy 失败：error → 结构化错误展示，done 不伪装成功', async () => {
    renderLegacy('fail');
    await sendLegacy('触发失败');
    await screen.findByText('INTERNAL：[llm] 上游不可用', {}, { timeout: 6000 });
    expect(screen.queryByText('已完成')).toBeNull();
  });

  it('legacy 面板降级：记忆文本投影、工具 name/description、IDE 不可用', async () => {
    renderLegacy();
    const user = userEvent.setup();
    await screen.findByText('legacy 会话');

    await user.click(screen.getByRole('button', { name: '记忆' }));
    await screen.findByText('legacy 记忆：发布前要跑测试', {}, { timeout: 6000 });
    expect(screen.queryByText('自动记忆候选')).toBeNull();

    await user.click(screen.getByRole('button', { name: '技能与 MCP' }));
    expect(screen.getByText('工具列表（legacy 投影）')).toBeInTheDocument();
    expect(screen.getByText('read_file')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: '模型' }));
    expect(screen.getByRole('heading', { name: 'legacy 1 个模型' })).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'IDE' }));
    expect(screen.getByText('legacy 模式不提供 WorkspaceFile API')).toBeInTheDocument();
  });
});
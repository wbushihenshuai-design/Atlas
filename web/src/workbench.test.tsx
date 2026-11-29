import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import App from './App';
import { createMockClient } from './api/mock/server';

function renderApp() {
  const { client, transport } = createMockClient(4, 10);
  render(<App client={client} mockTransport={transport} mode="mock" />);
  return { client, transport };
}

async function sendTask(text: string) {
  const { client, transport } = renderApp();
  const user = userEvent.setup();
  await screen.findByText('发布前检查与简报');
  await user.type(screen.getByLabelText('给 Atlas 发送任务'), text);
  await user.click(screen.getByRole('button', { name: '发送任务' }));
  return { user, client, transport };
}

describe('Workbench（mock 契约模式）', () => {
  it('对话 → 审批弹窗展示完整动作哈希 → 批准 → 产物预览与终态', async () => {
    const { user } = await sendTask('生成发布简报');
    const dialog = await screen.findByRole('dialog', {}, { timeout: 6000 });
    expect(within(dialog).getByText('d'.repeat(64))).toBeInTheDocument();
    expect(within(dialog).getByText(/真人单次批准/)).toBeInTheDocument();
    expect(within(dialog).getByText(/call_019b0000/)).toBeInTheDocument();
    await user.click(within(dialog).getByRole('button', { name: /批准并继续/ }));
    await screen.findByText('网页预览', {}, { timeout: 6000 });
    expect(screen.getAllByText('发布简报.md').length).toBeGreaterThan(0);
    expect(screen.getByText('预览图.png')).toBeInTheDocument();
    await screen.findByText('已完成', {}, { timeout: 6000 });
    expect(screen.getByText(/\d+ durable/)).toBeInTheDocument();
  });

  it('拒绝审批 → run 取消，不执行原调用', async () => {
    const { user } = await sendTask('生成发布简报');
    const dialog = await screen.findByRole('dialog', {}, { timeout: 6000 });
    await user.click(within(dialog).getByRole('button', { name: /拒绝/ }));
    await screen.findByText('已停止', {}, { timeout: 6000 });
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('审批可最小化；员工面板派单创建真实子 run（契约 children 路由）', async () => {
    const { user } = await sendTask('生成发布简报');
    const dialog = await screen.findByRole('dialog', {}, { timeout: 6000 });
    await user.click(within(dialog).getByRole('button', { name: '最小化，稍后审批' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getByRole('button', { name: /审批待处理/ })).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: '员工' }));
    await user.selectOptions(screen.getByLabelText('派单给'), '检索员');
    await user.type(screen.getByLabelText('子任务'), '核对发布清单');
    await user.click(screen.getByRole('button', { name: '派单' }));
    await screen.findByText(/已派单给检索员/, {}, { timeout: 6000 });
    expect(screen.getByText('1 个子 run')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: '查看父子 Run' }));
    const dock = await screen.findByText('子员工时间线');
    const section = dock.closest('section') as HTMLElement;
    await waitFor(() => expect(within(section).getByText('核对发布清单')).toBeInTheDocument(), { timeout: 6000 });
    expect(within(section).getByText(/等待审批/)).toBeInTheDocument();
  });

  it('任务看板：run 卡显示真实状态并可取消', async () => {
    const { user } = await sendTask('生成发布简报');
    const dialog = await screen.findByRole('dialog', {}, { timeout: 6000 });
    await user.click(within(dialog).getByRole('button', { name: '最小化，稍后审批' }));
    await user.click(screen.getByRole('button', { name: /任务看板/ }));
    const stop = await screen.findByRole('button', { name: '停止' }, { timeout: 6000 });
    await user.click(stop);
    await screen.findByText('已停止', {}, { timeout: 6000 });
    expect(screen.queryByRole('button', { name: /审批待处理/ })).toBeNull();
  });

  it('记忆面板：召回 → 两段确认遗忘 → 候选采纳', async () => {
    renderApp();
    const user = userEvent.setup();
    await screen.findByText('发布前检查与简报');
    await user.click(screen.getByRole('button', { name: '记忆' }));
    const hitText = '发布简报必须列出构建、测试和未验收项，不把 mock 结果称为真实验收。';
    await screen.findByText(hitText, {}, { timeout: 6000 });
    expect(screen.getByText('发布前必须先跑 vitest 与 tsc，再谈 UI 验收。')).toBeInTheDocument();

    await user.click(screen.getAllByRole('button', { name: '遗忘' })[0]);
    await user.click(screen.getByRole('button', { name: '确认遗忘' }));
    await waitFor(() => expect(screen.queryByText(hitText)).toBeNull(), { timeout: 6000 });

    await user.click(screen.getAllByRole('button', { name: '采纳' })[0]);
    await screen.findByText('已采纳', {}, { timeout: 6000 });
  });

  it('IDE：ETag 条件写冲突 → 409 对话框 → 载入最新版本（revision 前进）', async () => {
    renderApp();
    const user = userEvent.setup();
    await screen.findByText('发布前检查与简报');
    await user.click(screen.getByRole('button', { name: 'IDE' }));
    const editor = await screen.findByLabelText('编辑 README.md', {}, { timeout: 6000 });
    await user.type(editor, '\n// local edit');
    await user.click(screen.getByRole('button', { name: /模拟外部写入/ }));
    await user.click(screen.getByRole('button', { name: /保存/ }));
    const conflict = await screen.findByRole('dialog', {}, { timeout: 6000 });
    expect(within(conflict).getByText('文件已被另一会话修改')).toBeInTheDocument();
    await user.click(within(conflict).getByRole('button', { name: /载入最新版本/ }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.getByText('revision 2')).toBeInTheDocument();
  });
});
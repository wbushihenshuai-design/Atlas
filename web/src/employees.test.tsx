import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import App from './App';
import { LegacyClient } from './api/legacy';
import { FakeLegacyTransport } from './api/mock/legacy';
import { createMockClient } from './api/mock/server';
import { ApiError } from './api/transport';

function renderApp() {
  const { client, transport } = createMockClient(4, 10);
  render(<App client={client} mockTransport={transport} mode="mock" />);
  return { client, transport };
}

async function openEmployees() {
  const context = renderApp();
  const user = userEvent.setup();
  await screen.findByText('发布前检查与简报');
  await user.click(screen.getByRole('button', { name: '员工' }));
  await screen.findByText('小探');
  return { ...context, user };
}

const CARD_NOT_WIRED = new ApiError(404, {
  code: 'NOT_FOUND',
  message: 'Mock 未实现该契约路径：GET /api/v1/employees/cards',
  retryable: false,
  request_id: 'req_x',
});

describe('员工面板（mock 契约模式）', () => {
  it('列出属主员工卡片：name/role/model_ref/status 与在岗计数', async () => {
    await openEmployees();
    expect(screen.getByText('6 张 · 2 张在岗')).toBeInTheDocument();
    expect(screen.getByText('小探')).toBeInTheDocument();
    expect(screen.getByText('幽灵')).toBeInTheDocument();
    // status 词表：active=在岗 / paused=暂停 / disabled=停用；词表外的值落「未知」。
    expect(screen.getAllByText('在岗')).toHaveLength(2);
    expect(screen.getByText('暂停')).toBeInTheDocument();
    expect(screen.getByText('停用')).toBeInTheDocument();
    expect(screen.getAllByText('未知')).toHaveLength(2);
    // model_ref 是属主字段，原样渲染；四个固定员工共用同一 model_ref。
    expect(screen.getAllByText('dumate/deepseek-v4.1-flash')).toHaveLength(4);
    expect(screen.getAllByText('固定员工')).toHaveLength(4);
    expect(screen.getByText(/当前 run run_019b0000/)).toBeInTheDocument();
    // epoch 秒在边界换算成 ISO（1_784_000_000 → 2026-07-…），不是原样打印数字。
    expect(screen.getAllByText(/更新 \d{4}-\d{2}-\d{2}T\d{2}:/)).toHaveLength(4);
  });

  it('最小条目诚实回退：身份用 employee_id，其余显示「未声明」，不补默认模型', async () => {
    await openEmployees();
    // mona 只有 employee_id：name 回填为 id（h3 与 id 列都显示 mona），
    // role/model_ref/skills/更新时间全部「未声明」。
    expect(screen.getAllByText('mona')).toHaveLength(2);
    expect(screen.getAllByText('模型未声明')).toHaveLength(2);
    expect(screen.getAllByText('角色未声明')).toHaveLength(1);
    expect(screen.getAllByText(/技能未声明/)).toHaveLength(2);
    expect(screen.getAllByText(/更新时间未声明/)).toHaveLength(2);
    expect(screen.getAllByText(/kind unknown/)).toHaveLength(2);
    // 只有 reviewer 带 current_run_id，其余 5 张如实说「无进行中 run」。
    expect(screen.getAllByText(/无进行中 run/)).toHaveLength(5);
  });

  it('卡片 API 未接线：展示错误，不渲染假卡片，fixture roster 仍单独标注来源', async () => {
    const { client, user } = await openEmployees();
    vi.spyOn(client, 'listEmployeeCards').mockRejectedValue(CARD_NOT_WIRED);
    await user.click(screen.getByRole('button', { name: '刷新' }));
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('员工卡片 API 未接线：Mock 未实现该契约路径：GET /api/v1/employees/cards');
    expect(screen.queryByText('小探')).toBeNull();
    expect(screen.queryByText('6 张 · 2 张在岗')).toBeNull();
    // 本地编排 roster 是另一块，明确标注 fixture，不冒充属主卡片。
    expect(screen.getByText('本地编排 roster（fixture）')).toBeInTheDocument();
    expect(screen.getByText('主员工')).toBeInTheDocument();
    expect(screen.getByText(/gateway 当前路由清单里没有 employees 前缀/)).toBeInTheDocument();
  });

  it('读取失败后刷新成功：卡片清单恢复，错误消失', async () => {
    const { client, user } = await openEmployees();
    const original = client.listEmployeeCards.bind(client);
    const spy = vi.spyOn(client, 'listEmployeeCards');
    spy.mockRejectedValueOnce(CARD_NOT_WIRED);
    spy.mockImplementation(original);
    await user.click(screen.getByRole('button', { name: '刷新' }));
    await screen.findByRole('alert');
    await user.click(screen.getByRole('button', { name: '刷新' }));
    await screen.findByText('6 张 · 2 张在岗');
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('属主返回空 roster：空态说明，不用 fixture 填充', async () => {
    const { client, user } = await openEmployees();
    vi.spyOn(client, 'listEmployeeCards').mockResolvedValue([]);
    await user.click(screen.getByRole('button', { name: '刷新' }));
    await screen.findByText('属主返回空 roster');
    expect(screen.getByText(/不会用本地 fixture 冒充实属主员工/)).toBeInTheDocument();
    expect(screen.queryByText('小探')).toBeNull();
  });

  it('legacy 模式：没有员工卡片协议，派单也降级提示', async () => {
    render(<App client={new LegacyClient(new FakeLegacyTransport())} mode="legacy" />);
    const user = userEvent.setup();
    await screen.findByText('legacy 会话');
    await user.click(screen.getByRole('button', { name: '员工' }));
    expect(screen.getByText('legacy 模式没有员工卡片协议')).toBeInTheDocument();
    expect(screen.getByText(/legacy 模式没有子 run 协议/)).toBeInTheDocument();
    expect(screen.getByText('主员工')).toBeInTheDocument();
  });
});
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import App from './App';
import { PRINCIPAL } from './api/client';
import { LegacyClient } from './api/legacy';
import { FakeLegacyTransport } from './api/mock/legacy';
import { createMockClient } from './api/mock/server';
import { ApiError } from './api/transport';

function renderApp() {
  const { client, transport } = createMockClient(4, 10);
  render(<App client={client} mockTransport={transport} mode="mock" />);
  return { client, transport };
}

async function openSkills() {
  const { client, transport } = renderApp();
  const user = userEvent.setup();
  await screen.findByText('发布前检查与简报');
  await user.click(screen.getByRole('button', { name: '技能库' }));
  await screen.findByText('fixture.writer');
  return { user, client, transport };
}

describe('技能库面板（mock 契约模式）', () => {
  it('列出已安装技能：name/version/enabled 与启用计数', async () => {
    await openSkills();
    expect(screen.getByText('demo.plugin/reader')).toBeInTheDocument();
    expect(screen.getByText('v1.2.0')).toBeInTheDocument();
    expect(screen.getByText('3 个 · 1 个已启用')).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: '启用 fixture.writer' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: '启用 demo.plugin/reader' })).not.toBeChecked();
    expect(screen.getByText('权限 artifacts:read · 更新 2026-11-19T10:00:00Z')).toBeInTheDocument();
  });

  it('停用已启用技能：走 toggle，不弹确认，行状态与计数同步', async () => {
    const { user } = await openSkills();
    await user.click(screen.getByRole('checkbox', { name: '启用 fixture.writer' }));
    await waitFor(() => expect(screen.getByRole('checkbox', { name: '启用 fixture.writer' })).not.toBeChecked());
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.queryByText('已启用')).toBeNull();
    expect(screen.getByText('3 个 · 0 个已启用')).toBeInTheDocument();
  });

  it('首次启用：必须经 usr_ 确认对话框；svc_ approver 被拦下', async () => {
    const { user } = await openSkills();
    await user.click(screen.getByRole('checkbox', { name: '启用 demo.plugin/reader' }));
    const dialog = await screen.findByRole('dialog');
    expect(dialog).toHaveTextContent('G0#13');
    const input = screen.getByLabelText('确认人 approver');
    expect(input).toHaveValue(PRINCIPAL.principal_id);

    await user.clear(input);
    await user.type(input, 'svc_019b0000-0000-7000-8000-000000000099');
    expect(screen.getByRole('alert')).toHaveTextContent('usr_ 用户 principal');
    expect(screen.getByRole('button', { name: '确认启用' })).toBeDisabled();
    expect(screen.getByRole('checkbox', { name: '启用 demo.plugin/reader' })).not.toBeChecked();

    await user.clear(input);
    await user.type(input, PRINCIPAL.principal_id);
    await user.click(screen.getByRole('button', { name: '确认启用' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.getByRole('checkbox', { name: '启用 demo.plugin/reader' })).toBeChecked();
    expect(screen.getByText('3 个 · 2 个已启用')).toBeInTheDocument();
  });

  it('确认被拒：保留对话框与已填 approver，不伪造启用', async () => {
    const { client } = renderApp();
    const user = userEvent.setup();
    await screen.findByText('发布前检查与简报');
    vi.spyOn(client, 'confirmSkill').mockRejectedValue(new ApiError(400, {
      code: 'VALIDATION_FAILED', message: 'approver must be a usr_ user principal', retryable: false, request_id: 'req_x',
    }));
    await user.click(screen.getByRole('button', { name: '技能库' }));
    await screen.findByText('fixture.writer');
    await user.click(screen.getByRole('checkbox', { name: '启用 demo.plugin/reader' }));
    await screen.findByRole('dialog');
    await user.click(screen.getByRole('button', { name: '确认启用' }));

    await screen.findByText('approver must be a usr_ user principal');
    expect(screen.getByRole('dialog')).toBeInTheDocument();
    expect(screen.getByLabelText('确认人 approver')).toHaveValue(PRINCIPAL.principal_id);
    expect(screen.getByRole('checkbox', { name: '启用 demo.plugin/reader' })).not.toBeChecked();
    expect(screen.getByText('3 个 · 1 个已启用')).toBeInTheDocument();
  });

  it('列表读取失败：展示 contract 错误，不渲染假技能', async () => {
    const { client } = renderApp();
    const user = userEvent.setup();
    vi.spyOn(client, 'listSkills').mockRejectedValue(new ApiError(503, {
      code: 'UPSTREAM_UNAVAILABLE', message: 'skills upstream is not configured', retryable: true, request_id: 'req_x',
    }));
    await screen.findByText('发布前检查与简报');
    await user.click(screen.getByRole('button', { name: '技能库' }));
    const alert = await screen.findByRole('alert', {}, { timeout: 6000 });
    expect(alert).toHaveTextContent('skills upstream is not configured');
    expect(screen.queryByText('fixture.writer')).toBeNull();
  });

  it('legacy 模式：技能库降级提示', async () => {
    const client = new LegacyClient(new FakeLegacyTransport());
    render(<App client={client} mode="legacy" />);
    const user = userEvent.setup();
    await screen.findByText('legacy 会话');
    await user.click(screen.getByRole('button', { name: '技能库' }));
    expect(screen.getByText('legacy 模式不提供技能管理面')).toBeInTheDocument();
  });
});
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import App from './App';
import { createMockClient } from './api/mock/server';
import { LegacyClient } from './api/legacy';
import { FakeLegacyTransport } from './api/mock/legacy';
import { ApiError } from './api/transport';

function renderApp() {
  const { client, transport } = createMockClient(4, 10);
  render(<App client={client} mockTransport={transport} mode="mock" />);
  return { client, transport };
}

async function openDocuments() {
  const { client, transport } = renderApp();
  const user = userEvent.setup();
  await screen.findByText('发布前检查与简报');
  await user.click(screen.getByRole('button', { name: '文档' }));
  return { user, client, transport };
}

describe('Documents 面板（mock 契约模式）', () => {
  it('生成 DOCX：展示 path/media_type/sha256 与预览描述符', async () => {
    const { user } = await openDocuments();
    await user.clear(screen.getByLabelText('标题'));
    await user.type(screen.getByLabelText('标题'), '发布简报');
    await user.click(screen.getByRole('button', { name: '生成文档' }));
    await screen.findByText('documents/brief.docx', {}, { timeout: 6000 });
    expect(screen.getByText('application/vnd.openxmlformats-officedocument.wordprocessingml.document')).toBeInTheDocument();
    expect(screen.getByText('1'.repeat(64))).toBeInTheDocument();
    expect(screen.getByText('revision 1')).toBeInTheDocument();
    expect(screen.getByText('需要 LibreOffice 渲染')).toBeInTheDocument();
    expect(screen.getByText('signed_expiring_single_use_grant_required')).toBeInTheDocument();
  });

  it('生成 XLSX：brief 不参与，预览描述符列出 Data / Summary 工作表', async () => {
    const { user } = await openDocuments();
    await user.selectOptions(screen.getByLabelText('文档类型'), 'xlsx');
    expect(screen.getByLabelText('摘要')).toBeDisabled();
    await user.click(screen.getByRole('button', { name: '生成文档' }));
    await screen.findByText('documents/brief.xlsx', {}, { timeout: 6000 });
    expect(screen.getByText('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')).toBeInTheDocument();
    expect(screen.getByText('Data / Summary')).toBeInTheDocument();
  });

  it('自定义路径：同路径再次生成前进 revision', async () => {
    const { user } = await openDocuments();
    await user.type(screen.getByLabelText('输出路径（可选）'), 'documents/release.docx');
    await user.click(screen.getByRole('button', { name: '生成文档' }));
    await screen.findByText('documents/release.docx', {}, { timeout: 6000 });
    expect(screen.getByText('revision 1')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '生成文档' }));
    await screen.findByText('revision 2', {}, { timeout: 6000 });
  });

  it('生成失败：展示契约错误，不伪造产物', async () => {
    const { client } = renderApp();
    const user = userEvent.setup();
    await screen.findByText('发布前检查与简报');
    vi.spyOn(client, 'generateDocument').mockRejectedValue(new ApiError(400, {
      code: 'BRIEF_INVALID', message: 'Brief title and summary are required', retryable: false, request_id: 'req_x',
    }));
    await user.click(screen.getByRole('button', { name: '文档' }));
    await user.click(screen.getByRole('button', { name: '生成文档' }));
    await screen.findByRole('alert', {}, { timeout: 6000 });
    expect(screen.getByText('Brief title and summary are required')).toBeInTheDocument();
    expect(screen.queryByText('生成结果')).toBeNull();
  });

  it('legacy 模式：文档面板降级提示', async () => {
    const client = new LegacyClient(new FakeLegacyTransport());
    render(<App client={client} mode="legacy" />);
    const user = userEvent.setup();
    await screen.findByText('legacy 会话');
    await user.click(screen.getByRole('button', { name: '文档' }));
    expect(screen.getByText('legacy 模式不提供文档生成 API')).toBeInTheDocument();
  });
});

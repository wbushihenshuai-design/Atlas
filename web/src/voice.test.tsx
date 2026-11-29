import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import App from './App';
import { LegacyClient } from './api/legacy';
import { FakeLegacyTransport } from './api/mock/legacy';
import { createMockClient } from './api/mock/server';
import { ApiError } from './api/transport';
import { voiceLicenses, voiceManifestModels } from './api/mock/fixtures';
import type { VoiceModels, VoiceStatus } from './api/types';

function renderApp() {
  const { client, transport } = createMockClient(4, 10);
  render(<App client={client} mockTransport={transport} mode="mock" />);
  return { client, transport };
}

async function openVoice() {
  const { client, transport } = renderApp();
  const user = userEvent.setup();
  await screen.findByText('发布前检查与简报');
  await user.click(screen.getByRole('button', { name: '语音' }));
  await screen.findByText('kokoro');
  return { user, client, transport };
}

/** 面板 spy 用的归一化形状（client 方法的返回类型）。 */
function voiceStatusFixture(overrides: Partial<VoiceStatus> = {}): VoiceStatus {
  return {
    service: 'voice', version: '1.0.0', schema_version: 1, time: '2026-11-21T10:00:00.000Z',
    state: 'idle', enabled: true, available: true, reason: null,
    stages: { wake: false, asr: true, tts: true, voiceprint: true },
    manifest: { count: voiceManifestModels.length, models: voiceManifestModels, rights_clean: true },
    microphone: {
      state: 'unknown', placeholder: true, open: false, muted: null,
      source: 'client-device', note: 'microphone state is owned by the client device; this face never opens audio',
    },
    audio: { real_audio: false, inference: false, mode: 'foundation' },
    ...overrides,
  };
}

function voiceModelsFixture(overrides: Partial<VoiceModels> = {}): VoiceModels {
  return {
    service: 'voice', version: '1.0.0', schema_version: 1, time: '2026-11-21T10:00:00.000Z',
    count: voiceManifestModels.length, rights_clean: true, licenses: voiceLicenses, models: voiceManifestModels,
    ...overrides,
  };
}

describe('Voice 面板（mock 契约模式）', () => {
  it('默认 bundle：状态/开关/阶段在位、license 与可商用徽章、设备侧麦克风占位、无真音频提示', async () => {
    await openVoice();

    // pipeline 状态与 enabled/available
    expect(screen.getByText('待机')).toBeInTheDocument();
    expect(screen.getByText('idle')).toBeInTheDocument();
    expect(screen.getByText('enabled 开启')).toBeInTheDocument();
    expect(screen.getByText('available 可用')).toBeInTheDocument();
    expect(screen.queryByRole('status')).toBeNull();

    // 阶段在位：asr/tts/voiceprint 在位，wake 未接线
    expect(screen.getByText('3 / 4 个阶段在位')).toBeInTheDocument();
    expect(screen.getByText('asr · 语音识别')).toBeInTheDocument();
    expect(screen.getByText('tts · 语音合成')).toBeInTheDocument();
    expect(screen.getByText('voiceprint · 声纹校验')).toBeInTheDocument();
    expect(screen.getByText('wake · 唤醒词')).toBeInTheDocument();
    expect(screen.getAllByText('在位')).toHaveLength(3);
    expect(screen.getAllByText('未接线')).toHaveLength(1);

    // 模型清单：license + commercial_ok 徽章 + rights_clean 汇总
    expect(screen.getByText('parakeet-tdt-0.6b-v2')).toBeInTheDocument();
    expect(screen.getByText('silero-vad')).toBeInTheDocument();
    expect(screen.getByText('3d-speaker-campp')).toBeInTheDocument();
    expect(screen.getAllByText('license Apache-2.0')).toHaveLength(2);
    expect(screen.getByText('license CC-BY-4.0')).toBeInTheDocument();
    expect(screen.getByText('license MIT')).toBeInTheDocument();
    expect(screen.getAllByText(/commercial_ok true · 可商用/)).toHaveLength(4);
    expect(screen.queryByText(/commercial_ok false/)).toBeNull();
    expect(screen.getByText(/4 个 · rights_clean 是/)).toBeInTheDocument();

    // 溯源只给公开 URL（宿主路径被属主 redact）
    expect(screen.getByRole('link', { name: 'https://huggingface.co/hexgrad/Kokoro-82M' })).toHaveAttribute(
      'href', 'https://huggingface.co/hexgrad/Kokoro-82M',
    );
    expect(screen.getAllByText(/未钉 hash（本阶段不下载模型）/)).toHaveLength(4);

    // 麦克风：设备侧占位，未开音频
    expect(screen.getByText('设备侧占位，未开音频')).toBeInTheDocument();
    expect(screen.getByText(/state unknown · open 否 · muted 未知/)).toBeInTheDocument();
    expect(screen.getByText(/source client-device/)).toBeInTheDocument();

    // foundation mode 提示
    expect(screen.getByText('foundation mode / 无真音频')).toBeInTheDocument();
    expect(screen.getByText(/real_audio=false · inference=false · mode=foundation/)).toBeInTheDocument();
  });

  it('BYO 非商用条目：commercial_ok=false 显示不可商用，rights_clean 明确为否', async () => {
    const { client } = renderApp();
    const user = userEvent.setup();
    const byo = {
      id: 'byo-voice', kind: 'tts', license: 'CC-BY-NC-SA-4.0', commercial_ok: false,
      sha256: 'ab'.repeat(32), source: null,
    };
    vi.spyOn(client, 'voiceStatus').mockResolvedValue(voiceStatusFixture({
      reason: 'manifest contains a non-commercial entry',
      manifest: { count: 1, models: [byo], rights_clean: false },
    }));
    vi.spyOn(client, 'voiceModels').mockResolvedValue(voiceModelsFixture({
      count: 1, rights_clean: false, licenses: ['CC-BY-NC-SA-4.0'], models: [byo],
    }));
    await screen.findByText('发布前检查与简报');
    await user.click(screen.getByRole('button', { name: '语音' }));
    await screen.findByText('byo-voice');

    expect(screen.getByText(/commercial_ok false · 不可商用/)).toBeInTheDocument();
    expect(screen.queryByText(/commercial_ok true/)).toBeNull();
    expect(screen.getByText('license CC-BY-NC-SA-4.0')).toBeInTheDocument();
    expect(screen.getByText(/1 个 · rights_clean 否/)).toBeInTheDocument();
    expect(screen.getByText(/属主说明：manifest contains a non-commercial entry/)).toBeInTheDocument();
    expect(screen.getByText(/sha256 ababab/)).toBeInTheDocument();
  });

  it('voice 被关闭：enabled 关闭 / available 不可用 + 属主原因，阶段与清单仍可读', async () => {
    const { client } = renderApp();
    const user = userEvent.setup();
    vi.spyOn(client, 'voiceStatus').mockResolvedValue(voiceStatusFixture({
      enabled: false, available: false, reason: 'voice is disabled by configuration',
    }));
    await screen.findByText('发布前检查与简报');
    await user.click(screen.getByRole('button', { name: '语音' }));
    await screen.findByText('kokoro');

    expect(screen.getByText('enabled 关闭')).toBeInTheDocument();
    expect(screen.getByText('available 不可用')).toBeInTheDocument();
    expect(screen.getByText('不可用原因：voice is disabled by configuration')).toBeInTheDocument();
    // 状态不可用也不隐藏清单与阶段证据
    expect(screen.getByText('3 / 4 个阶段在位')).toBeInTheDocument();
    expect(screen.getByText('silero-vad')).toBeInTheDocument();
    expect(screen.getByText('foundation mode / 无真音频')).toBeInTheDocument();
  });

  it('读取失败：展示契约错误，不保留上一次状态/清单（不伪造）', async () => {
    const { client } = renderApp();
    const user = userEvent.setup();
    vi.spyOn(client, 'voiceStatus').mockRejectedValue(new ApiError(503, {
      code: 'UPSTREAM_UNAVAILABLE', message: 'voice upstream is not configured', retryable: true, request_id: 'req_x',
    }));
    await screen.findByText('发布前检查与简报');
    await user.click(screen.getByRole('button', { name: '语音' }));
    const alert = await screen.findByRole('alert', {}, { timeout: 6000 });

    expect(alert).toHaveTextContent('voice upstream is not configured');
    expect(screen.queryByText('kokoro')).toBeNull();
    expect(screen.queryByText('foundation mode / 无真音频')).toBeNull();
    expect(screen.queryByText('设备侧占位，未开音频')).toBeNull();
  });

  it('models 路由缺失但 status 可用：清单仍按状态投影渲染，licenses 回落到条目', async () => {
    const { client } = renderApp();
    const user = userEvent.setup();
    vi.spyOn(client, 'voiceModels').mockRejectedValue(new ApiError(404, {
      code: 'NOT_FOUND', message: 'voice manifest route is not mounted', retryable: false, request_id: 'req_x',
    }));
    await screen.findByText('发布前检查与简报');
    await user.click(screen.getByRole('button', { name: '语音' }));
    await screen.findByText('kokoro');

    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByText(/4 个 · rights_clean 是 · Apache-2.0 \/ CC-BY-4.0 \/ MIT/)).toBeInTheDocument();
    expect(screen.getAllByText(/commercial_ok true · 可商用/)).toHaveLength(4);
  });

  it('刷新重新读投影：状态更新为播报中', async () => {
    const { user, client } = await openVoice();
    const spy = vi.spyOn(client, 'voiceStatus').mockResolvedValue(voiceStatusFixture({ state: 'speaking' }));
    await user.click(screen.getByRole('button', { name: '刷新' }));
    await waitFor(() => expect(spy).toHaveBeenCalledTimes(1));
    await screen.findByText('播报中');
    expect(screen.getByText('speaking')).toBeInTheDocument();
  });

  it('legacy 模式：语音面板降级提示', async () => {
    const client = new LegacyClient(new FakeLegacyTransport());
    render(<App client={client} mode="legacy" />);
    const user = userEvent.setup();
    await screen.findByText('legacy 会话');
    await user.click(screen.getByRole('button', { name: '语音' }));
    expect(screen.getByText('legacy 模式不提供语音状态面')).toBeInTheDocument();
  });
});
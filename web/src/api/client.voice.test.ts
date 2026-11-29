import { describe, expect, it } from 'vitest';
import { WorkbenchClient } from './client';
import { createMockClient } from './mock/server';
import type { ApiTransport } from './transport';

const STATUS_PATH = '/internal/v1/voice/status';
const MODELS_PATH = '/internal/v1/voice/models';

/** 属主 router.py 的完整投影形状（含 UI 不展示的字段，验证不因多余字段炸掉）。 */
function statusPayload() {
  return {
    service: 'voice', version: '1.0.0', schema_version: 1, time: '2026-11-21T10:00:00.000Z',
    state: 'thinking',
    states: ['idle', 'listening', 'thinking', 'speaking'],
    enabled: true,
    available: false,
    reason: 'voice needs tts before a turn can run',
    stages: { wake: false, asr: true, tts: false, voiceprint: true },
    manifest: {
      count: 2,
      models: [
        { id: 'parakeet-tdt-0.6b-v2', kind: 'asr', license: 'CC-BY-4.0', commercial_ok: true, sha256: null, source: 'https://huggingface.co/nvidia/parakeet-tdt-0.6b-v2' },
        { id: 'byo-voice', kind: 'tts', license: 'CC-BY-NC-SA-4.0', commercial_ok: false, sha256: 'ab'.repeat(32), source: null },
      ],
      kinds: ['asr', 'tts'],
      licenses: ['CC-BY-4.0', 'CC-BY-NC-SA-4.0'],
      rights_clean: false,
    },
    microphone: {
      state: 'unknown', placeholder: true, open: false, muted: null,
      source: 'client-device', note: 'microphone state is owned by the client device',
    },
    audio: { real_audio: false, inference: false, mode: 'foundation' },
  };
}

function modelsPayload() {
  return {
    service: 'voice', version: '1.0.0', schema_version: 1, time: '2026-11-21T10:00:00.000Z',
    count: 1, rights_clean: true, licenses: ['MIT'],
    models: [{ id: 'silero-vad', kind: 'vad', license: 'MIT', commercial_ok: true, sha256: null, source: 'https://github.com/snakers4/silero-vad' }],
  };
}

function capturingTransport(payload: unknown = {}) {
  const calls: { path: string; init?: RequestInit }[] = [];
  const transport: ApiTransport = {
    async request<T>(path: string, init?: RequestInit): Promise<T> {
      calls.push({ path, init });
      return payload as T;
    },
    async requestText(): Promise<string> {
      return '';
    },
    async stream(): Promise<Response> {
      return new Response('');
    },
  };
  return { transport, calls };
}

describe('voice 只读投影 client 方法（P08/P09）', () => {
  it('voiceStatus GET /internal/v1/voice/status，归一化状态/阶段/清单/音频快照', async () => {
    const { transport, calls } = capturingTransport(statusPayload());
    const client = new WorkbenchClient(transport);
    const status = await client.voiceStatus();
    expect(calls[0].path).toBe(STATUS_PATH);
    expect(calls[0].init).toBeUndefined();
    expect(status.state).toBe('thinking');
    expect(status.enabled).toBe(true);
    expect(status.available).toBe(false);
    expect(status.reason).toBe('voice needs tts before a turn can run');
    expect(status.stages).toEqual({ wake: false, asr: true, tts: false, voiceprint: true });
    expect(status.manifest.count).toBe(2);
    expect(status.manifest.rights_clean).toBe(false);
    expect(status.manifest.models.map((model) => [model.id, model.kind, model.license, model.commercial_ok])).toEqual([
      ['parakeet-tdt-0.6b-v2', 'asr', 'CC-BY-4.0', true],
      ['byo-voice', 'tts', 'CC-BY-NC-SA-4.0', false],
    ]);
    expect(status.manifest.models[1].sha256).toBe('ab'.repeat(32));
    expect(status.manifest.models[1].source).toBeNull();
    expect(status.microphone.placeholder).toBe(true);
    expect(status.microphone.state).toBe('unknown');
    expect(status.microphone.muted).toBeNull();
    expect(status.audio).toEqual({ real_audio: false, inference: false, mode: 'foundation' });
  });

  it('voiceModels GET /internal/v1/voice/models，保留 rights_clean 与 licenses', async () => {
    const { transport, calls } = capturingTransport(modelsPayload());
    const client = new WorkbenchClient(transport);
    const models = await client.voiceModels();
    expect(calls[0].path).toBe(MODELS_PATH);
    expect(calls[0].init).toBeUndefined();
    expect(models.count).toBe(1);
    expect(models.rights_clean).toBe(true);
    expect(models.licenses).toEqual(['MIT']);
    expect(models.models[0]).toMatchObject({ id: 'silero-vad', kind: 'vad', license: 'MIT', commercial_ok: true, sha256: null });
  });

  it('异形 payload：未知 state→null、缺少开关→null、未声明 commercial_ok→false（fail-closed）', async () => {
    const { transport } = capturingTransport({
      state: 'telepathy',
      stages: { asr: true },
      manifest: { models: [{ id: 'byo', kind: 'tts', license: 'CC-BY-NC-SA-4.0' }] },
    });
    const client = new WorkbenchClient(transport);
    const status = await client.voiceStatus();
    expect(status.state).toBeNull();
    expect(status.enabled).toBeNull();
    expect(status.available).toBeNull();
    expect(status.reason).toBeNull();
    expect(status.stages).toEqual({ wake: false, asr: true, tts: false, voiceprint: false });
    // 属主未声明 count：回落到实际投影条数，不凭空补数。
    expect(status.manifest.count).toBe(1);
    expect(status.manifest.rights_clean).toBeNull();
    expect(status.manifest.models[0]).toMatchObject({ id: 'byo', commercial_ok: false, sha256: null, source: null });
    expect(status.microphone).toEqual({ state: null, placeholder: null, open: null, muted: null, source: null, note: null });
    expect(status.audio).toEqual({ real_audio: null, inference: null, mode: null });
  });

  it('空 payload：不伪造服务名/状态/条目', async () => {
    const { transport } = capturingTransport({});
    const client = new WorkbenchClient(transport);
    const status = await client.voiceStatus();
    expect(status.service).toBe('voice');
    expect(status.state).toBeNull();
    expect(status.enabled).toBeNull();
    expect(status.available).toBeNull();
    expect(status.manifest).toEqual({ count: 0, models: [], rights_clean: null });
    expect(await client.voiceModels()).toMatchObject({ count: 0, rights_clean: null, licenses: [], models: [] });
  });

  it('清单条目缺 id 时丢弃，不渲染无名模型', async () => {
    const { transport } = capturingTransport({
      manifest: { count: 2, rights_clean: true, models: [{ kind: 'asr', license: 'MIT' }, { id: 'kept', kind: 'tts', license: 'Apache-2.0', commercial_ok: true }] },
    });
    const client = new WorkbenchClient(transport);
    const status = await client.voiceStatus();
    expect(status.manifest.models.map((model) => model.id)).toEqual(['kept']);
    // count 是属主声明值，不因投影过滤而改写。
    expect(status.manifest.count).toBe(2);
  });
});

describe('voice mock 传输路由', () => {
  it('status/models 与属主默认 rights-clean bundle 一致', async () => {
    const { client } = createMockClient(4, 10);
    const status = await client.voiceStatus();
    expect(status.enabled).toBe(true);
    expect(status.available).toBe(true);
    expect(status.reason).toBeNull();
    expect(status.state).toBe('idle');
    expect(status.stages).toEqual({ wake: false, asr: true, tts: true, voiceprint: true });
    expect(status.manifest.count).toBe(4);
    expect(status.manifest.rights_clean).toBe(true);
    expect(status.manifest.models.map((model) => model.id)).toEqual([
      'kokoro', 'parakeet-tdt-0.6b-v2', 'silero-vad', '3d-speaker-campp',
    ]);
    expect(status.manifest.models.every((model) => model.commercial_ok)).toBe(true);
    expect(status.microphone.placeholder).toBe(true);
    expect(status.microphone.open).toBe(false);
    expect(status.audio).toEqual({ real_audio: false, inference: false, mode: 'foundation' });

    const models = await client.voiceModels();
    expect(models.count).toBe(4);
    expect(models.rights_clean).toBe(true);
    expect(models.licenses).toEqual(['Apache-2.0', 'CC-BY-4.0', 'MIT']);
    expect(models.models.find((model) => model.id === 'kokoro')).toMatchObject({ kind: 'tts', license: 'Apache-2.0', commercial_ok: true });
  });
});
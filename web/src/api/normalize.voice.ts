import type {
  VoiceManifest,
  VoiceModelEntry,
  VoiceModels,
  VoiceStage,
  VoiceState,
  VoiceStatus,
} from './types';

/**
 * services/voice（P08/P09）只读投影的边界归一化。
 *
 * 契约目标形状是属主的完整 payload；gateway/父部署可能只投影子集，或返回
 * legacy 形状。三条规则：
 * 1) 状态：词表外的 state → null（面板显示「未知」，不猜 idle）；
 * 2) 开关：缺失的 enabled/available/rights_clean → null（不代替属主断言）；
 * 3) 商用：缺失的 commercial_ok → false（fail-closed，与属主的 license 门禁同向）。
 * 阶段槽位缺失按 false（属主 _stage_flags 的 duck-typed 语义也是缺槽=False）。
 */

const VOICE_STATES: VoiceState[] = ['idle', 'listening', 'thinking', 'speaking'];
const VOICE_STAGES: VoiceStage[] = ['wake', 'asr', 'tts', 'voiceprint'];

const asRecord = (value: unknown): Record<string, unknown> =>
  value && typeof value === 'object' ? (value as Record<string, unknown>) : {};

const asText = (value: unknown): string | null =>
  typeof value === 'string' && value.trim() ? value : null;

const asBool = (value: unknown): boolean | null => (typeof value === 'boolean' ? value : null);

function normalizeVoiceModel(value: unknown): VoiceModelEntry | null {
  const entry = asRecord(value);
  const id = asText(entry.id);
  if (!id) return null;
  return {
    id,
    // 契约 kind 词表外的值原样保留：属主可新增阶段，UI 不臆造归类。
    kind: asText(entry.kind) ?? 'unknown',
    license: asText(entry.license) ?? '',
    // 缺失 → false：未声明的商用授权不能当已清。
    commercial_ok: entry.commercial_ok === true,
    sha256: asText(entry.sha256),
    source: asText(entry.source),
  };
}

export function normalizeVoiceManifest(payload: unknown): VoiceManifest {
  const body = asRecord(payload);
  const models = Array.isArray(body.models)
    ? body.models.map(normalizeVoiceModel).filter((entry): entry is VoiceModelEntry => entry !== null)
    : [];
  const declaredCount = body.count;
  return {
    // 计数优先用属主声明值；缺失或与投影条数不符时回落到实际投影条数。
    count: typeof declaredCount === 'number' && declaredCount >= 0 ? declaredCount : models.length,
    models,
    rights_clean: asBool(body.rights_clean),
  };
}

function normalizeVoiceStages(payload: unknown): Record<VoiceStage, boolean> {
  const body = asRecord(payload);
  return VOICE_STAGES.reduce((stages, stage) => {
    stages[stage] = body[stage] === true;
    return stages;
  }, {} as Record<VoiceStage, boolean>);
}

export function normalizeVoiceStatus(payload: unknown): VoiceStatus {
  const body = asRecord(payload);
  const audio = asRecord(body.audio);
  const microphone = asRecord(body.microphone);
  const state = VOICE_STATES.find((candidate) => candidate === body.state) ?? null;
  return {
    service: asText(body.service) ?? 'voice',
    version: asText(body.version) ?? '',
    schema_version: typeof body.schema_version === 'number' ? body.schema_version : 0,
    time: asText(body.time) ?? '',
    state,
    enabled: asBool(body.enabled),
    available: asBool(body.available),
    reason: asText(body.reason),
    stages: normalizeVoiceStages(body.stages),
    manifest: normalizeVoiceManifest(body.manifest),
    microphone: {
      state: asText(microphone.state),
      placeholder: asBool(microphone.placeholder),
      open: asBool(microphone.open),
      muted: asBool(microphone.muted),
      source: asText(microphone.source),
      note: asText(microphone.note),
    },
    audio: {
      real_audio: asBool(audio.real_audio),
      inference: asBool(audio.inference),
      mode: asText(audio.mode),
    },
  };
}

export function normalizeVoiceModels(payload: unknown): VoiceModels {
  const body = asRecord(payload);
  const manifest = normalizeVoiceManifest(body);
  const declaredLicenses = Array.isArray(body.licenses)
    ? body.licenses.filter((license): license is string => typeof license === 'string' && !!license.trim())
    : [];
  return {
    service: asText(body.service) ?? 'voice',
    version: asText(body.version) ?? '',
    schema_version: typeof body.schema_version === 'number' ? body.schema_version : 0,
    time: asText(body.time) ?? '',
    count: manifest.count,
    rights_clean: manifest.rights_clean,
    // 属主没给 licenses 时回落到投影条目实际出现的 license（纯粹的去重事实）。
    licenses: declaredLicenses.length
      ? declaredLicenses
      : [...new Set(manifest.models.map((model) => model.license).filter(Boolean))],
    models: manifest.models,
  };
}
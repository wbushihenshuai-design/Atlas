import type { ArtifactRef, ReasoningEffort, RunEvent, RunResult, RunState } from './api/types';

export type ViewId = 'chat' | 'tasks' | 'memory' | 'employees' | 'extensions' | 'tools' | 'skills' | 'models' | 'ide' | 'documents' | 'voice' | 'undo' | 'settings';
export type PreviewKind = 'document' | 'web' | 'image';

export interface PreviewTab {
  id: string;
  title: string;
  kind: PreviewKind;
  artifact: ArtifactRef;
  url?: string;
  expiresAt?: string;
  loading: boolean;
  error?: string;
}

export interface FileBuffer {
  path: string;
  content: string;
  savedContent: string;
  etag: string;
  revision: number;
  dirty: boolean;
  saving: boolean;
  error?: string;
  conflict?: { latestContent: string; latestEtag: string; latestRevision: number };
}

export interface TaskItem {
  id: string;
  title: string;
  owner: string;
  lane: 'queued' | 'running' | 'done';
  priority: '普通' | '优先';
  detail: string;
}

export interface Employee {
  id: string;
  name: string;
  role: string;
  state: '空闲' | '执行中' | '等待审批';
  skills: string[];
  color: string;
  description: string;
}

/** 真实派单的子 run（POST /api/v1/runs/{parent}/children），状态来自 RunResult 快照。 */
export interface ChildRunItem {
  run_id: string;
  parent_run_id: string;
  employee: string;
  title: string;
  state: RunState;
  result: RunResult | null;
}

export interface SkillItem {
  id: string;
  name: string;
  kind: 'skill' | 'mcp';
  description: string;
  enabled: boolean;
  source: string;
  permissions: string[];
}

export interface WorkbenchSettings {
  model: string;
  reasoning: ReasoningEffort;
  theme: 'light' | 'dark';
  reduceMotion: boolean;
  autoOpenPreview: boolean;
  voiceEnabled: false;
  desktopEnabled: false;
}

export interface ToastMessage {
  id: number;
  tone: 'info' | 'success' | 'danger';
  text: string;
}

export interface TimelineEntry {
  event: RunEvent;
  relativeTime: string;
}

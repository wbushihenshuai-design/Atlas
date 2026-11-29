import { createContext, useContext, useEffect, useRef, useState } from 'react';
import type { PropsWithChildren } from 'react';
import { WorkbenchClient, WORKSPACE_ID } from '../api/client';
import type { ApiMode } from '../api';
import type { LegacyClient, LegacyTool } from '../api/legacy';
import type { MockTransport } from '../api/mock/server';
import { employees, filePaths, sessions as sessionFixtures, skills as skillFixtures, taskFixtures } from '../api/mock/fixtures';
import { ApiError } from '../api/transport';
import type {
  ArtifactRef,
  ApprovalRequiredPayload,
  DocumentBrief,
  DocumentData,
  DocumentKind,
  EmbeddingProfile,
  EmotionState,
  EmployeeCard,
  GenerateDocumentResponse,
  LegacyMessage,
  LegacySession,
  MemoryCandidate,
  MemorySearchRequest,
  MemorySearchResponse,
  ModelCatalogEntry,
  ModelConnectionRequest,
  ModelConnectionResult,
  OutputDeltaPayload,
  RunEvent,
  RunResult,
  RunState,
  ServiceStatus,
  SkillSummary,
  StreamConnection,
  TerminalPayload,
  TerminalSession,
  ToolResultPayload,
  ToolSpec,
  UndoEntry,
  VoiceModels,
  VoiceStatus,
} from '../api/types';
import type {
  ChildRunItem,
  Employee,
  FileBuffer,
  PreviewTab,
  SkillItem,
  TaskItem,
  ToastMessage,
  ViewId,
  WorkbenchSettings,
} from '../types';

const ACTIVE_STATES: RunState[] = ['queued', 'running', 'waiting_approval', 'cancelling', 'recovering'];
const defaultSettings: WorkbenchSettings = {
  model: 'fake-chat', reasoning: 'medium', theme: 'light', reduceMotion: false,
  autoOpenPreview: true, voiceEnabled: false, desktopEnabled: false,
};

/**
 * 终端面错误分类：属主路由不存在（404/405/501）= 「API 未接线」，面板显示
 * 「终端 API 未接线：…」；其余契约错误按原文透出。两条分支都不补任何输出行。
 */
function terminalFailure(error: unknown, fallback: string): { detail: string; unwired: boolean } {
  if (error instanceof ApiError) {
    return {
      detail: `HTTP ${error.status} ${error.contract.code}：${error.contract.message}`,
      unwired: [404, 405, 501].includes(error.status),
    };
  }
  return { detail: error instanceof Error ? error.message : fallback, unwired: false };
}

interface WorkbenchContextValue {
  client: WorkbenchClient | LegacyClient;
  mode: ApiMode;
  view: ViewId;
  setView: (view: ViewId) => void;
  sidebarOpen: boolean;
  setSidebarOpen: (open: boolean) => void;
  rightOpen: boolean;
  setRightOpen: (open: boolean) => void;
  rightTab: 'preview' | 'run';
  setRightTab: (tab: 'preview' | 'run') => void;
  settingsOpen: boolean;
  setSettingsOpen: (open: boolean) => void;
  settings: WorkbenchSettings;
  updateSettings: (patch: Partial<WorkbenchSettings>) => void;
  sessions: LegacySession[];
  activeSessionId: string;
  selectSession: (id: string) => void;
  newSession: () => void;
  messages: LegacyMessage[];
  activeUserMessage: LegacyMessage | null;
  runOutput: string;
  events: RunEvent[];
  currentRunId: string | null;
  runState: RunState | 'idle';
  runResult: RunResult | null;
  /**
   * run 级错误（`` = 当前没有）：createRun 失败 / 事件流失败 / 终态信封里的 error。
   * 与 globalError 分开是因为它是「这次交换失败在哪一步」的证据，会话面板要在
   * 回复气泡旁边原地展示，而不是只留一条可被关掉的顶栏提示。
   */
  runError: string;
  connection: StreamConnection;
  compactSummary: string;
  sendMessage: (message: string) => Promise<void>;
  cancelRun: () => Promise<void>;
  approval: ApprovalRequiredPayload | null;
  approvalBusy: boolean;
  approvalMinimized: boolean;
  setApprovalMinimized: (minimized: boolean) => void;
  resolveApproval: (decision: 'approve' | 'deny') => Promise<void>;
  previewTabs: PreviewTab[];
  activePreviewId: string | null;
  setActivePreviewId: (id: string) => void;
  openArtifact: (artifact: ArtifactRef, activate?: boolean) => Promise<void>;
  closePreview: (id: string) => void;
  models: ModelCatalogEntry[];
  /**
   * 开源单机 onboarding：`POST /internal/v1/model/test-connection` 的真实结果。
   * 只有属主响应能写进 modelConnection；request 进行中/失败时清空上一次结果，
   * 面板不会把旧的成功结果留在屏幕上冒充这次测试。
   */
  modelConnection: ModelConnectionResult | null;
  modelConnectionLoading: boolean;
  modelConnectionError: string;
  testModelConnection: (input: ModelConnectionRequest) => Promise<void>;
  tools: ToolSpec[];
  legacyTools: LegacyTool[] | null;
  /** tools 属主清单的读取态：面板据此区分 loading / error / empty，不把失败渲染成空表。 */
  toolsLoading: boolean;
  toolsError: string;
  refreshTools: () => Promise<void>;
  status: ServiceStatus | null;
  globalError: string;
  setGlobalError: (message: string) => void;
  loading: boolean;
  toasts: ToastMessage[];
  notify: (text: string, tone?: ToastMessage['tone']) => void;
  tasks: TaskItem[];
  moveTask: (id: string) => void;
  skills: SkillItem[];
  toggleSkill: (id: string) => void;
  filePaths: string[];
  file: FileBuffer | null;
  fileLoading: boolean;
  openFile: (path: string) => Promise<void>;
  updateFileContent: (content: string) => void;
  saveFile: () => Promise<void>;
  resolveFileConflict: (choice: 'latest' | 'mine') => void;
  simulateFileConflict: () => void;
  terminalLines: string[];
  executeTerminal: (command: string) => void;
  /**
   * IDE 终端**会话**面（契约假设，backend 尚未接线）：新建/选择/写入/读取/关闭。
   * terminalUnwired=true 表示属主路由 404/405 → 面板显示「终端 API 未接线」，
   * 不渲染任何假输出；mock 模式走进程内契约 fake（输出带 [mock] 前缀）。
   */
  terminalSessions: TerminalSession[];
  activeTerminalId: string | null;
  terminalOutput: string;
  terminalState: string;
  terminalExitCode: number | null;
  terminalError: string;
  terminalUnwired: boolean;
  terminalBusy: boolean;
  createTerminalSession: () => Promise<void>;
  selectTerminalSession: (id: string) => void;
  writeTerminal: (data: string) => Promise<void>;
  readTerminal: () => Promise<void>;
  closeTerminalSession: () => Promise<void>;
  generateDocument: (input: { kind: DocumentKind; brief: DocumentBrief; data: DocumentData; path?: string }) => Promise<void>;
  documentResult: GenerateDocumentResponse | null;
  documentLoading: boolean;
  documentError: string;
  installedSkills: SkillSummary[];
  skillsLoading: boolean;
  skillsError: string;
  refreshSkills: () => Promise<void>;
  setSkillEnabled: (name: string, enabled: boolean) => Promise<void>;
  confirmSkill: (name: string, approver: string) => Promise<boolean>;
  voiceStatus: VoiceStatus | null;
  voiceModels: VoiceModels | null;
  voiceLoading: boolean;
  voiceError: string;
  refreshVoice: () => Promise<void>;
  undoEntries: UndoEntry[];
  undoLoading: boolean;
  undoError: string;
  /** 正在 undo/redo 的 action_id；按行 busy，不阻塞其他行。 */
  undoBusy: string | null;
  refreshUndo: () => Promise<void>;
  applyUndo: (actionId: string) => Promise<void>;
  applyRedo: (actionId: string) => Promise<void>;
  searchMemory: (query: string, mode: MemorySearchRequest['mode']) => Promise<void>;
  memoryResult: MemorySearchResponse | null;
  legacyMemoryHits: string[] | null;
  memoryLoading: boolean;
  memoryError: string;
  forgetMemoryHit: (memoryId: string, revision: number) => Promise<void>;
  embeddingProfiles: EmbeddingProfile[];
  candidates: MemoryCandidate[];
  candidatesError: string;
  refreshCandidates: () => Promise<void>;
  correctCandidate: (candidateId: string, text: string, revision: number) => Promise<void>;
  adoptCandidate: (candidateId: string, revision: number) => Promise<void>;
  rejectCandidate: (candidateId: string, revision: number) => Promise<void>;
  forgetCandidate: (candidateId: string) => Promise<void>;
  childRunItems: ChildRunItem[];
  employeeItems: Employee[];
  /** services/employees 卡片面（GET /api/v1/employees/cards）：真实 roster；gateway 未接线时为空 + error。 */
  employeeCards: EmployeeCard[];
  employeeCardsLoading: boolean;
  employeeCardsError: string;
  refreshEmployeeCards: () => Promise<void>;
  /** memory 属主 emotion-state 只读投影；null = 从未成功读取（面板区分 loading/error/未接线）。 */
  emotion: EmotionState | null;
  emotionLoading: boolean;
  emotionError: string;
  refreshEmotion: () => Promise<void>;
  dispatchChild: (employee: string, message: string) => Promise<void>;
  refreshChildRuns: () => Promise<void>;
  cancelChildRun: (runId: string) => Promise<void>;
}

const WorkbenchContext = createContext<WorkbenchContextValue | null>(null);

interface ProviderProps extends PropsWithChildren {
  client: WorkbenchClient | LegacyClient;
  mockTransport?: MockTransport;
  mode: ApiMode;
}

export function WorkbenchProvider({ client, mockTransport, mode, children }: ProviderProps) {
  const [view, setView] = useState<ViewId>('chat');
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [rightOpen, setRightOpen] = useState(true);
  const [rightTab, setRightTab] = useState<'preview' | 'run'>('preview');
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settings, setSettings] = useState(defaultSettings);
  const [sessions, setSessions] = useState<LegacySession[]>([]);
  const [activeSessionId, setActiveSessionId] = useState(sessionFixtures[0].id);
  const [messages, setMessages] = useState<LegacyMessage[]>([]);
  const [activeUserMessage, setActiveUserMessage] = useState<LegacyMessage | null>(null);
  const [runOutput, setRunOutput] = useState('');
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [currentRunId, setCurrentRunId] = useState<string | null>(null);
  const [runState, setRunState] = useState<RunState | 'idle'>('idle');
  const [runResult, setRunResult] = useState<RunResult | null>(null);
  const [runError, setRunError] = useState('');
  const [connection, setConnection] = useState<StreamConnection>({ state: 'closed', attempt: 0, last_seq: 0 });
  const [compactSummary, setCompactSummary] = useState('');
  const [approval, setApproval] = useState<ApprovalRequiredPayload | null>(null);
  const [approvalBusy, setApprovalBusy] = useState(false);
  const [approvalMinimized, setApprovalMinimized] = useState(false);
  const [previewTabs, setPreviewTabs] = useState<PreviewTab[]>([]);
  const [activePreviewId, setActivePreviewId] = useState<string | null>(null);
  const [models, setModels] = useState<ModelCatalogEntry[]>([]);
  const [modelConnection, setModelConnection] = useState<ModelConnectionResult | null>(null);
  const [modelConnectionLoading, setModelConnectionLoading] = useState(false);
  const [modelConnectionError, setModelConnectionError] = useState('');
  const [tools, setTools] = useState<ToolSpec[]>([]);
  const [legacyTools, setLegacyTools] = useState<LegacyTool[] | null>(null);
  const [toolsLoading, setToolsLoading] = useState(false);
  const [toolsError, setToolsError] = useState('');
  const [status, setStatus] = useState<ServiceStatus | null>(null);
  const [globalError, setGlobalError] = useState('');
  const [loading, setLoading] = useState(true);
  const [toasts, setToasts] = useState<ToastMessage[]>([]);
  const [tasks, setTasks] = useState(taskFixtures);
  const [skills, setSkills] = useState(skillFixtures);
  const [file, setFile] = useState<FileBuffer | null>(null);
  const [fileLoading, setFileLoading] = useState(false);
  const [terminalLines, setTerminalLines] = useState(['Atlas mock terminal · 不执行真实 shell', '输入 help 查看可用本地命令。']);
  // 终端会话面（契约假设）：sessions 只装载属主真实返回的会话；output 是 read 的真实输出。
  const [terminalSessions, setTerminalSessions] = useState<TerminalSession[]>([]);
  const [activeTerminalId, setActiveTerminalId] = useState<string | null>(null);
  const [terminalOutput, setTerminalOutput] = useState('');
  const [terminalState, setTerminalState] = useState('');
  const [terminalExitCode, setTerminalExitCode] = useState<number | null>(null);
  const [terminalError, setTerminalError] = useState('');
  const [terminalUnwired, setTerminalUnwired] = useState(false);
  const [terminalBusy, setTerminalBusy] = useState(false);
  const terminalCursor = useRef<number | null>(null);
  const [documentResult, setDocumentResult] = useState<GenerateDocumentResponse | null>(null);
  const [documentLoading, setDocumentLoading] = useState(false);
  const [documentError, setDocumentError] = useState('');
  const [installedSkills, setInstalledSkills] = useState<SkillSummary[]>([]);
  const [skillsLoading, setSkillsLoading] = useState(false);
  const [skillsError, setSkillsError] = useState('');
  const [voiceStatus, setVoiceStatus] = useState<VoiceStatus | null>(null);
  const [voiceModels, setVoiceModels] = useState<VoiceModels | null>(null);
  const [voiceLoading, setVoiceLoading] = useState(false);
  const [voiceError, setVoiceError] = useState('');
  const [undoEntries, setUndoEntries] = useState<UndoEntry[]>([]);
  const [undoLoading, setUndoLoading] = useState(false);
  const [undoError, setUndoError] = useState('');
  const [undoBusy, setUndoBusy] = useState<string | null>(null);
  const [memoryResult, setMemoryResult] = useState<MemorySearchResponse | null>(null);
  const [legacyMemoryHits, setLegacyMemoryHits] = useState<string[] | null>(null);
  const [memoryLoading, setMemoryLoading] = useState(false);
  const [memoryError, setMemoryError] = useState('');
  const [embeddingProfiles, setEmbeddingProfiles] = useState<EmbeddingProfile[]>([]);
  const [candidates, setCandidates] = useState<MemoryCandidate[]>([]);
  const [candidatesError, setCandidatesError] = useState('');
  const [childRunItems, setChildRunItems] = useState<ChildRunItem[]>([]);
  const [employeeCards, setEmployeeCards] = useState<EmployeeCard[]>([]);
  const [employeeCardsLoading, setEmployeeCardsLoading] = useState(false);
  const [employeeCardsError, setEmployeeCardsError] = useState('');
  const [emotion, setEmotion] = useState<EmotionState | null>(null);
  const [emotionLoading, setEmotionLoading] = useState(false);
  const [emotionError, setEmotionError] = useState('');
  const streamAbort = useRef<AbortController | null>(null);
  const toastCounter = useRef(0);
  const lastMemoryQuery = useRef<{ query: string; mode: MemorySearchRequest['mode'] } | null>(null);
  const childRunsRef = useRef<ChildRunItem[]>([]);
  childRunsRef.current = childRunItems;

  const notify = (text: string, tone: ToastMessage['tone'] = 'info') => {
    const id = ++toastCounter.current;
    setToasts((items) => [...items, { id, text, tone }]);
    window.setTimeout(() => setToasts((items) => items.filter((item) => item.id !== id)), 4200);
  };

  useEffect(() => {
    let active = true;
    setLoading(true);
    const bootstrap = async () => {
      const [sessionData, messageData, statusData, modelData] = await Promise.all([
        client.listSessions(), client.listMessages(activeSessionId), client.getStatus(), client.listModels(),
      ]);
      if (!active) return;
      setSessions(sessionData);
      setMessages(messageData);
      setStatus(statusData);
      setModels(modelData);
      if (client.kind === 'legacy') {
        setLegacyTools(await client.listTools());
      } else {
        // tools 属主清单单独降级：读取失败只影响工具面板（toolsError），
        // 不连坐会话/模型主流程，也不把失败渲染成一张空表。
        setToolsLoading(true);
        try {
          setTools(await client.listTools());
        } catch (error) {
          setTools([]);
          if (active) setToolsError(error instanceof Error ? error.message : '工具清单读取失败');
        } finally {
          if (active) setToolsLoading(false);
        }
        // 候选/ embedding profile 是 memory 属主路由；gateway 未接线时单独降级，不影响主流程。
        try {
          const [candidateData, profileData] = await Promise.all([
            client.listMemoryCandidates(), client.listEmbeddingProfiles(),
          ]);
          if (!active) return;
          setCandidates(candidateData.candidates);
          setEmbeddingProfiles(profileData.profiles);
        } catch (error) {
          if (active) setCandidatesError(error instanceof Error ? error.message : '候选 API 未接线');
        }
      }
      if (modelData.length && !modelData.some((model) => model.name === settings.model)) {
        setSettings((value) => ({ ...value, model: modelData[0].name }));
      }
    };
    bootstrap().catch((error: unknown) => {
      if (active) setGlobalError(error instanceof Error ? error.message : '初始化失败');
    }).finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [client]);

  useEffect(() => {
    document.documentElement.dataset.theme = settings.theme;
    document.documentElement.dataset.reduceMotion = String(settings.reduceMotion);
  }, [settings.theme, settings.reduceMotion]);

  useEffect(() => () => streamAbort.current?.abort(), []);

  const archiveActiveExchange = () => {
    if (!activeUserMessage) return;
    const assistant: LegacyMessage = {
      id: Date.now() + 1, role: 'assistant', content: runOutput || 'run 未产生正文。', created_at: Date.now() / 1000,
    };
    setMessages((items) => [...items, activeUserMessage, assistant]);
    setActiveUserMessage(null);
    setRunOutput('');
  };

  const selectSession = (id: string) => {
    if (id === activeSessionId) return;
    if (runState !== 'idle' && ACTIVE_STATES.includes(runState)) {
      notify('当前 run 仍在执行，请先停止再切换会话', 'danger');
      return;
    }
    archiveActiveExchange();
    streamAbort.current?.abort();
    setActiveSessionId(id);
    setEvents([]);
    setCurrentRunId(null);
    setRunResult(null);
    setRunState('idle');
    setGlobalError('');
    setRunError('');
    void client.listMessages(id).then(setMessages).catch((error: unknown) => {
      setGlobalError(error instanceof Error ? error.message : '会话读取失败');
    });
    setSidebarOpen(false);
  };

  const newSession = () => {
    if (runState !== 'idle' && ACTIVE_STATES.includes(runState)) {
      notify('当前 run 仍在执行，请先停止', 'danger');
      return;
    }
    archiveActiveExchange();
    const id = `ses_${crypto.randomUUID()}`;
    setSessions((items) => [{ id, title: '新会话', updated_at: Date.now() / 1000, has_summary: false, compacted_upto: 0 }, ...items]);
    setActiveSessionId(id);
    setMessages([]);
    setEvents([]);
    setCurrentRunId(null);
    setRunResult(null);
    setRunState('idle');
    setRunError('');
    setView('chat');
    setSidebarOpen(false);
  };

  const previewKind = (artifact: ArtifactRef): PreviewTab['kind'] =>
    artifact.media_type.startsWith('image/') ? 'image' : artifact.media_type === 'text/html' ? 'web' : 'document';

  const openArtifact = async (artifact: ArtifactRef, activate = true) => {
    if (client.kind === 'legacy') return;
    const existing = previewTabs.find((tab) => tab.id === artifact.artifact_id);
    if (existing) {
      if (activate) setActivePreviewId(existing.id);
      setRightOpen(true);
      setRightTab('preview');
      return;
    }
    const title = artifact.media_type === 'text/html' ? '网页预览' : artifact.media_type.startsWith('image/') ? '预览图.png' : '发布简报.md';
    const tab: PreviewTab = {
      id: artifact.artifact_id, title, kind: previewKind(artifact), artifact, loading: true,
    };
    setPreviewTabs((items) => [...items, tab]);
    if (activate) setActivePreviewId(artifact.artifact_id);
    setRightOpen(true);
    setRightTab('preview');
    try {
      const grant = await client.previewArtifact(artifact);
      setPreviewTabs((items) => items.map((item) => item.id === artifact.artifact_id
        ? { ...item, url: grant.url, expiresAt: grant.expires_at, loading: false } : item));
    } catch (error) {
      setPreviewTabs((items) => items.map((item) => item.id === artifact.artifact_id
        ? { ...item, loading: false, error: error instanceof Error ? error.message : '预览授权失败' } : item));
    }
  };

  const refreshChildRuns = async () => {
    if (client.kind === 'legacy') return;
    await Promise.all(childRunsRef.current.map(async (item) => {
      if (!ACTIVE_STATES.includes(item.state)) return;
      try {
        const result = await client.getRun(item.run_id);
        setChildRunItems((items) => items.map((entry) => entry.run_id === item.run_id
          ? { ...entry, state: result.state, result } : entry));
      } catch {
        // 快照读取失败保留上次状态；不伪造终态。
      }
    }));
  };

  const handleRunEvent = (event: RunEvent) => {
    setEvents((items) => items.some((item) => item.event_id === event.event_id) ? items : [...items, event]);
    switch (event.type) {
      case 'run.queued': setRunState('queued'); break;
      case 'run.started':
      case 'run.tool.call': setRunState('running'); break;
      case 'run.output.delta': {
        const payload = event.payload as OutputDeltaPayload;
        setRunOutput((content) => content + payload.content_delta);
        setRunState('running');
        break;
      }
      case 'run.approval.required':
        setApproval(event.payload as ApprovalRequiredPayload);
        setApprovalMinimized(false);
        setRunState('waiting_approval');
        break;
      case 'run.tool.result': {
        const payload = event.payload as ToolResultPayload;
        setApproval(null);
        setRunState('running');
        if (settings.autoOpenPreview) {
          payload.result.artifacts.forEach((artifact, index) => void openArtifact(artifact, index === 0));
        }
        break;
      }
      case 'run.compacted':
        setCompactSummary((event.payload as { summary: string }).summary);
        setRunState('running');
        break;
      case 'run.message.completed': {
        // deltas 是流式权威来源，但 completed 携带属主已提交的最终正文：非空时用它对齐，
        // 这样断线/410 重放漏掉的增量会被终态正文自愈，而不是静默留下半截回复。
        const { content } = event.payload as { message_id: string; content: string };
        if (typeof content === 'string' && content) setRunOutput(content);
        break;
      }
      case 'run.cancel_requested': setRunState('cancelling'); setApproval(null); break;
      case 'run.recovered': setRunState('running'); break;
      case 'run.succeeded':
      case 'run.failed':
      case 'run.cancelled': {
        const payload = event.payload as TerminalPayload;
        setRunState(payload.state);
        setApproval(null);
        setRunError(payload.error ? `${payload.error.code}：${payload.error.message}` : '');
        if (payload.error) setGlobalError(`${payload.error.code}：${payload.error.message}`);
        if (client.kind !== 'legacy') {
          void client.getRun(event.run_id).then(setRunResult).catch(() => undefined);
          void refreshChildRuns();
        }
        break;
      }
      default: break;
    }
  };

  const sendMessage = async (message: string) => {
    const content = message.trim();
    if (!content || (runState !== 'idle' && ACTIVE_STATES.includes(runState))) return;
    archiveActiveExchange();
    streamAbort.current?.abort();
    const controller = new AbortController();
    streamAbort.current = controller;
    const userMessage: LegacyMessage = { id: Date.now(), role: 'user', content, created_at: Date.now() / 1000 };
    setActiveUserMessage(userMessage);
    setSessions((items) => items.map((item) => item.id === activeSessionId ? { ...item, title: content.slice(0, 28), updated_at: Date.now() / 1000 } : item));
    setEvents([]);
    setRunResult(null);
    setCompactSummary('');
    setRunOutput('');
    setGlobalError('');
    setRunError('');
    setRunState('queued');
    setView('chat');
    if (client.kind === 'legacy') {
      let sid = activeSessionId;
      await client.streamChat({ sessionId: activeSessionId, message: content }, {
        onSession: (newSid) => {
          sid = newSid;
          if (newSid !== activeSessionId) {
            setActiveSessionId(newSid);
            setSessions((items) => items.some((item) => item.id === newSid) ? items
              : [{ id: newSid, title: content.slice(0, 28), updated_at: Date.now() / 1000, has_summary: false, compacted_upto: 0 }, ...items]);
          }
        },
        onEvent: handleRunEvent,
        onConnection: setConnection,
        onError: (error) => {
          setGlobalError(`legacy 事件流：${error.message}`);
          setRunError(error.message);
          setRunState('failed');
          void client.listMessages(sid).then(setMessages).catch(() => undefined);
        },
        onDone: () => {
          // legacy 服务端已持久化消息；done 后以服务端历史为准。
          void client.listMessages(sid).then((items) => {
            setMessages(items);
            setActiveUserMessage(null);
            setRunOutput('');
          }).catch(() => undefined);
        },
      }, controller.signal);
      return;
    }
    try {
      const created = await client.createRun({
        sessionId: activeSessionId, message: content, model: settings.model, reasoning: settings.reasoning,
      });
      setCurrentRunId(created.run_id);
      void client.streamRunEvents(created.run_id, {
        onEvent: handleRunEvent,
        onSnapshot: (snapshot) => {
          setRunResult(snapshot);
          setRunState(snapshot.state);
          setRunOutput(snapshot.output.content);
        },
        onConnection: setConnection,
        onError: (error) => { setGlobalError(`事件流：${error.message}`); setRunError(error.message); },
      }, controller.signal);
    } catch (error) {
      const message = error instanceof Error ? error.message : 'run 创建失败';
      setRunState('failed');
      setGlobalError(message);
      // createRun 失败没有事件、也没有正文：面板据此说清「失败在哪一步」，不补假回复。
      setRunError(`创建 run 失败：${message}`);
    }
  };

  const cancelRun = async () => {
    if (!currentRunId) return;
    if (client.kind === 'legacy') {
      notify('legacy 模式没有取消协议（contracts/compatibility.md）', 'danger');
      return;
    }
    try {
      await client.cancelRun(currentRunId);
      setRunState('cancelling');
    } catch (error) {
      notify(error instanceof Error ? error.message : '停止失败', 'danger');
    }
  };

  const dispatchChild = async (employee: string, message: string) => {
    if (client.kind === 'legacy') {
      notify('legacy 模式不支持子 run 派单', 'danger');
      return;
    }
    const content = message.trim();
    if (!content) return;
    if (!currentRunId || runState === 'idle' || !ACTIVE_STATES.includes(runState)) {
      notify('先发起一个根 run，再派单给子员工（父终态后不能创建子 run）', 'danger');
      return;
    }
    try {
      const created = await client.createRun({
        sessionId: activeSessionId, message: content, model: settings.model,
        reasoning: settings.reasoning, parentRunId: currentRunId,
      });
      setChildRunItems((items) => [...items, {
        run_id: created.run_id, parent_run_id: currentRunId, employee,
        title: content.slice(0, 24), state: 'queued', result: null,
      }]);
      notify(`已派单给${employee} · ${created.run_id.slice(0, 16)}…`, 'success');
      const result = await client.getRun(created.run_id);
      setChildRunItems((items) => items.map((item) => item.run_id === created.run_id
        ? { ...item, state: result.state, result } : item));
    } catch (error) {
      notify(error instanceof Error ? error.message : '派单失败', 'danger');
    }
  };

  const cancelChildRun = async (runId: string) => {
    if (client.kind === 'legacy') return;
    try {
      await client.cancelRun(runId);
      const result = await client.getRun(runId);
      setChildRunItems((items) => items.map((item) => item.run_id === runId
        ? { ...item, state: result.state, result } : item));
    } catch (error) {
      notify(error instanceof Error ? error.message : '子 run 停止失败', 'danger');
    }
  };

  const resolveApproval = async (decision: 'approve' | 'deny') => {
    if (!approval || client.kind === 'legacy') return;
    setApprovalBusy(true);
    try {
      if (decision === 'approve') await client.approve(approval.approval_id);
      else await client.deny(approval.approval_id);
    } catch (error) {
      notify(error instanceof Error ? error.message : '审批提交失败', 'danger');
    } finally {
      setApprovalBusy(false);
    }
  };

  const closePreview = (id: string) => {
    setPreviewTabs((items) => {
      const index = items.findIndex((item) => item.id === id);
      const next = items.filter((item) => item.id !== id);
      if (activePreviewId === id) setActivePreviewId(next[Math.min(index, next.length - 1)]?.id ?? null);
      return next;
    });
  };

  const openFile = async (path: string) => {
    if (client.kind === 'legacy') return;
    if (file?.dirty && file.path !== path) {
      notify('请先保存当前文件，再切换路径', 'danger');
      return;
    }
    setFileLoading(true);
    try {
      const [metadata, content] = await Promise.all([client.getWorkspaceFile(path), client.readWorkspaceFile(path)]);
      setFile({ path, content, savedContent: content, etag: metadata.etag, revision: metadata.revision, dirty: false, saving: false });
    } catch (error) {
      setGlobalError(error instanceof Error ? error.message : '文件读取失败');
    } finally {
      setFileLoading(false);
    }
  };

  const saveFile = async () => {
    if (!file || file.saving || client.kind === 'legacy') return;
    setFile((value) => value ? { ...value, saving: true, error: undefined } : value);
    const saving = file;
    try {
      const metadata = await client.saveWorkspaceFile(saving.path, saving.content, saving.etag);
      setFile((value) => value ? {
        ...value, savedContent: value.content, etag: metadata.etag, revision: metadata.revision,
        dirty: false, saving: false, conflict: undefined,
      } : value);
      notify(`已保存 ${saving.path} · revision ${metadata.revision}`, 'success');
    } catch (error) {
      if (error instanceof ApiError && error.contract.code === 'REVISION_CONFLICT') {
        const [latest, latestContent] = await Promise.all([
          client.getWorkspaceFile(saving.path), client.readWorkspaceFile(saving.path),
        ]);
        setFile((value) => value ? {
          ...value, saving: false,
          conflict: { latestContent, latestEtag: latest.etag, latestRevision: latest.revision },
        } : value);
      } else {
        setFile((value) => value ? { ...value, saving: false, error: error instanceof Error ? error.message : '保存失败' } : value);
      }
    }
  };

  const generateDocument = async (input: { kind: DocumentKind; brief: DocumentBrief; data: DocumentData; path?: string }) => {
    if (client.kind === 'legacy') return;
    if (!input.brief.title.trim() || (input.kind !== 'xlsx' && !input.brief.summary.trim())) {
      setDocumentError(input.kind === 'xlsx' ? '请填写文档标题' : '请填写文档标题与摘要（brief.title / brief.summary）');
      return;
    }
    setDocumentLoading(true);
    setDocumentError('');
    try {
      const result = await client.generateDocument(input.kind, input.brief, input.data, input.path);
      setDocumentResult(result);
      notify(`已生成 ${result.path} · revision ${result.artifact.revision}`, 'success');
    } catch (error) {
      setDocumentError(error instanceof Error ? error.message : '文档生成失败');
    } finally {
      setDocumentLoading(false);
    }
  };

  const refreshTools = async () => {
    if (client.kind === 'legacy') return;
    setToolsLoading(true);
    setToolsError('');
    try {
      setTools(await client.listTools());
    } catch (error) {
      // 注册表是快照：读取失败时清空，不拿旧清单冒充「当前可用工具」。
      setTools([]);
      setToolsError(error instanceof Error ? error.message : '工具清单读取失败');
    } finally {
      setToolsLoading(false);
    }
  };

  /**
   * 开源单机 onboarding：用调用方自带的 base_url/model/api_key 实测端点。
   *
   * 结果只来自属主响应（context 不缓存 api_key，也不做本地推断）。开始测试先清空
   * 上一次结果：避免旧的成功徽章在请求进行中/失败后仍留在屏幕上，冒充这次连接成功。
   */
  const testModelConnection = async (input: ModelConnectionRequest) => {
    if (client.kind === 'legacy') {
      setModelConnection(null);
      setModelConnectionError('legacy 兼容模式没有模型连接测试端点（POST /internal/v1/model/test-connection 只在 http/mock 模式可用）');
      return;
    }
    setModelConnectionLoading(true);
    setModelConnectionError('');
    setModelConnection(null);
    try {
      setModelConnection(await client.testModelConnection(input));
    } catch (error) {
      setModelConnection(null);
      setModelConnectionError(error instanceof Error ? error.message : '模型连接测试失败');
    } finally {
      setModelConnectionLoading(false);
    }
  };

  const refreshSkills = async () => {
    if (client.kind === 'legacy') return;
    setSkillsLoading(true);
    setSkillsError('');
    try {
      const inventory = await client.listSkills();
      setInstalledSkills(inventory.skills);
    } catch (error) {
      setSkillsError(error instanceof Error ? error.message : '技能列表读取失败');
    } finally {
      setSkillsLoading(false);
    }
  };

  const setSkillEnabled = async (name: string, enabled: boolean) => {
    if (client.kind === 'legacy') return;
    try {
      const detail = await client.toggleSkill(name, enabled);
      setInstalledSkills((items) => items.map((item) => item.name === detail.name ? { ...item, ...detail } : item));
      notify(`${detail.name} 已${detail.enabled ? '启用' : '停用'}`, 'success');
    } catch (error) {
      notify(error instanceof Error ? error.message : '技能开关失败', 'danger');
    }
  };

  const confirmSkill = async (name: string, approver: string) => {
    if (client.kind === 'legacy') return false;
    try {
      const detail = await client.confirmSkill(name, approver);
      setInstalledSkills((items) => items.map((item) => item.name === detail.name ? { ...item, ...detail } : item));
      notify(`已确认启用 ${detail.name} · approver ${approver}`, 'success');
      return true;
    } catch (error) {
      notify(error instanceof Error ? error.message : '技能确认失败', 'danger');
      return false;
    }
  };

  /**
   * voice 属主（P08/P09）只读投影：先读状态，再读 manifest。
   *
   * status 是面板的主证据（它已带 manifest），失败时清空上一次状态——语音状态是
   * 实时快照，留旧值会被误读成当前状态。models 只用来补 licenses 汇总，该路由
   * 在旧部署可能未装配，单独失败不连坐状态投影（面板回落到条目自带的 license）。
   */
  const refreshVoice = async () => {
    if (client.kind === 'legacy') return;
    setVoiceLoading(true);
    setVoiceError('');
    try {
      setVoiceStatus(await client.voiceStatus());
      try {
        setVoiceModels(await client.voiceModels());
      } catch {
        setVoiceModels(null);
      }
    } catch (error) {
      setVoiceStatus(null);
      setVoiceModels(null);
      setVoiceError(error instanceof Error ? error.message : 'voice 状态读取失败');
    } finally {
      setVoiceLoading(false);
    }
  };

  /**
   * gateway 撤销日志：list 是唯一真源。undo/redo 之后一律重读，不在本地推算新状态
   * （属主可能因冲突拒绝或改写相邻条目）。读取失败时清空清单，不保留上次快照冒充当前。
   */
  const refreshUndo = async () => {
    if (client.kind === 'legacy') return;
    setUndoLoading(true);
    setUndoError('');
    try {
      setUndoEntries(await client.listUndo());
    } catch (error) {
      setUndoEntries([]);
      setUndoError(error instanceof Error ? error.message : '撤销日志读取失败');
    } finally {
      setUndoLoading(false);
    }
  };

  const applyUndoAction = async (actionId: string, direction: 'undo' | 'redo') => {
    if (client.kind === 'legacy') return;
    setUndoBusy(actionId);
    setUndoError('');
    try {
      if (direction === 'undo') await client.undoAction(actionId);
      else await client.redoAction(actionId);
      await refreshUndo();
      notify(direction === 'undo' ? `已撤销 ${actionId}` : `已重做 ${actionId}`, 'success');
    } catch (error) {
      const message = error instanceof Error
        ? error.message
        : direction === 'undo' ? '撤销失败' : '重做失败';
      // 409 = 目标已变化/方向重复：不伪造成功，也不改写清单，让用户重读现状后再决定。
      setUndoError(`${message} · 列表未更新，请点「刷新」重新读取后再试`);
      notify(message, 'danger');
    } finally {
      setUndoBusy(null);
    }
  };

  const searchMemory = async (query: string, mode: MemorySearchRequest['mode']) => {
    if (!query.trim()) { setMemoryError('请输入检索内容'); return; }
    setMemoryLoading(true);
    setMemoryError('');
    lastMemoryQuery.current = { query, mode };
    try {
      if (client.kind === 'legacy') {
        const result = await client.searchMemory(query, 8);
        setLegacyMemoryHits(result.hits);
        setMemoryResult(null);
      } else {
        const result = await client.searchMemories({
          workspace_id: WORKSPACE_ID, query, mode, limit: 8,
          ...(mode === 'keyword' ? {} : { embedding_profile_id: 'emb_fake_v1' }),
          filters: { kinds: ['fact', 'preference', 'task', 'episode'], session_id: null, include_expired: false },
        });
        setMemoryResult(result);
        setLegacyMemoryHits(null);
      }
    } catch (error) {
      setMemoryError(error instanceof Error ? error.message : '记忆检索失败');
    } finally {
      setMemoryLoading(false);
    }
  };

  const forgetMemoryHit = async (memoryId: string, revision: number) => {
    if (client.kind === 'legacy') return;
    try {
      await client.forgetMemory(memoryId, revision);
      notify('已遗忘：记录、FTS 与向量版本一并删除', 'success');
      if (lastMemoryQuery.current) await searchMemory(lastMemoryQuery.current.query, lastMemoryQuery.current.mode);
    } catch (error) {
      notify(error instanceof Error ? error.message : '遗忘失败', 'danger');
    }
  };

  const refreshCandidates = async () => {
    if (client.kind === 'legacy') return;
    try {
      const data = await client.listMemoryCandidates();
      setCandidates(data.candidates);
      setCandidatesError('');
    } catch (error) {
      setCandidatesError(error instanceof Error ? error.message : '候选读取失败');
    }
  };

  /**
   * services/employees 卡片面：属主 list 是唯一真源（gateway 目前未代理该前缀）。
   * 读取失败时清空清单并留下 error —— 面板据此显示「卡片 API 未接线」，
   * 不把失败渲染成空 roster，也不用 fixture roster 冒充属主卡片。
   */
  const refreshEmployeeCards = async () => {
    if (client.kind === 'legacy') return;
    setEmployeeCardsLoading(true);
    setEmployeeCardsError('');
    try {
      setEmployeeCards(await client.listEmployeeCards());
    } catch (error) {
      setEmployeeCards([]);
      setEmployeeCardsError(error instanceof Error ? error.message : '员工卡片读取失败');
    } finally {
      setEmployeeCardsLoading(false);
    }
  };

  /**
   * memory 属主 emotion-state 只读投影：失败时清空上一次状态（激素值是实时快照，
   * 留旧值会被误读成当前情绪），面板显示「不可用」而不回退成编造数值。
   */
  const refreshEmotion = async () => {
    if (client.kind === 'legacy') return;
    setEmotionLoading(true);
    setEmotionError('');
    try {
      setEmotion(await client.emotionState());
    } catch (error) {
      setEmotion(null);
      setEmotionError(error instanceof Error ? error.message : '情绪状态读取失败');
    } finally {
      setEmotionLoading(false);
    }
  };

  const candidateAction = async (action: () => Promise<unknown>, success: string) => {
    try {
      await action();
      await refreshCandidates();
      notify(success, 'success');
    } catch (error) {
      notify(error instanceof Error ? error.message : '候选操作失败', 'danger');
    }
  };

  const correctCandidate = (candidateId: string, text: string, revision: number) => {
    if (client.kind === 'legacy') return Promise.resolve();
    return candidateAction(() => client.correctCandidate(candidateId, text, revision), '候选已更正（revision +1）');
  };

  const adoptCandidate = (candidateId: string, revision: number) => {
    if (client.kind === 'legacy') return Promise.resolve();
    return candidateAction(() => client.approveCandidate(candidateId, revision), '候选已采纳为正式记忆');
  };

  const rejectCandidate = (candidateId: string, revision: number) => {
    if (client.kind === 'legacy') return Promise.resolve();
    return candidateAction(() => client.rejectCandidate(candidateId, revision), '候选已拒绝，不会进入召回');
  };

  const forgetCandidate = (candidateId: string) => {
    if (client.kind === 'legacy') return Promise.resolve();
    return candidateAction(() => client.forgetCandidate(candidateId), '候选已遗忘');
  };

  /**
   * 终端输出读取：cursor=null 读尾部快照并替换；cursor=N 读增量并追加
   * （契约语义见 api/types.ts TerminalSession 注释）。
   * 失败只挂 error/unwired 分类，**保留上一次真实输出**，不补任何伪造行；
   * 未接线时面板据此显示「终端 API 未接线」。
   */
  const readTerminalOutput = async (sessionId: string, cursor: number | null, append: boolean) => {
    if (client.kind === 'legacy') return;
    try {
      const result = await client.terminalRead(sessionId, cursor);
      setTerminalOutput((current) => (append ? current + result.output : result.output));
      terminalCursor.current = result.next_cursor;
      setTerminalState(result.state);
      setTerminalExitCode(result.exit_code);
      setTerminalError('');
      setTerminalUnwired(false);
    } catch (error) {
      const failure = terminalFailure(error, '终端读取失败');
      setTerminalError(failure.detail);
      setTerminalUnwired(failure.unwired);
    }
  };

  const resetTerminalView = () => {
    setActiveTerminalId(null);
    setTerminalOutput('');
    setTerminalState('');
    setTerminalExitCode(null);
    terminalCursor.current = null;
  };

  const createTerminalSession = async () => {
    if (client.kind === 'legacy') {
      notify('legacy 模式没有终端协议', 'danger');
      return;
    }
    setTerminalBusy(true);
    setTerminalError('');
    setTerminalUnwired(false);
    try {
      const session = await client.terminalCreate();
      setTerminalSessions((items) => [...items, session]);
      resetTerminalView();
      setActiveTerminalId(session.session_id);
      setTerminalState(session.state);
      await readTerminalOutput(session.session_id, null, false);
    } catch (error) {
      // 创建失败：不留「半个会话」——清空会话栏与输出，只保留真实错误。
      const failure = terminalFailure(error, '终端会话创建失败');
      setTerminalSessions([]);
      resetTerminalView();
      setTerminalError(failure.detail);
      setTerminalUnwired(failure.unwired);
    } finally {
      setTerminalBusy(false);
    }
  };

  const selectTerminalSession = (id: string) => {
    if (id === activeTerminalId) return;
    setActiveTerminalId(id);
    setTerminalOutput('');
    setTerminalState('');
    setTerminalExitCode(null);
    setTerminalError('');
    setTerminalUnwired(false);
    terminalCursor.current = null;
    void readTerminalOutput(id, null, false);
  };

  const writeTerminal = async (data: string) => {
    if (client.kind === 'legacy' || !activeTerminalId) return;
    const sessionId = activeTerminalId;
    setTerminalBusy(true);
    setTerminalError('');
    try {
      await client.terminalWrite(sessionId, data.endsWith('\n') ? data : `${data}\n`);
      // 写入后按上次游标读增量：只有游标已声明时才追加，否则重读尾部快照。
      await readTerminalOutput(sessionId, terminalCursor.current, terminalCursor.current !== null);
    } catch (error) {
      const failure = terminalFailure(error, '终端写入失败');
      setTerminalError(failure.detail);
      setTerminalUnwired(failure.unwired);
    } finally {
      setTerminalBusy(false);
    }
  };

  const readTerminal = async () => {
    if (client.kind === 'legacy' || !activeTerminalId) return;
    await readTerminalOutput(activeTerminalId, terminalCursor.current, terminalCursor.current !== null);
  };

  const closeTerminalSession = async () => {
    if (client.kind === 'legacy' || !activeTerminalId) return;
    const sessionId = activeTerminalId;
    setTerminalBusy(true);
    setTerminalError('');
    try {
      await client.terminalClose(sessionId);
      setTerminalSessions((items) => items.filter((item) => item.session_id !== sessionId));
      if (activeTerminalId === sessionId) resetTerminalView();
      notify('已关闭终端会话', 'success');
    } catch (error) {
      const failure = terminalFailure(error, '终端会话关闭失败');
      setTerminalError(failure.detail);
      setTerminalUnwired(failure.unwired);
    } finally {
      setTerminalBusy(false);
    }
  };

  const employeeItems: Employee[] = employees.map((employee) => {
    const children = childRunItems.filter((item) => item.employee === employee.name);
    const state: Employee['state'] = children.some((item) => item.state === 'waiting_approval') ? '等待审批'
      : children.some((item) => ACTIVE_STATES.includes(item.state)) ? '执行中' : '空闲';
    return { ...employee, state };
  });

  const value: WorkbenchContextValue = {
    client, mode, view, setView, sidebarOpen, setSidebarOpen, rightOpen, setRightOpen,
    rightTab, setRightTab, settingsOpen, setSettingsOpen, settings,
    updateSettings: (patch) => setSettings((current) => ({ ...current, ...patch })),
    sessions, activeSessionId, selectSession, newSession, messages, activeUserMessage, runOutput,
    events, currentRunId, runState, runResult, runError, connection, compactSummary, sendMessage, cancelRun,
    approval, approvalBusy, approvalMinimized, setApprovalMinimized, resolveApproval, previewTabs, activePreviewId, setActivePreviewId,
    openArtifact, closePreview, models, modelConnection, modelConnectionLoading, modelConnectionError, testModelConnection, tools, legacyTools, toolsLoading, toolsError, refreshTools, status, globalError, setGlobalError, loading, toasts, notify,
    tasks,
    moveTask: (id) => setTasks((items) => items.map((task) => task.id === id
      ? { ...task, lane: task.lane === 'queued' ? 'running' : task.lane === 'running' ? 'done' : 'queued' } : task)),
    skills,
    toggleSkill: (id) => setSkills((items) => items.map((skill) => skill.id === id ? { ...skill, enabled: !skill.enabled } : skill)),
    filePaths: mode === 'legacy' ? [] : filePaths, file, fileLoading, openFile,
    updateFileContent: (content) => setFile((value) => value ? { ...value, content, dirty: content !== value.savedContent } : value),
    saveFile,
    resolveFileConflict: (choice) => setFile((value) => {
      if (!value?.conflict) return value;
      if (choice === 'mine') return { ...value, conflict: undefined };
      return {
        ...value, content: value.conflict.latestContent, savedContent: value.conflict.latestContent,
        etag: value.conflict.latestEtag, revision: value.conflict.latestRevision, dirty: false, conflict: undefined,
      };
    }),
    simulateFileConflict: () => {
      if (!file || !mockTransport) return;
      mockTransport.simulateExternalWrite(file.path);
      notify('mock：已模拟另一会话写入，新保存将触发 409', 'info');
    },
    terminalLines,
    executeTerminal: (command) => {
      const line = command.trim();
      if (!line) return;
      if (line === 'clear') { setTerminalLines([]); return; }
      const output = line === 'help'
        ? '本地命令：help / status / run events / clear'
        : line === 'status' ? `run=${runState} · durable_seq=${connection.last_seq} · mode=${mode}`
        : line === 'run events' ? `已接收 ${events.filter((event) => event.persistence === 'durable').length} 条 durable 事件`
        : '未执行：真实 shell 必须经 run_shell、沙箱和审批接线。';
      setTerminalLines((lines) => [...lines, `› ${line}`, output]);
    },
    terminalSessions, activeTerminalId, terminalOutput, terminalState, terminalExitCode,
    terminalError, terminalUnwired, terminalBusy,
    createTerminalSession, selectTerminalSession, writeTerminal, readTerminal, closeTerminalSession,
    generateDocument, documentResult, documentLoading, documentError,
    installedSkills, skillsLoading, skillsError, refreshSkills, setSkillEnabled, confirmSkill,
    voiceStatus, voiceModels, voiceLoading, voiceError, refreshVoice,
    undoEntries, undoLoading, undoError, undoBusy, refreshUndo,
    applyUndo: (actionId) => applyUndoAction(actionId, 'undo'),
    applyRedo: (actionId) => applyUndoAction(actionId, 'redo'),
    searchMemory, memoryResult, legacyMemoryHits, memoryLoading, memoryError,
    forgetMemoryHit, embeddingProfiles, candidates, candidatesError, refreshCandidates,
    correctCandidate, adoptCandidate, rejectCandidate, forgetCandidate,
    childRunItems, employeeItems, dispatchChild, refreshChildRuns, cancelChildRun,
    employeeCards, employeeCardsLoading, employeeCardsError, refreshEmployeeCards,
    emotion, emotionLoading, emotionError, refreshEmotion,
  };

  return <WorkbenchContext.Provider value={value}>{children}</WorkbenchContext.Provider>;
}

export function useWorkbench(): WorkbenchContextValue {
  const value = useContext(WorkbenchContext);
  if (!value) throw new Error('useWorkbench 必须在 WorkbenchProvider 内使用');
  return value;
}
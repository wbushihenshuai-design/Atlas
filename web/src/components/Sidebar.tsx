import { Blocks, Brain, CheckSquare, Code2, Cpu, FileText, MessageSquare, Mic, Plus, Puzzle, RotateCcw, Settings, Users, Wrench, X } from 'lucide-react';
import type { LucideIcon } from 'lucide-react';
import { useWorkbench } from '../state/WorkbenchContext';
import type { ViewId } from '../types';

const navigation: Array<{ id: ViewId; label: string; icon: LucideIcon }> = [
  { id: 'chat', label: '对话', icon: MessageSquare },
  { id: 'tasks', label: '任务看板', icon: CheckSquare },
  { id: 'memory', label: '记忆', icon: Brain },
  { id: 'employees', label: '员工', icon: Users },
  { id: 'extensions', label: '技能与 MCP', icon: Blocks },
  { id: 'tools', label: '工具', icon: Wrench },
  { id: 'skills', label: '技能库', icon: Puzzle },
  { id: 'models', label: '模型', icon: Cpu },
  { id: 'ide', label: 'IDE', icon: Code2 },
  { id: 'documents', label: '文档', icon: FileText },
  { id: 'voice', label: '语音', icon: Mic },
  { id: 'undo', label: '撤销', icon: RotateCcw },
  { id: 'settings', label: '设置', icon: Settings },
];

export function Sidebar() {
  const { view, setView, sessions, activeSessionId, selectSession, newSession, setSettingsOpen, mode, sidebarOpen, setSidebarOpen, tasks } = useWorkbench();
  const navigate = (id: ViewId) => { setView(id); setSidebarOpen(false); };
  return (
    <>
      {sidebarOpen && <button className="sidebar-scrim" aria-label="关闭导航" onClick={() => setSidebarOpen(false)} />}
      <aside className={`sidebar ${sidebarOpen ? 'is-open' : ''}`} aria-label="工作台导航">
        <div className="brand-row">
          <button className="brand" onClick={() => navigate('chat')} aria-label="Atlas 首页">
            <span className="brand-mark" aria-hidden="true">J/</span>
            <span><strong>J.A.R.V.I.S</strong><small>贾维斯智能工作台</small></span>
          </button>
          <button className="icon-button mobile-only" aria-label="关闭侧栏" onClick={() => setSidebarOpen(false)}><X size={18} /></button>
        </div>
        <div className="environment-line"><span className="environment-dot" />{mode === 'mock' ? '本地契约 mock' : mode === 'legacy' ? 'HTTP · legacy /api/chat' : 'HTTP · /api/v1'}<span>WS7</span></div>
        <nav className="primary-nav" aria-label="功能">
          {navigation.map(({ id, label, icon: Icon }) => (
            <button key={id} className={view === id ? 'nav-item active' : 'nav-item'} aria-current={view === id ? 'page' : undefined} onClick={() => navigate(id)}>
              <Icon size={17} aria-hidden="true" /><span>{label}</span>
              {id === 'tasks' && <span className="nav-count">{tasks.length}</span>}
            </button>
          ))}
        </nav>
        <div className="sidebar-divider" />
        <section className="session-section" aria-labelledby="session-heading">
          <div className="section-heading-row">
            <h2 id="session-heading">会话</h2>
            <button className="icon-button" aria-label="新建会话" title="新建会话" onClick={newSession}><Plus size={17} /></button>
          </div>
          <div className="session-list">
            {sessions.map((session) => (
              <button key={session.id} className={activeSessionId === session.id ? 'session-item active' : 'session-item'} onClick={() => selectSession(session.id)}>
                <span className="session-title">{session.title}</span>
                <span className="session-meta">{session.has_summary ? '已压缩 · 原文保留' : '未压缩'}</span>
              </button>
            ))}
            {!sessions.length && <p className="muted-small">暂无会话</p>}
          </div>
        </section>
        <div className="sidebar-bottom">
          <div className="quota-note"><span>本期范围</span><strong>{mode === 'mock' ? 'UI + mock' : 'UI + gateway'}</strong><p>{mode === 'mock' ? '不连接真实模型、shell 或桌面。' : '经 gateway 接线；不直连内部服务。'}</p></div>
          <button className="profile-button" onClick={() => setSettingsOpen(true)}>
            <span className="avatar">林</span><span><strong>林舟</strong><small>个人工作区</small></span><Settings size={16} aria-hidden="true" />
          </button>
        </div>
      </aside>
    </>
  );
}

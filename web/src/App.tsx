import { useState } from 'react';
import { AlertCircle, CheckCircle2, Info, X } from 'lucide-react';
import { createDefaultClient } from './api';
import type { ApiMode, ClientBundle } from './api';
import type { WorkbenchClient } from './api/client';
import type { LegacyClient } from './api/legacy';
import type { MockTransport } from './api/mock/server';
import { WorkbenchProvider, useWorkbench } from './state/WorkbenchContext';
import { Sidebar } from './components/Sidebar';
import { Topbar } from './components/Topbar';
import { RightDock } from './components/RightDock';
import { ApprovalDialog } from './components/ApprovalDialog';
import { SettingsDrawer } from './components/SettingsDrawer';
import { EditorConflictDialog } from './components/EditorConflictDialog';
import { WorkspaceSwitch } from './workspaces/WorkspaceSwitch';
import './styles.css';

interface AppProps {
  client?: WorkbenchClient | LegacyClient;
  mockTransport?: MockTransport;
  mode?: ApiMode;
}

export default function App(props: AppProps) {
  const [bundle] = useState<ClientBundle>(() => props.client
    ? { client: props.client, mockTransport: props.mockTransport, mode: props.mode ?? 'mock', baseUrl: '' }
    : createDefaultClient());
  return <WorkbenchProvider client={bundle.client} mockTransport={bundle.mockTransport} mode={bundle.mode}><Shell /></WorkbenchProvider>;
}

function Shell() {
  const { globalError, setGlobalError, toasts, rightOpen, approval, approvalMinimized, setApprovalMinimized } = useWorkbench();
  return <div className="app-shell">
    <a className="skip-link" href="#main-content">跳到主内容</a>
    <Sidebar />
    <div className="app-main">
      <Topbar />
      {globalError && <div className="global-error" role="alert"><AlertCircle size={17} /><p>{globalError}</p><button aria-label="关闭错误提示" onClick={() => setGlobalError('')}><X size={15} /></button></div>}
      <main id="main-content" className="main-workspace" tabIndex={-1}><WorkspaceSwitch /></main>
    </div>
    {rightOpen && <button className="dock-scrim" aria-label="关闭右栏遮罩" onClick={() => undefined} />}
    <RightDock />
    {approval && approvalMinimized && <button className="approval-pending-pill" onClick={() => setApprovalMinimized(false)}><AlertCircle size={14} />审批待处理 · {approval.name}</button>}
    <ApprovalDialog />
    <SettingsDrawer />
    <EditorConflictDialog />
    <div className="toast-region" aria-live="polite" aria-atomic="false">{toasts.map((toast) => <div className={`toast ${toast.tone}`} key={toast.id}>{toast.tone === 'success' ? <CheckCircle2 size={16} /> : toast.tone === 'danger' ? <AlertCircle size={16} /> : <Info size={16} />}<span>{toast.text}</span></div>)}</div>
  </div>;
}

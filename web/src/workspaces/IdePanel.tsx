import { useEffect, useState } from 'react';
import { ChevronDown, FileCode2, FlaskConical, Folder, Plus, RefreshCw, Save, SquareTerminal, X } from 'lucide-react';
import { useWorkbench } from '../state/WorkbenchContext';

interface TreeNode { name: string; path?: string; children: TreeNode[] }

// 属主状态词表是自由串：认识的翻译，词表外的值原样显示（不猜成 running）。
const terminalStateNames: Record<string, string> = {
  running: '运行中', starting: '启动中', exited: '已退出', closed: '已关闭',
};

function terminalStateName(state: string): string {
  if (!state) return '状态未声明';
  return terminalStateNames[state] ?? state;
}

function buildTree(paths: string[]): TreeNode[] {
  const root: TreeNode = { name: '', children: [] };
  for (const path of paths) {
    let parent = root;
    path.split('/').forEach((name, index, parts) => {
      let child = parent.children.find((node) => node.name === name);
      if (!child) {
        child = { name, children: [], ...(index === parts.length - 1 ? { path } : {}) };
        parent.children.push(child);
      }
      parent = child;
    });
  }
  return root.children;
}

export function IdePanel() {
  const {
    filePaths, file, fileLoading, openFile, updateFileContent, saveFile, mode, simulateFileConflict,
    terminalLines, executeTerminal, view,
    terminalSessions, activeTerminalId, terminalOutput, terminalState, terminalExitCode,
    terminalError, terminalUnwired, terminalBusy,
    createTerminalSession, selectTerminalSession, writeTerminal, readTerminal, closeTerminalSession,
  } = useWorkbench();
  const [command, setCommand] = useState('');
  const [localCommand, setLocalCommand] = useState('');
  useEffect(() => { if (view === 'ide' && !file && mode !== 'legacy') void openFile('README.md'); }, [view]);
  const tree = buildTree(filePaths);
  if (mode === 'legacy') {
    return <div className="workspace-page"><div className="empty-state"><FileCode2 size={24} /><h3>legacy 模式不提供 WorkspaceFile API</h3><p>文件 revision/ETag 条件写只在 /api/v1（artifacts 属主）提供；切换到 http 模式后可用。终端会话面（契约假设）同样只在 /api/v1 模式尝试，legacy 无终端协议；本地 mock 命令不执行 shell。</p></div></div>;
  }
  return <div className="ide-page">
    <aside className="file-tree" aria-label="工作区文件树"><div className="ide-pane-heading"><span>文件</span><small>mock 索引</small></div><ul role="tree">{tree.map((node) => <TreeItem key={node.name} node={node} activePath={file?.path} onOpen={(path) => void openFile(path)} depth={0} />)}</ul><p className="tree-note">真实目录索引需由 artifacts 属主提供结构化 entries/cursor。</p></aside>
    <section className="editor-pane" aria-label="代码编辑器">
      <div className="editor-toolbar"><div className="editor-file-title"><FileCode2 size={15} /><strong>{file?.path ?? '未打开文件'}</strong>{file?.dirty && <span className="dirty-badge">未保存</span>}</div><div className="editor-actions">{mode === 'mock' && <button className="button ghost" disabled={!file} onClick={simulateFileConflict} title="仅 mock：模拟另一会话提高 revision"><FlaskConical size={14} />模拟外部写入</button>}<button className="button primary small" disabled={!file?.dirty || file.saving} onClick={() => void saveFile()}><Save size={14} />{file?.saving ? '保存中…' : '保存'}</button></div></div>
      <div className="editor-statusbar"><span>revision {file?.revision ?? '—'}</span><span>If-Match {file?.etag ? `${file.etag.slice(0, 18)}…` : '—'}</span><span>UTF-8</span></div>
      {fileLoading && <div className="loading-block">正在读取 WorkspaceFile 与内容…</div>}
      {file && <label className="editor-label"><span className="sr-only">编辑 {file.path}</span><textarea className="code-editor" value={file.content} onChange={(event) => updateFileContent(event.target.value)} spellCheck={false} aria-label={`编辑 ${file.path}`} /></label>}
      {file?.error && <div className="inline-error" role="alert">{file.error}</div>}
      <div className="editor-help">保存使用强 ETag 条件写；409 时先重读并合并，不提供强制覆盖。</div>
    </section>
    <section className="terminal-pane" aria-label="终端会话">
      <div className="ide-pane-heading"><span><SquareTerminal size={14} />终端</span><small>{mode === 'mock' ? '契约 mock · 不执行 shell' : '经 gateway · 未接线时如实报错'}</small></div>
      <div className="terminal-sessionbar">
        <div className="terminal-session-tabs" role="tablist" aria-label="终端会话列表">
          {terminalSessions.map((session) => <button
            key={session.session_id}
            type="button"
            role="tab"
            aria-selected={activeTerminalId === session.session_id}
            className={activeTerminalId === session.session_id ? 'terminal-session-tab active' : 'terminal-session-tab'}
            onClick={() => selectTerminalSession(session.session_id)}
          >
            <span>{session.shell || 'shell 未声明'}</span>
            <small>{terminalStateName(session.state)}</small>
          </button>)}
          {!terminalSessions.length && <span className="terminal-session-empty">无终端会话</span>}
        </div>
        <div className="terminal-session-actions">
          {terminalExitCode !== null && <span className="terminal-exit">exit {terminalExitCode}</span>}
          <button type="button" className="button ghost small" aria-label="新建终端会话" disabled={terminalBusy} onClick={() => void createTerminalSession()}><Plus size={13} />新建会话</button>
          <button type="button" className="button ghost small" aria-label="刷新终端输出" disabled={terminalBusy || !activeTerminalId} onClick={() => void readTerminal()}><RefreshCw size={13} />刷新</button>
          <button type="button" className="button ghost small" aria-label="关闭终端会话" disabled={terminalBusy || !activeTerminalId} onClick={() => void closeTerminalSession()}><X size={13} />关闭</button>
        </div>
      </div>
      {terminalUnwired && <div className="inline-error terminal-alert" role="alert">终端 API 未接线：{terminalError}。面板不会伪造终端输出（契约假设见 README「终端」）。</div>}
      {!terminalUnwired && terminalError && <div className="inline-error terminal-alert" role="alert">终端错误：{terminalError}</div>}
      <div className="terminal-output" role="log" aria-live="polite" aria-label="终端输出">
        {terminalOutput
          ? <pre>{terminalOutput}</pre>
          : <p className="terminal-hint">{activeTerminalId
            ? `会话${terminalStateName(terminalState)} · 暂无输出（属主返回空是真实回答，不补提示行）`
            : '还没有终端会话：点「新建会话」按契约创建；路由未接线时会如实显示。'}</p>}
      </div>
      <form className="terminal-input" onSubmit={(event) => { event.preventDefault(); void writeTerminal(command).then(() => setCommand('')); }}>
        <span>›</span>
        <input aria-label="终端输入" value={command} onChange={(event) => setCommand(event.target.value)} placeholder={activeTerminalId ? '输入命令（写入活动会话）' : '先新建终端会话'} disabled={!activeTerminalId || terminalBusy} />
        <button type="submit" aria-label="发送终端输入" disabled={!activeTerminalId || terminalBusy || !command.trim()}>发送</button>
      </form>
      {mode === 'mock' && <details className="terminal-local">
        <summary>本地 mock 命令（不执行 shell，仅本地状态自检）</summary>
        <div className="terminal-output terminal-local-output" role="log" aria-live="polite">{terminalLines.map((line, index) => <pre key={`${index}-${line}`}>{line}</pre>)}</div>
        <form className="terminal-input" onSubmit={(event) => { event.preventDefault(); executeTerminal(localCommand); setLocalCommand(''); }}>
          <span>›</span>
          <input aria-label="终端命令" value={localCommand} onChange={(event) => setLocalCommand(event.target.value)} placeholder="help" />
          <button type="submit" aria-label="本地 mock 发送">发送</button>
        </form>
      </details>}
    </section>
  </div>;
}

function TreeItem({ node, activePath, onOpen, depth }: { node: TreeNode; activePath?: string; onOpen: (path: string) => void; depth: number }) {
  return <li role="treeitem" aria-expanded={node.path ? undefined : true}>{node.path ? <button className={activePath === node.path ? 'file-node active' : 'file-node'} style={{ paddingLeft: `${12 + depth * 14}px` }} onClick={() => onOpen(node.path!)}><FileCode2 size={14} /><span>{node.name}</span>{activePath === node.path && <span className="file-active-dot" />}</button> : <><div className="folder-node" style={{ paddingLeft: `${12 + depth * 14}px` }}><ChevronDown size={13} /><Folder size={14} /><span>{node.name}</span></div><ul role="group">{node.children.map((child) => <TreeItem key={child.name} node={child} activePath={activePath} onOpen={onOpen} depth={depth + 1} />)}</ul></>}</li>;
}
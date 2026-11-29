import { Menu, Orbit, PanelRight, Settings, Wifi, WifiOff } from 'lucide-react';
import { useWorkbench } from '../state/WorkbenchContext';
import type { ViewId } from '../types';

const titles: Record<ViewId, { title: string; subtitle: string }> = {
  chat: { title: '发布前检查与简报', subtitle: '对话、工具与审批在同一条 durable 时间线上' },
  tasks: { title: '后台任务', subtitle: '本地编排 fixture · 不代表服务端持久任务' },
  memory: { title: '记忆', subtitle: '按工作区召回，保留来源与检索模式' },
  employees: { title: '员工', subtitle: '预算、权限与父子 run 关系一目了然' },
  extensions: { title: '技能与 MCP', subtitle: '技能 fixture 与真实 ToolSpec 分开呈现' },
  tools: { title: '工具', subtitle: '只读 ToolSpec 注册表 · 副作用徽章只看属主声明的 side_effecting' },
  skills: { title: '技能库', subtitle: '已安装技能 · 首次启用需 usr_ 用户 principal 确认' },
  models: { title: '模型与 reasoning', subtitle: '只公开能力与限制 · 缺失字段显示未知 · 不读取或保存密钥' },
  ide: { title: '工作区 IDE', subtitle: 'ETag 条件写 · 冲突必须重读合并' },
  documents: { title: '文档生成', subtitle: 'DOCX/PPTX/XLSX/PDF · 不可变产物与预览描述符' },
  voice: { title: '语音', subtitle: 'voice 属主只读投影 · foundation mode，无真音频' },
  undo: { title: '撤销与重做', subtitle: 'gateway 撤销日志 · undo 恢复 before 快照，冲突必须重读' },
  settings: { title: '设置与接入', subtitle: '开源单机 · 自带模型端点（BYO）· 连接测试只报告实测的 chat / tools 结论' },
};

export function Topbar() {
  const { view, setView, setSidebarOpen, rightOpen, setRightOpen, connection, runState } = useWorkbench();
  const { title, subtitle } = titles[view];
  return (
    <header className="topbar">
      <div className="topbar-title">
        <button className="icon-button mobile-menu" aria-label="打开导航" onClick={() => setSidebarOpen(true)}><Menu size={20} /></button>
        <div><h1>{title}</h1><p>{subtitle}</p></div>
      </div>
      <div className="topbar-actions">
        {runState !== 'idle' && <span className={`connection-badge ${connection.state}`} title={`最后 durable seq ${connection.last_seq}`}>
          {connection.state === 'closed' ? <WifiOff size={14} /> : <Wifi size={14} />}
          {connection.state === 'reconnecting' ? '正在重连' : connection.state === 'open' ? '流式已连接' : connection.state === 'connecting' ? '连接中' : '流式已关闭'}
        </span>}
        <a className="button ghost small" href="/hud/" style={{ display: 'inline-flex', alignItems: 'center', gap: 6, textDecoration: 'none' }} title="打开 J.A.R.V.I.S 3D 全息 HUD 控制台"><Orbit size={15} />全息 HUD</a>
        <button className={rightOpen ? 'icon-button selected' : 'icon-button'} aria-label={rightOpen ? '收起右栏' : '打开右栏'} title="预览 / 运行" onClick={() => setRightOpen(!rightOpen)}><PanelRight size={19} /></button>
        <button className="icon-button" aria-label="打开设置" onClick={() => setView('settings')}><Settings size={19} /></button>
      </div>
    </header>
  );
}

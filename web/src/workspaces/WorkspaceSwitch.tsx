import { useWorkbench } from '../state/WorkbenchContext';
import { Conversation } from '../components/Conversation';
import { TaskBoard } from './TaskBoard';
import { MemoryPanel } from './MemoryPanel';
import { EmployeesPanel } from './EmployeesPanel';
import { ExtensionsPanel } from './ExtensionsPanel';
import { ToolsPanel } from './ToolsPanel';
import { SkillsPanel } from './SkillsPanel';
import { ModelsPanel } from './ModelsPanel';
import { IdePanel } from './IdePanel';
import { DocumentsPanel } from './DocumentsPanel';
import { VoicePanel } from './VoicePanel';
import { UndoPanel } from './UndoPanel';
import { SettingsPanel } from './SettingsPanel';

export function WorkspaceSwitch() {
  const { view } = useWorkbench();
  switch (view) {
    case 'chat': return <Conversation />;
    case 'tasks': return <TaskBoard />;
    case 'memory': return <MemoryPanel />;
    case 'employees': return <EmployeesPanel />;
    case 'extensions': return <ExtensionsPanel />;
    case 'tools': return <ToolsPanel />;
    case 'skills': return <SkillsPanel />;
    case 'models': return <ModelsPanel />;
    case 'ide': return <IdePanel />;
    case 'documents': return <DocumentsPanel />;
    case 'voice': return <VoicePanel />;
    case 'undo': return <UndoPanel />;
    case 'settings': return <SettingsPanel />;
  }
}

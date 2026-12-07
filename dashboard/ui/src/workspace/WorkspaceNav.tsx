import { useState } from 'react';
import { CaretDown, House, Screencast, Sparkle, Stack } from '@phosphor-icons/react';
import { AppBadge } from '../automation/AppBadge';
import type { CatalogGame } from '../automation/catalog';

export const workspacePages = [
  { id: 'home', name: '主页', icon: House },
  { id: 'chat', name: 'AI 操作', icon: Sparkle },
  { id: 'mirror', name: '远程镜像', icon: Screencast },
] as const;

export type WorkspacePage = typeof workspacePages[number]['id'];

type Props = {
  games: CatalogGame[];
  gameId?: string;
  page: WorkspacePage | null;
  onPage: (page: WorkspacePage) => void;
  onApp: (gameId: string) => void;
};

export function WorkspaceNav(props: Props) {
  const { games, gameId } = props;
  const [expanded, setExpanded] = useState(true);
  return <aside className="workspace-nav" id="workspace-nav" aria-label="工作区导航">
    <nav className="nav-group" aria-label="主导航">
      {workspacePages.map(({ id, name, icon: Icon }) => <button key={id} title={name} aria-label={name}
        aria-current={props.page === id ? 'page' : undefined} onClick={() => props.onPage(id)}>
        <Icon/><span>{name}</span>
      </button>)}
    </nav>
    <nav className="nav-group app-list" aria-label="应用自动化">
      <button className="app-list-toggle" title="应用自动化" aria-label="应用自动化" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
        <Stack/><span>应用自动化</span><CaretDown size={14} className="nav-caret"/>
      </button>
      {expanded && <div className="app-options">
        {games.map(game => <button key={game.id} className="app-option" aria-label={game.name} title={game.name}
          aria-current={game.id === gameId ? 'true' : undefined} onClick={() => props.onApp(game.id)}>
          <AppBadge gameId={game.id}/><span>{game.name}</span>
        </button>)}
        {!games.length && <p className="nav-empty">暂无应用</p>}
      </div>}
    </nav>
  </aside>;
}

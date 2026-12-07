import { GameController } from '@phosphor-icons/react';
import { appPresentations } from './apps';

export function AppBadge({ gameId }: { gameId: string }) {
  const icon = appPresentations.get(gameId)?.icon;
  if (icon) {
    return <img className="app-badge" src={icon} alt="" />;
  }
  return <span className="app-badge" aria-hidden="true">
    <GameController size="65%" />
  </span>;
}

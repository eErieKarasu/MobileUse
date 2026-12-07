// Page switches share the current game configuration, but a chat turn belongs only to its review link.
export function taskScope(hash: string) {
  if (!hash.startsWith('?')) return hash;
  const params = new URLSearchParams(hash.slice(1));
  params.delete('view');
  params.delete('turn');
  params.delete('serial');
  return params.size ? '?' + params : '';
}

export function workspaceView(hash: string) {
  if (!hash) return 'home';
  if (!hash.startsWith('?')) return null;
  const params = new URLSearchParams(hash.slice(1));
  const view = params.get('view');
  if (view === 'home' || view === 'chat' || view === 'mirror') return view;
  return ['app', 'run', 'task', 'launch'].some(key => params.has(key)) ? null : 'home';
}

export function resumeGame(hash: string, gameId: string) {
  const scope = taskScope(hash);
  const params = new URLSearchParams(scope);
  params.set('app', gameId);
  return '?' + params;
}

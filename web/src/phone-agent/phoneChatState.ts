import type { ChatTarget } from './chatTarget';

export type StepPreview = { key: string; point: [number, number] | null };

export type ChatExecutionStep = {
  number: number;
  action: string;
  title: string;
  status: 'reviewing' | 'executing' | 'executed' | 'verifying' | 'skipped' | 'blocked'
    | 'verified' | 'unverified' | 'interrupted' | 'failed';
  operation?: string;
  result_source?: 'native' | 'visual';
  observation?: string;
  expected?: string;
  review?: string;
  evidence?: string;
  attempts?: { reason: string; elapsed_ms: number; slot?: string }[];
  receipt?: string;
  receipts?: string[];
  query_span?: [number, number];
  search_input?: 'typed' | 'existing';
  target_resolution?: 'unknown' | 'confirmed';
  preview?: StepPreview;
  receipt_previews?: Record<number, StepPreview>;
  effect?: 'matched' | 'mismatch' | 'unclear';
};

export type PhoneMode = 'standard' | 'live';

export type ChatExecution = {
  live?: { frames: number; decisions: number; transport?: 'chat' | 'realtime' };
  id: string;
  goal: string;
  status: 'running' | 'stopping' | 'completed' | 'stopped' | 'failed';
  phases?: { number: number; slot: string; label: string; at_ms: number }[];
  elapsed_ms?: number | null;
  started_at: number;
  updated_at: number;
  result: string;
  steps: ChatExecutionStep[];
};

export type ChatSnapshot = {
  revision: number;
  turn_id: string | null;
  cancelled_turn_id?: string;
  status: 'idle' | 'running' | 'stopping' | 'completed' | 'stopped' | 'failed';
  messages: { role: 'user' | 'assistant'; text: string }[];
  message_turn_ids?: string[];
  target?: ChatTarget | null;
  execution?: ChatExecution | null;
  executions?: ChatExecution[];
};

export type ChatState = { snapshot: ChatSnapshot | null; pendingId: string | null };

export function goalVerification(execution: ChatExecution): 'verified' | 'pending' | null {
  const last = execution.steps.at(-1);
  if (!last) return null;
  if (execution.status === 'completed' && last.status === 'verified') return 'verified';
  if (execution.status !== 'running' || last.status === 'verifying' || last.status === 'verified') return null;
  const checksGoalInPlace = ['finish', 'home', 'recents', 'launch_app', 'search'].includes(last.action);
  if (!checksGoalInPlace || last.status === 'skipped') return 'pending';
  return null;
}

export function acceptChatSnapshot(current: ChatState, receipt: ChatSnapshot): ChatState {
  const pendingId = current.pendingId === receipt.turn_id || current.pendingId === receipt.cancelled_turn_id
    ? null : current.pendingId;
  let snapshot = current.snapshot;
  if (!snapshot || receipt.revision > snapshot.revision
      || (receipt.revision === snapshot.revision && receipt.executions?.length)) {
    // POST receipts and incremental polls omit unchanged past turns.
    const visible = new Set(receipt.message_turn_ids);
    const history = new Map<string, ChatExecution>();
    for (const record of [...(snapshot?.executions ?? []), snapshot?.execution, ...(receipt.executions ?? [])]) {
      if (record && record.id !== receipt.execution?.id && visible.has(record.id)) history.set(record.id, record);
    }
    snapshot = history.size || receipt.executions ? { ...receipt, executions: [...history.values()] } : receipt;
  }
  return pendingId === current.pendingId && snapshot === current.snapshot ? current : { pendingId, snapshot };
}

type ChatTurn = { id: string; goal: string; replies: string[]; execution: ChatExecution | null };

export function chatTurns(snapshot: ChatSnapshot | null, selectedTurn: string | null): ChatTurn[] {
  if (!snapshot) return [];
  const records = new Map(snapshot.executions?.map(record => [record.id, record]));
  if (snapshot.execution) records.set(snapshot.execution.id, snapshot.execution);
  const turns = new Map<string, ChatTurn>();
  function add(id: string) {
    const existing = turns.get(id);
    if (existing) return existing;
    const execution = records.get(id) ?? null;
    const turn: ChatTurn = { id, goal: execution?.goal ?? '', replies: [], execution };
    turns.set(id, turn);
    return turn;
  }
  // Older message-only snapshots have no ids. Only the latest matching user
  // instruction can be paired with the current execution in that case.
  const lastUser = !snapshot.message_turn_ids ? snapshot.messages.map(message => message.role).lastIndexOf('user') : -1;
  let fallbackId = 'message-initial';
  snapshot.messages.forEach((message, index) => {
    if (message.role === 'user') {
      const current = snapshot.execution;
      fallbackId = index === lastUser && current?.id === snapshot.turn_id && current?.goal === message.text
        ? current.id : 'message-' + index;
    }
    const id = snapshot.message_turn_ids?.[index] ?? fallbackId;
    if (selectedTurn && id !== selectedTurn) return;
    const turn = add(id);
    if (message.role === 'user') turn.goal = message.text;
    else turn.replies.push(message.text);
  });
  if (snapshot.execution && (!selectedTurn || snapshot.execution.id === selectedTurn)) add(snapshot.execution.id);
  for (const turn of turns.values()) {
    // The terminal reply is also stored as the execution result. Render it once, after its steps.
    if (turn.execution?.result && turn.replies.at(-1) === turn.execution.result) turn.replies.pop();
  }
  return [...turns.values()];
}

export function chatStopRequest({ pendingId, snapshot }: ChatState, turn: string | null = null) {
  // Cancel this tab's own submission even if another tab's running turn is visible.
  if (pendingId) return !turn || turn === pendingId ? { turn_id: pendingId, pending: true } : null;
  if (snapshot?.status === 'running' && snapshot.turn_id && (!turn || turn === snapshot.turn_id)) {
    return { turn_id: snapshot.turn_id };
  }
  return null;
}

import type { ChatExecution, ChatExecutionStep } from './phoneChatState';

export type TimelineRow = Pick<ChatExecutionStep, 'action' | 'title' | 'status' | 'effect' | 'preview'
  | 'observation' | 'expected' | 'review' | 'evidence' | 'receipt' | 'attempts'> & {
  slot?: string;
  elapsedMs?: number;
  breakdown?: Record<string, number>;
};

const inputLabels = new Set(['输入搜索词', '全选并粘贴搜索词']);
const submitLabels = new Set(['点击搜索按钮', '使用键盘搜索']);
export function showResult(execution: ChatExecution) {
  return !!execution.result && execution.status !== 'running' && execution.status !== 'stopping';
}

function searchRows(step: ChatExecutionStep, goal: string, live: boolean): TimelineRow[] {
  // Python reports code point offsets, not JavaScript UTF-16 offsets.
  const [start, end] = step.query_span ?? [0, 0];
  const letters = Array.from(goal).slice(start, end);
  const query = letters.length > 48 ? letters.slice(0, 47).join('') + '…' : letters.join('');
  const term = query ? '「' + query + '」' : '搜索词';
  const receipts = step.receipts ?? [];
  const submitIndex = receipts.findIndex(label => submitLabels.has(label));
  const submitted = submitIndex !== -1;
  const typed = receipts.some(label => inputLabels.has(label));
  const checked = !!step.search_input || submitted;
  const operation = step.operation ?? step.observation ?? '';
  const inputEvidence = '已从同一搜索框读回' + term + '，与指令一致。';
  const verified = step.status === 'verified';
  const rows: TimelineRow[] = [];
  function receipt(title: string, confirmed: boolean, index: number, slot: string, evidence: string) {
    rows.push({ action: 'search', title, slot, evidence, status: confirmed ? 'verified' : 'executed',
      preview: step.receipt_previews?.[index] });
  }
  for (const [index, label] of receipts.entries()) {
    if (index === submitIndex) continue;
    if (inputLabels.has(label)) receipt('输入' + term, checked, index, 'input',
      checked ? inputEvidence : '输入操作已发送，尚未确认搜索框中的正文。');
    else receipt(label, checked, index, 'receipt:' + index, '设备已接收操作。');
  }
  if (step.search_input === 'existing') {
    rows.push({ action: 'search', slot: 'input', evidence: inputEvidence, title: '核对已有搜索词' + (query ? '「' + query + '」' : ''), status: 'verified' });
  }
  if (submitted) {
    const keyboard = receipts[submitIndex] === '使用键盘搜索';
    receipt(keyboard ? '用键盘提交搜索' : '点击搜索', verified, submitIndex, 'submit',
      keyboard ? '设备已接收键盘搜索指令。' : '设备已接收搜索按钮点击。');
  }

  const checkingResult = submitted || !!step.result_source;
  const current = (title: string, status = step.status) => rows.push({
    title, action: 'search', status, effect: step.effect, preview: step.preview,
    slot: checkingResult || verified ? 'result' : checked ? 'submit' : typed ? 'readback' : 'input',
    expected: step.expected,
    evidence: verified && query
      ? step.evidence?.replace(/(搜索词|关键词)\s*[「“"](?:…|\.{3})[」”"]/gu, (_, name) => name + term)
      : step.evidence === '设备已接收操作。' ? undefined : step.evidence,
  });
  if (verified) {
    current(step.evidence === '已在目标应用确认原词和空结果页。' ? '搜索结果为空' : '已确认搜索结果页');
  } else if (live && ['reviewing', 'executing', 'executed', 'verifying'].includes(step.status)) {
    if (checkingResult) current(step.result_source === 'visual' ? '正在核对结果页画面…' : '正在等待搜索结果…', 'verifying');
    else if (checked) current('正在提交搜索…', 'executing');
    else if (typed) current('正在核对搜索词…', 'verifying');
    else if (step.status === 'executing' && inputLabels.has(operation)) current('正在输入' + term + '…');
    else if (step.status === 'executing' && operation === '打开搜索入口') current('正在打开搜索页…');
    else if (step.status === 'executing' && operation === '聚焦搜索框') current('正在点击搜索框…');
    else if (step.status === 'executing' && operation === '清除搜索框中的旧搜索词') current('正在清空搜索框…');
    else current(step.target_resolution === 'unknown' ? '正在重新确认搜索框…' : '正在查找搜索框…', 'reviewing');
  } else if (step.status !== 'executed' || !rows.length) {
    if (checkingResult) current('核对搜索结果');
    else if (checked) current('提交搜索');
    else if (typed) current('核对搜索词');
    else if (inputLabels.has(operation)) current('输入' + term);
    else current('查找搜索框');
  }
  if (rows.length) {
    rows[0].review = step.review;
    if (step.observation && step.observation !== operation && step.status !== 'verified') {
      rows[rows.length - 1].observation = step.observation;
    }
  }
  for (const attempt of step.attempts ?? []) {
    const row = rows.find(item => item.slot === (attempt.slot ?? 'input')) ?? rows[0];
    if (row) (row.attempts ??= []).push(attempt);
  }
  return rows;
}

export function elapsedMs(execution: ChatExecution, now: number) {
  if (execution.elapsed_ms != null) return execution.elapsed_ms;
  const active = execution.status === 'running' || execution.status === 'stopping';
  return Math.max(0, Math.round((active ? now : execution.updated_at * 1000) - execution.started_at * 1000));
}

export function duration(ms: number) {
  if (ms < 1000) return ms + ' 毫秒';
  return Number((ms / 1000).toFixed(2)) + ' 秒';
}

export function timelineRows(execution: ChatExecution, now = Date.now()): TimelineRow[] {
  const byStep = new Map<number, TimelineRow[]>();
  for (const step of execution.steps) {
    const live = execution.status === 'running' && step === execution.steps.at(-1);
    if (step.action === 'search') {
      byStep.set(step.number, searchRows(step, execution.goal, live));
      continue;
    }
    const row = { ...step, title: step.title.replace(/^(点击|滑动) · /, '$1') };
    const rows: TimelineRow[] = [row];
    if (live && step.status === 'executed' && !step.effect && step.action !== 'wait') {
      rows.push({ title: '正在确认操作结果…', action: 'observe', status: 'verifying' });
    }
    byStep.set(step.number, rows);
  }

  // These intervals partition the turn. Individual diagnostic probes can overlap
  // them and must never be added to the elapsed time.
  const phases = execution.phases ?? [];
  const total = elapsedMs(execution, now);
  phases.forEach((phase, index) => {
    const rows = byStep.get(phase.number);
    if (!rows?.length) return;
    const row = rows.find(item => item.slot === phase.slot) ?? rows[0];
    const ms = Math.max(0, (phases[index + 1]?.at_ms ?? total) - phase.at_ms);
    const breakdown = row.breakdown ??= {};
    breakdown[phase.label] = (breakdown[phase.label] ?? 0) + ms;
    row.elapsedMs = (row.elapsedMs ?? 0) + ms;
  });
  return Array.from(byStep.values()).flat();
}

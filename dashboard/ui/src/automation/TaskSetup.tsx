import { useRef, useState, type KeyboardEvent, type PointerEvent } from 'react';
import { DotsSixVertical, Play } from '@phosphor-icons/react';
import { AppBadge } from './AppBadge';
import type { CatalogGame, CatalogTask } from './catalog';
import type { LaunchTask } from './useTaskLaunch';
import './task-setup.css';

type Props = {
  game: CatalogGame;
  tasks: CatalogTask[];
  selected: string[];
  onSelect: (ids: string[]) => void;
  onReorder: (order: string[]) => void;
  onStart: () => void;
  busyLabel: string;
  deviceReady: boolean;
  launchError: string;
  progress?: LaunchTask[];
};

const statusLabels: Record<LaunchTask['status'], string> = {
  pending: '等待执行', running: '执行中', completed: '已完成', failed: '失败', skipped: '已跳过',
};

export function TaskSetup({ game, tasks, selected, onSelect, onReorder, onStart, busyLabel, deviceReady, launchError, progress }: Props) {
  const list = useRef<HTMLOListElement>(null);
  const [drag, setDrag] = useState<{ key: string; pointer: number; target: number } | null>(null);
  const source = drag ? tasks.findIndex(task => task.key === drag.key) : -1;

  function move(from: number, to: number) {
    if (busyLabel || from < 0 || to < 0 || to >= tasks.length || from === to) return;
    const keys = tasks.map(task => task.key);
    const [moved] = keys.splice(from, 1);
    keys.splice(to, 0, moved);
    onReorder(keys);
  }
  function dropIndex(event: PointerEvent<HTMLButtonElement>) {
    if (!list.current) return -1;
    const { left, right, top, bottom } = list.current.getBoundingClientRect();
    if (event.clientX < left || event.clientX > right || event.clientY < top || event.clientY > bottom) return -1;
    for (const [index, row] of Array.from(list.current.children).entries()) {
      const bounds = row.getBoundingClientRect();
      // Dropping in a gap inserts between the adjacent rows in either direction.
      if (event.clientY < bounds.top) return index > source ? index - 1 : index;
      if (event.clientY <= bounds.bottom) return index;
    }
    return -1;
  }
  function beginDrag(event: PointerEvent<HTMLButtonElement>, index: number) {
    if (!event.isPrimary || event.button !== 0) return;
    event.currentTarget.setPointerCapture(event.pointerId);
    setDrag({ key: tasks[index].key, pointer: event.pointerId, target: index });
  }
  function updateDrag(event: PointerEvent<HTMLButtonElement>) {
    if (!drag || drag.pointer !== event.pointerId) return;
    const target = dropIndex(event);
    if (target !== drag.target) setDrag({ ...drag, target });
  }
  function endDrag(event: PointerEvent<HTMLButtonElement>) {
    if (!drag || drag.pointer !== event.pointerId) return;
    move(source, dropIndex(event));
    setDrag(null);
  }
  function moveByKey(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    if (event.key === 'Escape') setDrag(null);
    if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') return;
    event.preventDefault();
    const handle = event.currentTarget;
    move(index, index + (event.key === 'ArrowUp' ? -1 : 1));
    requestAnimationFrame(() => handle.focus());
  }
  function toggle(id: string, checked: boolean) {
    onSelect(tasks.filter(task => task.key === id ? checked : selected.includes(task.key)).map(task => task.key));
  }
  return <section className="task-setup ui-card" aria-label="任务配置">
    <div className="setup-heading"><AppBadge gameId={game.id}/><h2>{game.name}</h2></div>
    {tasks.length > 0 ? <>
      <fieldset className="task-checklist" disabled={!!busyLabel}>
        <legend>任务清单 <span className="task-selection-count">已选 {selected.length} / {tasks.length}</span></legend>
        <ol ref={list}>
          {tasks.map((task, index) => {
            const status = progress?.find(item => item.id === task.key)?.status;
            const drop = drag?.target === index && source !== index ? (index < source ? 'before' : 'after') : undefined;
            return <li className="task-choice" key={task.key} data-dragging={source === index || undefined} data-drop={drop}>
              <label className="task-choice-label">
                <input type="checkbox" checked={selected.includes(task.key)} aria-label={task.title}
                  onChange={event => toggle(task.key, event.currentTarget.checked)} />
                <span className="task-choice-copy"><strong>{task.title}</strong><small>{task.description}</small></span>
                {status && <span className="task-choice-status" data-status={status}>{statusLabels[status]}</span>}
              </label>
              <button type="button" className="task-grip" disabled={tasks.length < 2 || !!busyLabel}
                aria-label={`移动「${task.title}」，第 ${index + 1} 项，共 ${tasks.length} 项`}
                aria-keyshortcuts="ArrowUp ArrowDown" title="拖动调整执行顺序，也可使用上下方向键"
                onPointerDown={event => beginDrag(event, index)} onPointerMove={updateDrag} onPointerUp={endDrag}
                onLostPointerCapture={() => setDrag(null)} onKeyDown={event => moveByKey(event, index)}>
                <DotsSixVertical size={20} weight="bold" aria-hidden="true"/>
              </button>
            </li>;
          })}
        </ol>
      </fieldset>
      <div className="setup-action">
        {launchError && <p role="alert" className="launch-error">{launchError}</p>}
        <button type="button" className="setup-primary ui-button ui-primary" disabled={!!busyLabel || selected.length === 0 || !deviceReady} onClick={onStart}>
          <Play size={18} weight="fill" aria-hidden="true"/>{busyLabel || (deviceReady ? '开始执行' : '等待设备连接')}
        </button>
      </div>
    </> : <p>{game.tasks[0]?.description || '暂无可执行的任务'}</p>}
  </section>;
}

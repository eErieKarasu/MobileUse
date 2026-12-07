import { useLayoutEffect, useRef } from 'react';
import { Cursor } from '@phosphor-icons/react';
import type { MirrorFrame } from '../remote-mirror/RemoteMirror';
import { matchesChatTarget, type ChatTarget } from './chatTarget';

export function ChatTargetOverlay({ target, frame }: { target: ChatTarget; frame: MirrorFrame }) {
  const marker = useRef<HTMLDivElement>(null);
  const { canvas, onDraw, serial } = frame;
  useLayoutEffect(() => {
    const element = marker.current;
    const surface = canvas.current;
    if (!element || !surface) return;
    // A still device may stop sending frames. Expire the indicator in either case.
    const refresh = () => { element.hidden = !matchesChatTarget(target, surface, serial); };
    refresh();
    onDraw.current = refresh;
    const expiry = window.setTimeout(() => {
      element.hidden = true;
      onDraw.current = null;
    }, Math.max(0, target.expires_at - Date.now()));
    return () => {
      window.clearTimeout(expiry);
      element.hidden = true;
      onDraw.current = null;
    };
  }, [canvas, onDraw, serial, target]);

  return <div className="ai-mirror-target" hidden ref={marker} aria-hidden="true">
    <svg className="ai-target-box" viewBox={`0 0 ${target.width} ${target.height}`} preserveAspectRatio="none">
      {target.bounds && <rect x={target.bounds[0]} y={target.bounds[1]}
        width={target.bounds[2] - target.bounds[0]} height={target.bounds[3] - target.bounds[1]} rx="8"/>}
    </svg>
    <Cursor className="ai-target-cursor" weight="fill" size={23} style={{
      left: (100 * target.x / target.width) + '%', top: (100 * target.y / target.height) + '%',
    }}/>
  </div>;
}

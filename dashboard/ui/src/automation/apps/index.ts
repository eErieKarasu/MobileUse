import type { Progress } from '../progress';
import type { Run } from '../types';
import { brownDust2 } from './browndust2/presentation.ts';

type AppPresentation = {
  name: string;
  icon?: string;
  tasks?: ReadonlyMap<string, { title?: string; description: string }>;
  progress?: (run: Run, activity: Pick<Progress, 'detail' | 'waitSince'>) => Progress | null;
};

export const appPresentations = new Map<string, AppPresentation>([[brownDust2.id, brownDust2]]);

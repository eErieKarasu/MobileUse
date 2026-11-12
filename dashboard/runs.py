"""Project committed JSONL records into a bounded, public presentation model."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re


class RunNotFound(ValueError):
    pass


def stamp(value):
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return 0


def public_decision(value):
    return {key:value[key] for key in ('move','reason','observation','target','target_bounds','confidence',
            'risks','completion_evidence','expected_effect','operation','cost','previous_effect') if key in value}


def public_guard(value):
    return {key:value[key] for key in ('allow','screen_safe','target_safe','reason','risks','resource',
        'same_page','target_unchanged','background_only_change','completion_verified','within_goal',
        'operation','cost','previous_effect','coverage','remaining_free_draws') if key in value}


class RunRepository:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.cache = {}

    def discover(self):
        paths = {}
        for file in self.root.glob('*/*/*/actions.jsonl'):
            resolved = file.resolve()
            if not resolved.is_relative_to(self.root) or not resolved.is_file():
                continue
            relative = file.parent.relative_to(self.root).as_posix()
            paths[hashlib.sha256(relative.encode()).hexdigest()[:20]] = file.parent
        return paths

    def path(self, run_id):
        if not re.fullmatch(r'[a-f0-9]{20}',run_id):
            raise RunNotFound('运行记录不存在')
        path = self.discover().get(run_id)
        if path is None:
            raise RunNotFound('运行记录不存在')
        return path

    def records(self, path):
        file = path/'actions.jsonl'
        # Read only this known log file, never arbitrary paths or unfinished JSON lines.
        with file.open('rb') as source:
            data = source.read(64*1024*1024)
        rows, damaged = [], 0
        for line in data.splitlines(keepends=True):
            if not line.endswith(b'\n'):
                continue
            try:
                row = json.loads(line)
                if isinstance(row,dict) and isinstance(row.get('event'),str):
                    rows.append(row)
            except (ValueError,UnicodeDecodeError):
                damaged += 1
        return rows,damaged

    def snapshot(self, run_id):
        path = self.path(run_id)
        file = path/'actions.jsonl'
        stat = file.stat()
        cache_key = (stat.st_mtime_ns,stat.st_size)
        cached = self.cache.get(run_id)
        if cached and cached[0] == cache_key:
            result = dict(cached[1])
        else:
            rows,damaged = self.records(path)
            result = self.project(run_id,path,rows,damaged)
            self.cache[run_id] = (cache_key,result)
        # A process crash must not look like an active agent forever.
        if result['status']=='running' and datetime.now(timezone.utc).timestamp()-stamp(result['updated_at'])>180:
            result = {**result,'status':'unconfirmed','phase':'运行状态未确认'}
        return result

    def project(self, run_id, path, rows, damaged):
        first = next((r for r in rows if r['event']=='task_start'),{})
        last = next((r for r in reversed(rows) if r['event']=='task_end'),None)
        steps = {}
        plan,progress,screenshot = None,{},None
        phase = '等待记录'
        phases = {'planner':'规划中','locator':'定位中','guard':'独立审查中','final_guard':'执行前复核中'}
        feed = []
        for index,row in enumerate(rows):
            kind = row['event']
            number = row.get('step')
            step = steps.setdefault(number,dict(number=number,decision=None,intent=None,guard=None,final_guard=None,
                grounding=None,target_reviews=[],screenshots=[],events=[],dispatch=None,effect=None,
                proposal_source=None,workflow_node=None)) if isinstance(number,int) else None
            if kind == 'screenshot':
                screenshot = row.get('screenshot',screenshot)
            if kind in {'decision','guard','target_intent'}:
                screenshot = row.get('screenshot',screenshot)
            if step and row.get('screenshot') and re.fullmatch(r'step_\d{3}(?:_[a-z]+)?\.png',row['screenshot']):
                if row['screenshot'] not in step['screenshots']:
                    step['screenshots'].append(row['screenshot'])
            if kind == 'target_intent' and step:
                step['intent'] = public_decision(row['intent'])
            elif kind == 'decision' and step:
                step['decision'] = public_decision(row['decision'])
                if row.get('proposal_source') in ('workflow', 'model'):
                    step['proposal_source'] = row['proposal_source']
            elif kind == 'workflow_observation' and step:
                if isinstance(row.get('node'), str):
                    step['workflow_node'] = row['node']
                if first.get('planning_mode') in ('hybrid', 'workflow'):
                    step['proposal_source'] = 'workflow'
                    phase = '本地流程观察'
            elif kind in {'guard','final_guard'} and step:
                step[kind] = public_guard(row['verdict'])
                if row['verdict'].get('previous_effect',{}).get('outcome') not in {None,'none'}:
                    effect = row['verdict']['previous_effect']
                    for prior in reversed(list(steps.values())):
                        if (prior.get('dispatch') or {}).get('id') == effect.get('action_id'):
                            prior['effect'] = effect
                            break
            elif kind == 'effect_observed':
                effect = row['assessment']
                for prior in reversed(list(steps.values())):
                    if (prior.get('dispatch') or {}).get('id') == effect.get('action_id'):
                        prior['effect'] = effect
                        break
            elif kind == 'target_grounded' and step:
                step['grounding'] = {'target':row['target'],'text_status':row.get('text_status')}
            elif kind == 'target_review' and step:
                step['target_reviews'].append({k:row[k] for k in ('phase','matched','reason','target_location') if k in row})
            elif kind in {'autonomous_plan','autonomous_progress'} or (kind == 'task_end' and row.get('autonomy')):
                state = row['autonomy'] if kind == 'task_end' else row
                plan = state.get('plan',plan)
                progress = {k:state[k] for k in ('attempted','observed','spent','verified_subgoals','checked_scopes',
                    'free_draws_attempted','free_draws_observed') if k in state}
            elif kind == 'action_requested' and step:
                record = row.get('autonomous_action') or {}
                step['dispatch'] = {'id':record.get('id'),'action':row['action'],'status':'requested'}
                phase = '正在执行'
            elif kind == 'action_result' and step:
                step['dispatch'] = {**(step['dispatch'] or {}),'status':row.get('outcome','unknown')}
                phase = '观察执行效果'
            elif kind == 'api_start':
                phase = phases.get(row.get('phase'),'处理中')
            elif kind == 'replan':
                phase = '重新规划'
            elif kind == 'workflow_handoff':
                phase = '交给模型观察'
            elif kind == 'workflow_receipt_wait':
                phase = '等待本地回执'
            if kind in {'api_start','api_reply','api_error','replan','candidate_rejected','target_rejected',
                        'target_review','action_requested','action_result','state_resync','task_end',
                        'review_required','effect_observed','screen_recheck','workflow_handoff','workflow_receipt_wait'}:
                item = {k:row[k] for k in ('timestamp','event','step','phase','reason','status','latency_ms','count','matched') if k in row}
                if kind == 'candidate_rejected':
                    item['reason'] = row.get('feedback',{}).get('reason','候选未执行')
                # Provider raw text and hidden reasoning fields never enter this API.
                feed.append(item)
                if step:
                    step['events'].append(item)
        status = last.get('status','stopped') if last else 'running'
        if last:
            phase = {'completed':'任务已完成','stopped':'已停止','interrupted':'已中止','error':'运行异常','dry_run':'审查预演结束'}.get(status,status)
        reason = (last or {}).get('reason','')
        annotation = path/'acceptance-summary.json'
        if status=='interrupted' and annotation.resolve().is_relative_to(self.root) and annotation.is_file():
            try:
                value = json.loads(annotation.read_text())
                if value.get('interruption_actor')=='acceptance_supervisor':
                    reason = '验收监督者中止；原始日志文案：' + reason
            except (OSError,ValueError):
                pass
        verified = set(progress.get('verified_subgoals',{}))
        subgoals = []
        if plan:
            subgoals = [{**g,'state':'verified' if g['id'] in verified else
                         ('active' if g['id']==plan['active_subgoal'] else 'pending')} for g in plan['subgoals']]
        return dict(id=run_id,game=path.parent.name,task_id=first.get('task_id',''),
            goal=first.get('goal',''),status=status,phase=phase,reason=reason,
            started_at=first.get('timestamp'),updated_at=rows[-1].get('timestamp') if rows else None,
            planning_mode=first.get('planning_mode','coordinate_contract'),
            latest_step=max(steps,default=0),screenshot=screenshot,
            steps=list(steps.values()),subgoals=subgoals,progress=progress,
            stats=dict(api_calls=sum(r['event']=='api_start' for r in rows),
                       executed_actions=sum(r['event']=='action_result' and r.get('success') is True for r in rows),
                       replans=sum(r['event']=='replan' for r in rows),elapsed_seconds=(last or {}).get('elapsed_seconds')),
            events=feed[-200:],event_count=len(rows),damaged_lines=damaged,
            limits=first.get('limits',{}),skill=(first.get('skill') or {}).get('name'))

    def list(self):
        result = []
        for run_id,path in self.discover().items():
            try:
                value = self.snapshot(run_id)
            except (OSError,ValueError,KeyError,TypeError):
                continue
            result.append({k:value[k] for k in ('id','game','task_id','goal','status','phase','started_at','updated_at','latest_step')})
        return sorted(result,key=lambda r:stamp(r['started_at']),reverse=True)[:100]

    def image(self, run_id, filename):
        path = self.path(run_id)
        if not re.fullmatch(r'step_\d{3}(?:_[a-z]+)?\.png',filename):
            raise RunNotFound('截图不存在')
        target = (path/filename).resolve()
        if not target.is_relative_to(path.resolve()) or not target.is_file():
            raise RunNotFound('截图不存在')
        return target

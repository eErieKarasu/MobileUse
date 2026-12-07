"""Project committed JSONL records into a bounded, public presentation model."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re

from app_automation.apps import registered_app

class RunNotFound(ValueError):
    pass


# RunLog uses three-digit steps, named captures and optional numbered retakes.
SCREENSHOT_NAME = re.compile(r'step_[0-9]{3}(?:_[a-z]+|_receipt_navigation_verified)?(?:_retry_[1-9][0-9]*)?\.png')


def screenshot_name(value):
    return value if isinstance(value, str) and SCREENSHOT_NAME.fullmatch(value) else None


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


def local_workflow_effect(previous, current):
    """Link a fixed workflow's recorded transition to its dispatched target."""
    effect = current.get('effect')
    if not isinstance(effect, dict) or current['step'] <= previous['step'] or current.get('id') != previous['id']:
        return None
    before, after = previous['observation'], current['observation']
    frame = after.get('frame')
    fingerprint = frame.get('fingerprint') if isinstance(frame, dict) else None
    scene = after.get('scene_id') if after.get('scene_status') == 'known' else 'unknown'
    if (not isinstance(fingerprint, str) or not fingerprint or effect.get('screenshot_fingerprint') != fingerprint
            or effect.get('action') != (previous.get('planned_target') or previous['node'])
            or effect.get('before') != before.get('scene_id') or effect.get('after') != scene):
        return None
    descriptions = {'transition_verified': ('observed', '已确认预期页面'),
                    'no_effect': ('no_effect', '尚未看到预期变化'),
                    'unexpected': ('unexpected', '未能确认预期页面')}
    status = effect.get('status')
    if isinstance(status, str) and status in descriptions:
        outcome, detail = descriptions[status]
        return dict(action_id=None, outcome=outcome, evidence=f"第 {current['step']} 轮截图{detail}",
                    subgoal_complete=False)
    return None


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
        return self._snapshot_at(run_id, self.path(run_id))

    def _snapshot_at(self, run_id, path):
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
        seen_images = set()
        screenshot_times = {}
        phase = '等待记录'
        phases = {'planner':'规划中','locator':'定位中','guard':'独立审查中','final_guard':'执行前复核中'}
        feed = []
        previous_page = None
        pending_retakes = {}
        receipt_wait_starts = {}
        launch_wait_start = None
        local_candidate = pending_local_input = None
        for index,row in enumerate(rows):
            kind = row['event']
            number = row.get('step')
            page_change = False
            effect = None
            step = steps.setdefault(number,dict(number=number,decision=None,intent=None,guard=None,final_guard=None,
                grounding=None,target_reviews=[],screenshots=[],events=[],dispatch=None,effect=None,
                proposal_source=None,workflow_node=None,subgoal_id=None)) if isinstance(number,int) and number > 0 else None
            filename = screenshot_name(row.get('last_screenshot' if kind == 'task_end' else 'screenshot'))
            if filename:
                # Decisions, reviews and the stop event can refer back to an older frame.
                if kind == 'screenshot' or filename not in seen_images:
                    screenshot = filename
                seen_images.add(filename)
                if kind in {'screenshot', 'launch_foreground', 'workflow_observation_recheck'} and row.get('timestamp'):
                    screenshot_times.setdefault(filename, row['timestamp'])
                if step and filename not in step['screenshots']:
                    step['screenshots'].append(filename)
                if step and kind == 'screenshot' and (number, filename) in pending_retakes:
                    pending_retakes.pop((number, filename))['screenshot'] = filename
            if kind == 'target_intent' and step:
                step['intent'] = public_decision(row['intent'])
            elif kind in {'decision', 'receipt_navigation_decision'} and step and isinstance(row.get('decision'), dict):
                step['decision'] = public_decision(row['decision'])
                if kind == 'receipt_navigation_decision':
                    step['proposal_source'] = 'workflow'
                elif row.get('proposal_source') in ('workflow', 'model'):
                    step['proposal_source'] = row['proposal_source']
            elif kind == 'workflow_observation' and step:
                if isinstance(row.get('node'), str):
                    step['workflow_node'] = row['node']
                observation = row.get('observation')
                if isinstance(observation, dict):
                    if pending_local_input:
                        prior_step, prior_observation = pending_local_input
                        if prior_step['dispatch']['status'] == 'runtime_returned':
                            assessment = local_workflow_effect(prior_observation, row)
                            if assessment:
                                prior_step['effect'] = assessment
                                if assessment['outcome'] == 'observed':
                                    pending_local_input = None
                    scene = observation.get('scene_id')
                    page = (scene if isinstance(scene, str) else None, step['workflow_node'])
                    page_change = page != previous_page
                    previous_page = page
                local_candidate = row if isinstance(observation, dict) and row.get('id') and row.get('node') else None
                if first.get('planning_mode') in ('hybrid', 'workflow'):
                    step['proposal_source'] = 'workflow'
                    phase = '本地流程观察'
            elif kind in {'guard','final_guard'} and step:
                step[kind] = public_guard(row['verdict'])
                effect = row['verdict'].get('previous_effect')
            elif kind == 'effect_observed':
                effect = row.get('assessment')
            elif kind == 'target_grounded' and step:
                step['grounding'] = {'target':row['target'],'text_status':row.get('text_status')}
            elif kind == 'target_review' and step:
                step['target_reviews'].append({k:row[k] for k in ('phase','matched','reason','target_location') if k in row})
            elif kind in {'autonomous_plan','autonomous_progress'} or (kind == 'task_end' and row.get('autonomy')):
                state = row['autonomy'] if kind == 'task_end' else row
                plan = state.get('plan',plan)
                if step and plan and step['proposal_source'] != 'workflow':
                    step['subgoal_id'] = plan.get('active_subgoal')
                progress = {k:state[k] for k in ('attempted','observed','spent','verified_subgoals','checked_scopes',
                    'free_draws_attempted','free_draws_observed') if k in state}
            elif kind in {'action_requested', 'receipt_navigation_requested'} and step:
                record = row.get('autonomous_action') or {}
                # Autonomous actions have explicit IDs. A standalone fixed workflow
                # instead records its node on dispatch and its target on the next observation.
                pending_local_input = None
                if (kind == 'action_requested' and not record and first.get('planning_mode') == 'workflow'
                        and local_candidate and local_candidate['step'] == number
                        and local_candidate['node'] == row.get('workflow_node')):
                    pending_local_input = (step, local_candidate)
                local_candidate = None
                if isinstance(record.get('subgoal'), dict):
                    step['subgoal_id'] = record['subgoal'].get('id')
                step['dispatch'] = {'id':record.get('id'),'action':row.get('action'),'status':'requested'}
                phase = '正在执行'
            elif kind in {'action_result', 'receipt_navigation_result'} and step:
                # Early runs recorded success and the action without a separate outcome.
                status = row.get('outcome') or ('runtime_returned' if row.get('success') is True else 'unknown')
                dispatch = step['dispatch'] or {'id': None, 'action': row.get('action')}
                step['dispatch'] = {**dispatch, 'status': status}
                phase = '观察执行效果' if status == 'runtime_returned' else '设备输入结果未知'
            elif kind == 'api_start':
                phase = phases.get(row.get('phase'),'处理中')
            elif kind == 'replan':
                phase = '重新规划'
            elif kind == 'workflow_handoff':
                phase = '交给模型观察'
            elif kind == 'workflow_receipt_wait':
                phase = '等待本地回执'
            elif kind == 'launch_requested':
                phase = '正在启动应用'
            elif kind == 'launch_foreground':
                phase = {'waiting':'等待目标应用进入前台','ready':'已确认目标应用前台',
                         'timeout':'等待目标应用前台超时'}.get(row.get('phase'), phase)
            elif kind == 'launch_preserved_receipt':
                phase = '恢复待核验回执'
            if effect and effect.get('action_id') and effect.get('outcome') not in {None, 'none'}:
                for prior in reversed(steps.values()):
                    if (prior.get('dispatch') or {}).get('id') == effect['action_id']:
                        prior['effect'] = effect
                        break
            if page_change or kind in {'api_start','api_reply','api_error','replan','candidate_rejected','target_rejected',
                        'target_review','action_requested','action_result','state_resync','task_end',
                        'review_required','effect_observed','screen_recheck','workflow_handoff','workflow_receipt_wait','observation_wait',
                        'launch_requested','launch_foreground','launch_preserved_receipt','workflow_observation_recheck',
                        'receipt_navigation_decision','receipt_navigation_requested','receipt_navigation_result','receipt_navigation_wait'}:
                item = {k:row[k] for k in ('timestamp','event','step','phase','reason','status','latency_ms','count','matched') if k in row}
                if page_change:
                    item['scene'], item['node'] = previous_page
                    if step['screenshots']:
                        item['screenshot'] = step['screenshots'][-1]
                if kind in ('launch_foreground','workflow_observation_recheck'):
                    item['attempt'] = row.get('attempt')
                if kind == 'workflow_observation_recheck':
                    source_image = screenshot_name(row.get('source_screenshot'))
                    # Older journals requested a retake first. Only link its
                    # result when a later screenshot event records that capture.
                    if step and not row.get('status') and not filename:
                        suffix = {'observe':'','_review':'_review','_verified':'_verified'}.get(row.get('phase'))
                        attempt = row.get('attempt')
                        if suffix is not None and isinstance(attempt, int) and attempt > 0:
                            expected = f'step_{number:03d}{suffix}_retry_{attempt}.png'
                            pending_retakes[number, expected] = item
                            if step['screenshots']:
                                source_image = step['screenshots'][-1]
                    if source_image:
                        item['source_screenshot'] = source_image
                    if isinstance(row.get('scene'), str):
                        item['scene'] = row['scene']
                if kind == 'launch_foreground':
                    item['observed_packages'] = row.get('observed_packages', [])
                    if row.get('phase') == 'waiting':
                        launch_wait_start = launch_wait_start or row.get('timestamp')
                        item['wait_since'] = launch_wait_start
                    else:
                        launch_wait_start = None
                if kind == 'workflow_receipt_wait' and row.get('action_id') and row.get('timestamp'):
                    item['wait_since'] = receipt_wait_starts.setdefault(row['action_id'], row['timestamp'])
                if filename:
                    item['screenshot'] = filename
                if kind == 'candidate_rejected':
                    item['reason'] = row.get('feedback',{}).get('reason','候选未执行')
                if kind == 'receipt_navigation_decision':
                    item['reason'] = (row.get('decision') or {}).get('reason')
                if kind == 'effect_observed':
                    item['outcome'] = (row.get('assessment') or {}).get('outcome')
                if kind in {'action_result', 'receipt_navigation_result'}:
                    item['outcome'] = row.get('outcome') or ('runtime_returned' if row.get('success') is True else 'unknown')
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
        game_id = path.parent.name
        app = registered_app(game_id)
        return dict(id=run_id,game=game_id,task_id=first.get('task_id',''),
            serial=first.get('serial') if isinstance(first.get('serial'), str) else None,
            launch_id=first.get('launch_id') if isinstance(first.get('launch_id'), str) else None,
            goal=first.get('goal',''),status=status,phase=phase,reason=reason,
            started_at=first.get('timestamp'),updated_at=rows[-1].get('timestamp') if rows else None,
            planning_mode=first.get('planning_mode','coordinate_contract'),
            latest_step=max(steps,default=0),screenshot=screenshot,screenshot_times=screenshot_times,
            steps=list(steps.values()),subgoals=subgoals,progress=progress,
            batch_progress=app.batch_stages(rows) if app else None,
            stats=dict(api_calls=sum(r['event']=='api_start' for r in rows),
                       executed_actions=(last['executed_actions'] if last and 'executed_actions' in last else
                                         sum(r['event'] in {'action_result', 'receipt_navigation_result'}
                                             and r.get('success') is True for r in rows)),
                       replans=sum(r['event']=='replan' for r in rows),elapsed_seconds=(last or {}).get('elapsed_seconds')),
            events=feed[-200:],event_count=len(rows),damaged_lines=damaged,
            limits=first.get('limits',{}),skill=(first.get('skill') or {}).get('name'))

    def summaries(self, *, with_result=False):
        fields = ('id','game','task_id','goal','status','phase','started_at','updated_at','latest_step','serial')
        if with_result:
            fields += ('launch_id','reason')
        for run_id,path in self.discover().items():
            try:
                value = self._snapshot_at(run_id, path)
            except (OSError,ValueError,KeyError,TypeError):
                continue
            yield {key: value[key] for key in fields}

    def list(self):
        return sorted(self.summaries(), key=lambda r:stamp(r['started_at']), reverse=True)[:100]

    def image(self, run_id, filename):
        path = self.path(run_id)
        if not screenshot_name(filename):
            raise RunNotFound('截图不存在')
        target = (path/filename).resolve()
        if not target.is_relative_to(path.resolve()) or not target.is_file():
            raise RunNotFound('截图不存在')
        return target

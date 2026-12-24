"""Start a bound task through the CLI and correlate it with its committed journal."""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Thread
from time import time

import yaml

try:
    import fcntl
except ImportError:  # Journal browsing also works on hosts without POSIX process locks.
    fcntl = None

from app_automation.apps import registered_app
from app_automation.catalog import requested_task_ids, task_bindings
from app_automation.runs import RunRepository
from runtime.runlog import LAUNCH_ID_ENV
from core.settings import load_settings
from core.paths import PROJECT_ROOT
from core.request_ids import valid_request_id


class LaunchError(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _validate(payload):
    fields = {"request_id", "game_id", "task_id", "kind", "launch"}
    if not isinstance(payload, dict) or not valid_request_id(payload.get("request_id")):
        raise LaunchError(400, "启动请求缺少有效的请求标识")
    game_id = payload.get('game_id')
    if not isinstance(game_id, str) or not 0 < len(game_id) <= 256:
        raise LaunchError(400, '游戏或任务标识无效')
    app = registered_app(game_id)
    if 'tasks' in payload:
        choices = payload['tasks']
        if (set(payload) != {'request_id','game_id','tasks'} or app is None
                or not isinstance(choices, list) or not 1 <= len(choices) <= len(app.SELECTION_TASK_IDS)
                or not all(isinstance(key, str) and key in app.SELECTION_TASK_IDS for key in choices)
                or len(set(choices)) != len(choices)):
            raise LaunchError(400, "请选择有效的游戏任务，每项只能选择一次")
        return {**payload, 'tasks': list(choices)}
    kind = payload.get("kind")
    if kind != "task":
        if app is None:
            raise LaunchError(400, "请选择已配置的任务")
        try:
            fields.update(app.validate_goal_options(payload))
        except ValueError as exc:
            raise LaunchError(400, str(exc)) from exc
    if set(payload) != fields or type(payload["launch"]) is not bool:
        raise LaunchError(400, "任务启动参数不完整或不受支持")
    if not isinstance(payload["task_id"], str) or not 0 < len(payload["task_id"]) <= 256:
        raise LaunchError(400, "游戏或任务标识无效")
    return payload


def _arguments(payload, config):
    bindings = task_bindings()
    app = registered_app(payload['game_id'])
    args = [sys.executable, str(PROJECT_ROOT / "main.py"), "--config", str(config), "run", payload["game_id"]]
    if 'tasks' in payload:
        selected = payload['tasks']
        bound = {item['selection_id']:item for item in bindings
                 if item['game_id'] == payload['game_id'] and 'selection_id' in item}
        if any(key not in bound for key in selected):
            raise LaunchError(400, "所选任务的技能绑定不可用，请刷新任务列表")
        for index, key in enumerate(selected):
            binding = bound[key]
            if binding['kind'] == 'task':
                args.extend(['--task' if index == 0 else '--then-task', binding['task_id']])
            else:
                args.extend(app.goal_arguments(binding, followup=index > 0))
        args.append('--local-workflow')
        if selected[0] == app.STARTUP_SELECTION:
            args.append('--launch')
        return args
    match = next((item for item in bindings if
                  (item["game_id"], item["task_id"], item["kind"]) ==
                  (payload["game_id"], payload["task_id"], payload["kind"])), None)
    if not match:
        raise LaunchError(400, "任务已停用或技能绑定发生变化，请刷新任务列表")
    if match["kind"] == "task":
        args.extend(["--task", match["task_id"]])
        if app and match.get('selection_id') == app.STARTUP_SELECTION:
            args.append('--local-workflow')
    else:
        try:
            args.extend(app.goal_arguments(match, payload))
        except ValueError as exc:
            raise LaunchError(400, str(exc)) from exc
        args.append('--local-workflow')
    if payload["launch"]:
        args.append("--launch")
    return args


def _journal_start(directory):
    try:
        with (directory / "actions.jsonl").open("rb") as journal:
            line = journal.readline(1024 * 1024)
        first = json.loads(line) if line.endswith(b"\n") else None
        if isinstance(first, dict) and first.get("event") == "task_start":
            return first
    except (OSError, ValueError):
        pass
    return {}


# Publish actionable categories from known CLI diagnostics. Arbitrary stderr never enters an API response.
_DIAGNOSTICS = {
    b"Device input is in use": "设备控制权已被占用，请先断开可操作的镜像，或等待其他任务结束",
    b"adb not found": "未找到 ADB，请检查 Android Platform-Tools 和设备配置",
    b"check USB authorization": "设备连接失败，请检查 USB 调试授权",
    b"absent, offline, or unauthorized": "配置的设备离线或尚未授权 USB 调试",
    b"Connect exactly one authorized device": "请连接一台已授权 USB 调试的设备，或在配置中指定设备",
    b"Missing API key": "模型凭据尚未配置，请检查本机模型设置",
    b"Set model.name": "请在本机配置中指定视觉模型",
    b"Install RapidOCR": "当前环境缺少本地 OCR 依赖",
}


class LaunchManager:
    def __init__(self, config_path: Path, logs_root: Path, *, resolve_device=None):
        self.config = Path(config_path).resolve()
        self.repository = RunRepository(Path(logs_root))
        self.state = self.repository.root / ".state" / "dashboard"
        self.db = self.state / "launches.sqlite3"
        self.lease = self.state / "active.lock"
        self.gate = self.state / "admission.lock"
        self._resolve_device = resolve_device

    def _check_storage(self):
        if (not self.state.resolve().is_relative_to(self.repository.root)
                or any(path.is_symlink() for path in (self.db, self.lease, self.gate))):
            raise LaunchError(409, "启动记录文件必须位于当前日志目录内")

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.db)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                connection.execute("CREATE TABLE IF NOT EXISTS launches (id TEXT PRIMARY KEY, payload TEXT NOT NULL, "
                                   "run_id TEXT, exit_code INTEGER, message TEXT)")
                yield connection
        finally:
            connection.close()

    def _row(self, request_id):
        self._check_storage()
        if not self.db.exists():
            return None
        with self._connect() as db:
            return db.execute("SELECT * FROM launches WHERE id = ?", (request_id,)).fetchone()

    def activity_launches(self, serial=None, *, launch_id=None):
        """Read recorded admissions, including launches that never produced a journal."""
        self._check_storage()
        if not self.db.is_file():
            return []
        with self._connect() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'launch_activity'").fetchone():
                return []
            query = ("SELECT l.id, l.payload, l.exit_code, l.message, a.serial, a.started_at, a.updated_at "
                     "FROM launches l JOIN launch_activity a USING (id)")
            if launch_id is not None:
                rows = db.execute(query + " WHERE l.id = ?", (launch_id,)).fetchall()
            elif serial is not None:
                rows = db.execute(query + " WHERE a.serial = ?", (serial,)).fetchall()
            else:
                rows = db.execute(query).fetchall()
        return [{**dict(row), 'payload': json.loads(row['payload']),
                 'alive': row['exit_code'] is None and self._holds_lease(row['id'])} for row in rows]

    def _run_ids(self, payload):
        ids = dict.fromkeys(requested_task_ids(payload))
        for run_id, directory in self.repository.discover().items():
            if directory.parent.name != payload["game_id"]:
                continue
            first = _journal_start(directory)
            task_id = first.get("task_id")
            if first.get("launch_id") == payload["request_id"] and task_id in ids:
                ids[task_id] = run_id
        return ids

    def _has_external_run(self, db):
        # Called while holding the exclusive runtime lease. Every prior child started by this
        # launcher has exited, even if its final task_end was never committed to the journal.
        for run in self.repository.list():
            if run["status"] != "running":
                continue
            header = _journal_start(self.repository.path(run["id"]))
            launch_id = header.get("launch_id")
            if not valid_request_id(launch_id):
                return True
            row = db.execute("SELECT run_id, payload FROM launches WHERE id = ?", (launch_id,)).fetchone()
            if not row or row["run_id"] not in (None, run["id"]):
                return True
            saved = json.loads(row["payload"])
            if saved["game_id"] != run["game"] or header.get("task_id") not in requested_task_ids(saved):
                return True
        return False

    def _holds_lease(self, request_id=None):
        if fcntl is None or not self.lease.is_file():
            return False
        with self.lease.open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return request_id is None or lock.read(64) == request_id.encode()
        return False

    def active(self):
        self._check_storage()
        return self._holds_lease()

    def _sequence_status(self, row, request, alive):
        run_ids = self._run_ids(request)
        tasks = []
        focus = None
        for key, task_id in zip(request['tasks'], requested_task_ids(request)):
            run_id = run_ids[task_id]
            if focus is not None:
                status = 'skipped' if focus['status'] == 'failed' else 'pending'
                run_id = None
            else:
                recorded = self.repository.snapshot(run_id)['status'] if run_id else None
                if recorded == 'completed':
                    status = 'completed'
                elif recorded in {'running', 'unconfirmed'} and alive:
                    status = 'running'
                elif recorded is None and alive:
                    status = 'pending'
                else:
                    status = 'failed'
            item = {'id':key, 'status':status, 'run_id':run_id}
            tasks.append(item)
            if focus is None and status != 'completed':
                focus = item
        # During the transition to the next task its journal may not exist yet.
        # In that interval there is no current run to display.
        current = focus or tasks[-1]
        if alive:
            status, message = ('running', '任务正在执行') if current['run_id'] else ('starting', '正在等待任务建立运行记录')
        elif focus is None and row['exit_code'] in (None, 0):
            status, message = 'finished', '所选任务已完成'
        else:
            status, message = 'failed', row['message'] or '进程已退出，所选任务未全部完成'
        return {'id':row['id'], 'status':status, 'run_id':current['run_id'], 'message':message,
                'tasks':tasks, 'options':{'game_id':request['game_id'], 'tasks':request['tasks']}}

    def _public(self, row):
        request = json.loads(row["payload"])
        alive = row["exit_code"] is None and self._holds_lease(row["id"])
        if row["exit_code"] is None and not alive:
            # Reaping may have committed a diagnostic and released the lease since the first read.
            row = self._row(row["id"])
        if 'tasks' in request:
            return self._sequence_status(row, request, alive)
        run_id = row["run_id"] or self._run_ids(request)[request['task_id']]
        if run_id and not row["run_id"]:
            with self._connect() as db:
                db.execute("UPDATE launches SET run_id = ? WHERE id = ?", (run_id, row["id"]))
        code = row["exit_code"]
        if alive:
            status, message = ("running", "任务已启动") if run_id else ("starting", "正在等待任务建立运行记录")
        elif run_id and code in (0, None):
            try:
                terminal = self.repository.snapshot(run_id)["status"]
            except (ValueError, OSError, KeyError):
                terminal = None
            if terminal in ("completed", "dry_run"):
                status, message = "finished", "任务已结束，可查看对应记录"
            else:
                status, message = "failed", "进程已退出，运行记录未确认任务完成"
        else:
            status, message = "failed", row["message"] or "启动进程已结束，请检查设备连接与运行配置"
        options = {key: value for key, value in request.items() if key != "request_id"}
        return {"id": row["id"], "status": status, "run_id": run_id, "message": message, "options": options}

    def get(self, launch_id):
        if not valid_request_id(launch_id):
            return None
        row = self._row(launch_id)
        return self._public(row) if row else None

    def _replay(self, row, payload, expected_serial=None):
        if json.loads(row["payload"]) != payload:
            raise LaunchError(409, "此请求标识已用于其他启动参数")
        if expected_serial:
            records = self.activity_launches(launch_id=row['id'])
            if records and records[0]['serial'] and records[0]['serial'] != expected_serial:
                raise LaunchError(409, '此请求标识已用于另一台设备')
        return self._public(row)

    def _reap(self, process, request_id, lease_fd):
        try:
            diagnostic = ""
            with process.stderr as stream:
                for chunk in iter(lambda: stream.readline(4096), b""):
                    for signature, explanation in _DIAGNOSTICS.items():
                        if signature in chunk:
                            diagnostic = explanation
                            break
            code = process.wait()
            if code and not diagnostic:
                diagnostic = f"运行进程已退出（状态码 {code}），请检查运行记录或本机配置"
            with self._connect() as db:
                db.execute("UPDATE launches SET exit_code = ?, message = ? WHERE id = ?", (code, diagnostic, request_id))
                db.execute("UPDATE launch_activity SET updated_at = ? WHERE id = ?", (time(), request_id))
        finally:
            os.close(lease_fd)

    def start(self, payload):
        expected_serial = None
        if isinstance(payload, dict) and 'expected_serial' in payload:
            payload = dict(payload)
            expected_serial = payload.pop('expected_serial')
            if not isinstance(expected_serial, str) or not 0 < len(expected_serial.strip()) <= 256:
                raise LaunchError(400, '设备标识无效')
        payload = _validate(payload)
        if fcntl is None:
            raise LaunchError(409, "此平台可浏览运行记录，启动任务需要支持进程文件锁的 macOS 或 Linux 主机")
        request_id = payload["request_id"]
        if row := self._row(request_id):
            return self._replay(row, payload, expected_serial)
        args = _arguments(payload, self.config)
        try:
            settings = load_settings(self.config)
        except (ValueError, OSError, yaml.YAMLError) as exc:
            raise LaunchError(400, "无法读取有效的运行配置，请检查所选配置文件") from exc
        if (self.config.parent / settings.logs_dir).resolve() != self.repository.root:
            raise LaunchError(409, "当前面板正在浏览其他日志目录。请使用运行配置的日志目录打开面板后再启动")
        self.state.mkdir(parents=True, exist_ok=True)
        # The admission gate is held only until spawn. A simultaneous retry with the same UUID
        # waits for the original reservation instead of racing its database insert.
        with self.gate.open("a+b") as gate:
            fcntl.flock(gate, fcntl.LOCK_EX)
            if row := self._row(request_id):
                return self._replay(row, payload, expected_serial)
            serial = self._resolve_device() if self._resolve_device else None
            if expected_serial is not None and serial != expected_serial:
                raise LaunchError(409, '当前设备已变更，请确认后重新启动任务')
            if serial:
                args.extend(['--device-serial', serial])
            self._spawn(payload, args, serial)
        return self.get(request_id)

    def _spawn(self, payload, args, serial=None):
        request_id = payload["request_id"]
        with self.lease.open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise LaunchError(409, "已有任务正在启动或运行，请等它结束后再启动") from exc
            # Recheck under the cross-process lease. The child inherits that lease through exit,
            # even if its monitor is restarted. Each accepted UUID remains reserved across restarts.
            with self._connect() as db:
                if self._has_external_run(db):
                    raise LaunchError(409, "日志显示已有任务正在运行，请等它结束后再启动")
                lock.seek(0)
                lock.truncate()
                lock.write(request_id.encode())
                lock.flush()
                db.execute("INSERT INTO launches (id, payload) VALUES (?, ?)",
                           (request_id, json.dumps(payload, sort_keys=True)))
                db.execute("CREATE TABLE IF NOT EXISTS launch_activity (id TEXT PRIMARY KEY, serial TEXT, "
                           "started_at REAL NOT NULL, updated_at REAL NOT NULL)")
                now = time()
                db.execute("INSERT INTO launch_activity VALUES (?, ?, ?, ?)", (request_id, serial, now, now))
            try:
                process = subprocess.Popen(args, cwd=PROJECT_ROOT, stdin=subprocess.DEVNULL,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                           env={**os.environ, LAUNCH_ID_ENV: request_id},
                                           pass_fds=(lock.fileno(),), start_new_session=True)
            except OSError:
                with self._connect() as db:
                    db.execute("UPDATE launches SET exit_code = -1, message = ? WHERE id = ?",
                               ("无法创建任务进程，请检查本机 Python 环境", request_id))
            else:
                Thread(target=self._reap, args=(process, request_id, os.dup(lock.fileno())), daemon=True).start()

"""Local HTTP workspace for application automation, the AI phone and remote mirroring."""
from __future__ import annotations

from functools import partial
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
from selectors import DefaultSelector, EVENT_READ
import sqlite3
import threading
from urllib.parse import parse_qs, unquote, urlsplit

import yaml

from app_automation.catalog import task_bindings
from app_automation.launcher import LaunchError, LaunchManager
from app_automation.runs import RunRepository, RunNotFound
from core.paths import PROJECT_ROOT
from dashboard.device_hub import DeviceHub, DeviceSelectionError
from dashboard.home_activity import home_activity, review_snapshot
from mobile.adb import DeviceError
from phone_agent.conversation import ChatError, ChatManager
from phone_agent.service import run_configured_chat
from remote_mirror.scrcpy import ScrcpyStream
from remote_mirror.sessions import MAX_TEXT_BYTES, MirrorError, MirrorManager


class MonitorServer(ThreadingHTTPServer):
    daemon_threads = True
    def __init__(self,address,repository,static_root,*,config_path=None,launcher=None,device_probe=None,device_hub=None):
        if address[0] not in {'127.0.0.1','localhost'}:
            raise ValueError('Monitor must bind to the local computer')
        self.repository = repository
        self.bindings = task_bindings(selectable_only=True)
        self.static_root = static_root.resolve()
        config = config_path or PROJECT_ROOT/'config.yaml'
        self.devices = device_hub if device_hub is not None else DeviceHub(config)
        self.device_probe = device_probe if device_probe is not None else self.devices
        self.device_gate = threading.Lock()
        self.launcher = launcher if launcher is not None else LaunchManager(config, repository.root, resolve_device=self.devices.resolve)
        self.mirror = MirrorManager(config, resolve_device=self.devices.resolve, operation_busy=self.operation_busy)
        self.chat = ChatManager(config, text_input=self.mirror.type_chat_text,
                                prepare_search_replacement=self.mirror.prepare_chat_replacement,
                                run=partial(run_configured_chat, resolve_device=self.devices.resolve,
                                            logs_root=repository.root, live_video=partial(
                                                ScrcpyStream.open, control=False, audio=False, max_size=1024, max_fps=8)))
        self.stopping = threading.Event()
        super().__init__(address,MonitorHandler)

    def server_close(self):
        self.stopping.set()
        self.chat.shutdown()
        self.mirror.shutdown()
        super().server_close()

    def catalog(self):
        return {'runs': self.repository.list(), 'bindings': self.bindings}

    def run_snapshot(self, run_id, *, review=False):
        if review:
            return review_snapshot(self.repository, self.launcher, run_id)
        return self.repository.snapshot(run_id)

    def operation_busy(self):
        if self.chat.snapshot()['status'] in {'running', 'stopping'}:
            return 'chat'
        if self.launcher.active():
            return 'game'
        return None

    def device_busy(self):
        operation = self.operation_busy()
        if operation:
            return operation
        if self.mirror.controls_device():
            return 'mirror'
        return None

    def change_device(self, action, request):
        with self.device_gate:
            if self.device_busy():
                raise DeviceSelectionError(409, '当前设备正在使用，请等操作结束后再切换')
            previous = self.devices.selected
            snapshot = self.devices.change(action, request)
            if snapshot['serial'] != previous:
                self.mirror.close_view()
            return {**snapshot, 'busy': None}


class MonitorHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def handle(self):
        # Browsers routinely close idle keep-alive connections and SSE streams.
        try:
            super().handle()
        except (BrokenPipeError,ConnectionResetError,TimeoutError):
            pass

    def log_message(self,*args):
        pass

    def common_headers(self):
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Referrer-Policy','same-origin')
        self.send_header('Cross-Origin-Resource-Policy','same-origin')
        self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")

    def respond(self,status,payload,content_type='application/json; charset=utf-8'):
        data = json.dumps(payload,ensure_ascii=False,allow_nan=False).encode() if not isinstance(payload,bytes) else payload
        self.send_response(status)
        self.common_headers()
        self.send_header('Content-Type',content_type)
        self.send_header('Content-Length',str(len(data)))
        self.send_header('Cache-Control','no-store')
        if self.close_connection:
            self.send_header('Connection','close')
        self.end_headers()
        self.wfile.write(data)

    def local_request(self, *, require_origin=False):
        port = self.server.server_port
        hosts = {f'127.0.0.1:{port}',f'localhost:{port}'}
        if port == 80:
            hosts.update({'127.0.0.1', 'localhost'})
        host = self.headers.get_all('Host', [])
        if len(host) != 1 or host[0] not in hosts:
            self.respond(403,{'error':'仅允许本机访问'})
            return False
        origins = self.headers.get_all('Origin', [])
        authority = host[0].removesuffix(':80') if port == 80 else host[0]
        if (require_origin or origins) and origins != [f'http://{authority}']:
            self.respond(403,{'error':'请求来源不受支持'})
            return False
        return True

    def read_json(self, max_bytes):
        types = self.headers.get_all('Content-Type', [])
        if len(types) != 1 or self.headers.get_content_type() != 'application/json':
            self.respond(415, {'error':'此接口需要 JSON 请求'})
            return
        lengths = self.headers.get_all('Content-Length', [])
        if self.headers.get_all('Transfer-Encoding') or len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit():
            self.respond(400, {'error':'无效的请求正文长度'})
            return
        if len(lengths[0]) > 5 or int(lengths[0]) > max_bytes:
            self.respond(413, {'error':'请求正文太大'})
            return
        size = int(lengths[0])
        try:
            self.connection.settimeout(5)
            body = self.rfile.read(size)
            if len(body) != size:
                raise ValueError('Incomplete body')
            request = json.loads(body.decode('utf-8'))
            if not isinstance(request, dict):
                raise ValueError('Expected object')
            return request
        except TimeoutError:
            self.respond(408, {'error':'读取请求超时'})
        except (ValueError, RecursionError):
            self.respond(400, {'error':'请求必须是有效 JSON 对象'})

    def do_POST(self):
        # A rejected or incomplete body must not become another keep-alive request.
        self.close_connection = True
        parts = self.path.split('/')
        create_mirror = self.path == '/api/mirror/sessions'
        mirror_action = (len(parts) == 6 and parts[:4] == ['', 'api', 'mirror', 'sessions']
                         and parts[5] in {'close', 'input', 'control', 'release'})
        launch_request = self.path == '/api/launches'
        chat_request = self.path in {'/api/chat/messages', '/api/chat/stop'}
        device_request = self.path in {'/api/devices/select', '/api/devices/pair', '/api/devices/connect',
                                       '/api/devices/disconnect'}
        write_route = launch_request or create_mirror or mirror_action or chat_request or device_request
        if not self.local_request(require_origin=write_route):
            return
        if not write_route:
            self.respond(405, {'error':'此接口不支持写入'})
            return
        # JSON escapes may require six bytes per UTF-8 text byte.
        max_bytes = 6 * MAX_TEXT_BYTES + 256 if mirror_action and parts[5] == 'input' else 4096
        if self.path == '/api/chat/messages':
            max_bytes = 32768
        request = self.read_json(max_bytes)
        if request is None:
            return
        if device_request:
            try:
                result = self.server.change_device(parts[-1], request)
            except (DeviceSelectionError, LaunchError) as exc:
                self.respond(exc.status, {'error': str(exc)})
            else:
                self.respond(200, result)
            return
        if chat_request:
            try:
                if self.path == '/api/chat/stop':
                    self.respond(200, self.server.chat.stop(request))
                else:
                    with self.server.device_gate:
                        if self.server.devices.detached:
                            raise ChatError(409, '请先在主页选择设备')
                        serial = self.server.devices.selected
                        if serial and isinstance(request.get('expected_serial'), str) and request['expected_serial'] != serial:
                            raise ChatError(409, '当前设备已变更，请确认后重新发送')
                        if serial:
                            request.setdefault('expected_serial', serial)
                        result = self.server.chat.start(request)
                    self.respond(202, result)
            except ChatError as exc:
                self.respond(exc.status, {'error': str(exc)})
            return
        if not launch_request:
            try:
                if mirror_action and parts[5] == 'input':
                    self.server.mirror.input(parts[4], request)
                    result = {}
                elif create_mirror:
                    if request.keys() - {'max_size', 'max_fps', 'video_bit_rate', 'audio', 'keep_active',
                                         'wake_on_connect', 'expected_serial', 'view_only', 'managed_control'}:
                        raise MirrorError(400, '镜像连接参数无效')
                    if 'expected_serial' in request and not (
                            isinstance(request['expected_serial'], str) and request['expected_serial'].strip()):
                        raise MirrorError(400, '无效的镜像设备标识')
                    with self.server.device_gate:
                        if self.server.devices.detached:
                            raise MirrorError(409, '请先在主页选择设备')
                        result = self.server.mirror.start(**request)
                elif parts[5] == 'release':
                    if set(request) != {'token'} or not isinstance(request['token'], str) or not request['token']:
                        raise MirrorError(400, '缺少有效的镜像控制令牌')
                    self.server.mirror.release_control(parts[4], request['token'])
                    result = {}
                elif request:
                    raise MirrorError(400, '此操作无需参数')
                elif parts[5] == 'control':
                    with self.server.device_gate:
                        result = {'token': self.server.mirror.acquire_control(parts[4])}
                else:
                    self.server.mirror.close(parts[4])
                    result = {}
            except (MirrorError, LaunchError) as exc:
                self.respond(exc.status, {'error':str(exc)})
            except DeviceError as exc:
                self.respond(503, {'error':str(exc)})
            except OSError:
                self.respond(503, {'error':'镜像连接失败，请检查本机 scrcpy 和设备连接'})
            else:
                try:
                    self.respond(201 if create_mirror else 200, result)
                except OSError:
                    if mirror_action and parts[5] == 'control' and result['token'] is not None:
                        self.server.mirror.release_control(parts[4], result['token'])
                    raise
            return
        try:
            with self.server.device_gate:
                launch = self.server.launcher.start(request)
        except LaunchError as exc:
            self.respond(exc.status, {'error':str(exc)})
        except DeviceError:
            self.respond(409, {'error':'请先在主页连接并选择可用设备'})
        except (OSError, sqlite3.Error):
            self.respond(500, {'error':'无法启动任务，请检查日志目录和启动记录'})
        else:
            self.respond(202, launch)

    def do_PUT(self):
        self.close_connection = True
        self.respond(405, {'error':'此接口不支持写入'})

    do_DELETE = do_PUT

    def do_GET(self):
        if not self.local_request():
            return
        url = urlsplit(self.path)
        path = unquote(url.path)
        query = parse_qs(url.query)
        review = query.get('review') == ['1']
        parts = path.strip('/').split('/')
        try:
            if path in {'/health','/ready'}:
                self.respond(200,{'status':'ok','mode':'local_launcher'})
            elif path == '/api/device-status':
                self.respond(200,self.server.device_probe.get())
            elif path == '/api/devices':
                self.respond(200, {**self.server.devices.snapshot(), 'busy': self.server.device_busy()})
            elif path == '/api/home/activity':
                serial = query.get('serial', [None])[0]
                limit = None
                if 'limit' in query:
                    raw, *extra = query['limit']
                    if extra or len(raw) > 8 or not raw.isascii() or not raw.isdigit() or int(raw) < 1:
                        self.respond(400, {'error': '活动条数须为正整数（最多八位）'})
                        return
                    limit = int(raw)
                self.respond(200, home_activity(self.server.repository, self.server.chat, serial,
                                               self.server.launcher, self.server.bindings,
                                               mirror_history=self.server.mirror.activities(), limit=limit))
            elif len(parts) == 4 and parts[:3] == ['api', 'chat', 'previews']:
                frame = self.server.chat.preview(parts[3])
                if frame is None:
                    self.respond(404, {'error': '画面已过期'})
                else:
                    self.respond(200, frame, 'image/png')
            elif path == '/api/chat':
                chat_query = parse_qs(url.query, keep_blank_values=True)
                if any(len(values) != 1 or not values[0].strip()
                       for key, values in chat_query.items() if key in {'serial', 'turn'}):
                    self.respond(400, {'error': '请提供单个有效的设备或指令标识'})
                    return
                history_since = None
                if chat_query.get('history') == ['1']:
                    since = chat_query.get('since', ['0'])
                    if len(since) != 1 or not (since[0].isascii() and since[0].isdigit() and len(since[0]) <= 16):
                        self.respond(400, {'error': '无效的对话记录版本'})
                        return
                    history_since = int(since[0])
                self.respond(200, self.server.chat.snapshot(chat_query.get('serial', [None])[0],
                                                            chat_query.get('turn', [None])[0],
                                                            history_since=history_since))
            elif len(parts)==5 and parts[:3]==['api','mirror','sessions'] and parts[4] in {'video', 'audio'}:
                self.mirror_media(parts[3], parts[4])
            elif path == '/api/apps':
                self.respond(200, {'bindings': self.server.bindings})
            elif path == '/api/runs':
                self.respond(200,self.server.catalog())
            elif path == '/api/runs/events':
                self.stream(None)
            elif len(parts)==3 and parts[:2]==['api','launches']:
                launch = self.server.launcher.get(parts[2])
                if launch is None:
                    self.respond(404, {'error':'启动记录不存在'})
                else:
                    self.respond(200, launch)
            elif len(parts)==3 and parts[:2]==['api','runs']:
                self.respond(200, self.server.run_snapshot(parts[2], review=review))
            elif len(parts)==4 and parts[:2]==['api','runs'] and parts[3]=='events':
                self.server.repository.path(parts[2])
                self.stream(parts[2], review=review)
            elif len(parts)==5 and parts[:2]==['api','runs'] and parts[3]=='images':
                self.respond(200,self.server.repository.image(parts[2],parts[4]).read_bytes(),'image/png')
            elif path.startswith('/api/'):
                self.respond(404,{'error':'接口不存在'})
            else:
                self.static(path)
        except (LaunchError, MirrorError) as exc:
            self.respond(exc.status, {'error':str(exc)})
        except RunNotFound as exc:
            self.respond(404,{'error':str(exc)})
        except (BrokenPipeError,ConnectionResetError):
            pass
        except (OSError,ValueError,KeyError,TypeError,sqlite3.Error):
            self.respond(500,{'error':'无法读取运行记录，请检查日志文件'})

    def static(self,path):
        name = 'index.html' if path=='/' else path.lstrip('/')
        file = (self.server.static_root/name).resolve()
        if not file.is_relative_to(self.server.static_root) or not file.is_file():
            self.respond(404,{'error':'页面文件不存在；请先构建 web'})
            return
        self.respond(200,file.read_bytes(),mimetypes.guess_type(file.name)[0] or 'application/octet-stream')

    def mirror_media(self, session_id, media):
        manager = self.server.mirror
        if media == 'video':
            stream = manager.attach(session_id)
            packets = stream.frames
            close = partial(manager.close, session_id)
        else:
            stream = manager.attach_audio(session_id)
            packets = stream.audio_chunks
            close = stream.close_audio
        self.close_connection = True
        done = threading.Event()

        def watch_disconnect(selector):
            # Notice a browser leaving even while its media socket is idle.
            with selector:
                while not done.is_set():
                    if selector.select(1):
                        close()
                        return

        try:
            self.connection.settimeout(8)
            self.send_response(200)
            self.common_headers()
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Connection', 'close')
            self.end_headers()
            selector = DefaultSelector()
            try:
                selector.register(self.connection, EVENT_READ)
                threading.Thread(target=watch_disconnect, args=(selector,), daemon=True).start()
            except BaseException:
                selector.close()
                raise
            for record in packets():
                self.wfile.write(record)
        except (OSError, DeviceError):
            pass  # Headers are committed; EOF tells the player to reconnect.
        finally:
            done.set()
            close()

    def stream(self,run_id, *, review=False):
        self.send_response(200)
        self.common_headers()
        self.send_header('Content-Type','text/event-stream; charset=utf-8')
        self.send_header('Cache-Control','no-store')
        self.send_header('Connection','keep-alive')
        self.end_headers()
        previous = None
        ticks = 0
        try:
            while not self.server.stopping.is_set():
                payload = self.server.run_snapshot(run_id, review=review) if run_id else self.server.catalog()
                data = json.dumps(payload,ensure_ascii=False,allow_nan=False)
                version = hashlib.sha256(data.encode()).hexdigest()
                if version != previous:
                    event = 'snapshot' if run_id else 'catalog'
                    cursor = payload.get('event_count',version)
                    self.wfile.write(f'id: {cursor}\nevent: {event}\ndata: {data}\n\n'.encode())
                    previous = version
                elif ticks % 20 == 0:
                    self.wfile.write(b': heartbeat\n\n')
                self.wfile.flush()
                ticks += 1
                self.server.stopping.wait(.5)
        except (BrokenPipeError,ConnectionResetError):
            pass


def monitor_logs_root(config_path, override):
    if override is not None:
        return Path(override).resolve()
    config = Path(config_path).resolve()
    if not config.is_file():
        return config.parent/'logs'
    # The dashboard only needs this path. Reading history must work without
    # initializing devices, model clients or the rest of the runtime config.
    try:
        data = yaml.safe_load(config.read_text(encoding='utf-8'))
        value = data.get('logs_dir', 'logs') if isinstance(data, dict) else 'logs'
        if not isinstance(value, str) or not value:
            raise ValueError('无效的日志目录')
    except yaml.YAMLError:
        raise ValueError('无法从配置读取日志目录') from None
    return (config.parent / value).resolve()


def serve(logs_root=None,*,port=8765,static_root=None,config_path=None):
    root = static_root or PROJECT_ROOT/'web'/'dist'
    config = config_path or PROJECT_ROOT/'config.yaml'
    logs = monitor_logs_root(config, logs_root)
    if not (root/'index.html').is_file():
        raise ValueError('Build the monitor first: npm --prefix web ci && npm --prefix web run build')
    with MonitorServer(('127.0.0.1',port),RunRepository(logs),root,config_path=config) as server:
        print(f'MobileUse 运行面板：http://127.0.0.1:{server.server_port}',flush=True)
        try:
            server.serve_forever(poll_interval=.5)
        except KeyboardInterrupt:
            pass

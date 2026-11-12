"""Loopback-only, read-only HTTP/SSE view over the existing runtime journal."""
from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import threading
from urllib.parse import unquote, urlsplit

from dashboard.runs import RunRepository, RunNotFound


class MonitorServer(ThreadingHTTPServer):
    daemon_threads = True
    def __init__(self,address,repository,static_root):
        if address[0] not in {'127.0.0.1','localhost'}:
            raise ValueError('Monitor must bind to the local computer')
        self.repository = repository
        self.static_root = static_root.resolve()
        self.stopping = threading.Event()
        super().__init__(address,MonitorHandler)

    def server_close(self):
        self.stopping.set()
        super().server_close()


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
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('Cross-Origin-Resource-Policy','same-origin')
        self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")

    def respond(self,status,payload,content_type='application/json; charset=utf-8'):
        data = json.dumps(payload,ensure_ascii=False,allow_nan=False).encode() if not isinstance(payload,bytes) else payload
        self.send_response(status)
        self.common_headers()
        self.send_header('Content-Type',content_type)
        self.send_header('Content-Length',str(len(data)))
        self.send_header('Cache-Control','no-store')
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        self.respond(405,{'error':'只读面板不接受设备操作请求'})

    do_PUT = do_POST
    do_DELETE = do_POST

    def do_GET(self):
        port = self.server.server_port
        if self.headers.get('Host') not in {f'127.0.0.1:{port}',f'localhost:{port}'}:
            self.respond(403,{'error':'仅允许本机访问'})
            return
        origin = self.headers.get('Origin')
        if origin and origin not in {f'http://127.0.0.1:{port}',f'http://localhost:{port}'}:
            self.respond(403,{'error':'请求来源不受支持'})
            return
        path = unquote(urlsplit(self.path).path)
        parts = path.strip('/').split('/')
        try:
            if path in {'/health','/ready'}:
                self.respond(200,{'status':'ok','mode':'read_only'})
            elif path == '/api/runs':
                self.respond(200,{'runs':self.server.repository.list()})
            elif path == '/api/runs/events':
                self.stream(None)
            elif len(parts)==3 and parts[:2]==['api','runs']:
                self.respond(200,self.server.repository.snapshot(parts[2]))
            elif len(parts)==4 and parts[:2]==['api','runs'] and parts[3]=='events':
                self.server.repository.path(parts[2])
                self.stream(parts[2])
            elif len(parts)==5 and parts[:2]==['api','runs'] and parts[3]=='images':
                self.respond(200,self.server.repository.image(parts[2],parts[4]).read_bytes(),'image/png')
            elif path.startswith('/api/'):
                self.respond(404,{'error':'接口不存在'})
            else:
                self.static(path)
        except RunNotFound as exc:
            self.respond(404,{'error':str(exc)})
        except (BrokenPipeError,ConnectionResetError):
            pass
        except (OSError,ValueError,KeyError,TypeError):
            self.respond(500,{'error':'无法读取运行记录，请检查日志文件'})

    def static(self,path):
        name = 'index.html' if path=='/' else path.lstrip('/')
        file = (self.server.static_root/name).resolve()
        if not file.is_relative_to(self.server.static_root) or not file.is_file():
            self.respond(404,{'error':'页面文件不存在；请先构建 dashboard/ui'})
            return
        self.respond(200,file.read_bytes(),mimetypes.guess_type(file.name)[0] or 'application/octet-stream')

    def stream(self,run_id):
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
                payload = self.server.repository.snapshot(run_id) if run_id else {'runs':self.server.repository.list()}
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


def serve(logs_root,*,port=8765,static_root=None):
    root = static_root or Path(__file__).parent/'ui'/'dist'
    if not (root/'index.html').is_file():
        raise ValueError('Build the monitor first: cd dashboard/ui && npm ci && npm run build')
    with MonitorServer(('127.0.0.1',port),RunRepository(logs_root),root) as server:
        print(f'MobileUse 运行面板：http://127.0.0.1:{server.server_port}（本机只读）',flush=True)
        try:
            server.serve_forever(poll_interval=.5)
        except KeyboardInterrupt:
            pass

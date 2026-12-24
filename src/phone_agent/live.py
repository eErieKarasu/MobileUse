"""One read-only, turn-scoped observer running beside the normal input owner."""
from collections import deque
from contextlib import contextmanager
from threading import Event, Lock, Thread
from time import monotonic

from mobile.video import VideoSample, decode_samples
from phone_agent.control import ChatHalted


class LiveSession:
    def __init__(self, config, control, open_stream, open_observer, progress, *, timeout):
        self.config = config
        self.control = control
        self.open_stream = open_stream
        self.open_observer = open_observer
        self.progress = progress
        self.timeout = timeout
        self.done = Event()
        self.ready = Event()
        self.lock = Lock()
        self.error = None
        self.latest = None
        self.history = deque(maxlen=4)
        self.sample_times = {}  # bounded by the per-turn frame budget
        self.stream = None
        self.pause_frame = self.planned_through = 0
        self.frames = self.observations = 0

    def _active(self):
        return not self.done.is_set() and not self.control.stopped and monotonic() < self.deadline

    def _fail(self, message):
        with self.lock:
            if self._active():
                self.error = message
                self.done.set()

    def check(self):
        if self.error:
            raise ChatHalted(self.error)
        if monotonic() >= self.deadline:
            raise ChatHalted("操作已达到本次时间上限。")

    def close_stream(self):
        self.done.set()
        with self.lock:
            stream, self.stream = self.stream, None
        if stream is not None:
            stream.close()

    @contextmanager
    def running(self, deadline):
        self.deadline = deadline
        try:
            self.stream = self.open_stream()
        except Exception as exc:
            raise ChatHalted("无法启动 Live 画面，请检查 scrcpy 5.0.1 和设备视频编码能力。") from exc
        workers = []
        try:
            self.control.check()
            for target in (self._capture, self._observe):
                worker = Thread(target=target, name="phone-live-" + target.__name__, daemon=True)
                worker.start()
                workers.append(worker)
            start = monotonic()
            while not self.ready.wait(.05):
                self.control.check()
                self.check()
                if monotonic() - start > 10 + self.timeout:
                    raise ChatHalted("Live 未能及时取得首次画面分析，已停止。")
            self.control.check()
            self.check()
            yield
        finally:
            self.close_stream()
            for worker in workers:
                # A provider request may already be in flight. It owns only its
                # observer client, never the input lease or the next turn.
                worker.join(.25)

    def _capture(self):
        try:
            for sample in decode_samples(self.stream.frames()):
                if not self._active():
                    return
                with self.lock:
                    self.latest = sample
        except ImportError:
            self._fail("未能加载 Live 视频解码器，请更新项目依赖并重启面板。")
            return
        except Exception:
            self._fail("Live 视频解码或传输失败，已停止操作。请检查设备连接和视频解码环境。")
            return
        self._fail("Live 画面流已中断，已停止操作。请检查设备连接和视频解码环境。")

    def _observe(self):
        observer = None
        try:
            observer = self.open_observer()
            previous = checked = None
            next_send = 0
            while self._active():
                result = observer.poll()
                if result:
                    self._record(*result)
                with self.lock:
                    sample = self.latest
                now = monotonic()
                if sample is not None and sample is not checked and now >= next_send:
                    checked = sample
                    if sample.changed(previous):
                        next_send = now + self.config.interval_seconds
                        if self.frames >= self.config.max_frames:
                            self._fail("已达到本次 Live 画面上限，已停止操作。")
                            return
                        jpeg = sample.jpeg()
                        if not self._active():
                            break
                        previous = sample
                        self.frames += 1
                        self.sample_times[self.frames] = sample.arrival
                        self._report()
                        if not self._active():
                            break
                        result = observer.push(self.frames, jpeg, min(self.timeout, self.deadline - now))
                        if result:
                            self._record(*result)
                self.done.wait(.025)
        except ImportError:
            self._fail("未能加载 Live 通信组件，请更新项目依赖并重启面板。")
        except Exception:
            self._fail("Live 视觉服务未能持续分析画面，已停止操作。请检查模型、凭据和服务连接。")
        finally:
            if observer:
                observer.close()

    def _report(self):
        if self.progress and self._active():
            self.progress(self.frames, self.observations)

    def _record(self, number, scene):
        if not self._active():
            return
        with self.lock:
            self.history.append(dict(frame=number, **scene.model_dump()))
            if scene.pause_scroll:
                self.pause_frame = number
        self.observations += 1
        self._report()
        self.ready.set()

    def planning_context(self):
        with self.lock:
            self.planned_through = self.history[-1]["frame"]
            now = monotonic()
            return [dict(scene, age_ms=round((now - self.sample_times[scene["frame"]]) * 1000))
                    for scene in self.history]

    def wait_for_change(self, reference, seconds):
        """Use video as a wakeup hint only. Never recycle a cached frame as proof."""
        end = monotonic() + seconds
        previous = None
        while (remaining := end - monotonic()) > 0:
            self.control.check()
            with self.lock:
                sample = self.latest
            if sample is not None and sample.arrival > reference.captured_at:
                if previous is None:
                    previous = VideoSample(reference.captured_at, reference.image().resize(sample.image.size))
                if sample.changed(previous):
                    return
            self.control.wait(min(.08, remaining))

    def scroll_interrupted(self):
        # A match arriving while the planner/guard was thinking can otherwise
        # be scrolled off-screen by an already proposed swipe.
        with self.lock:
            return self.pause_frame > self.planned_through

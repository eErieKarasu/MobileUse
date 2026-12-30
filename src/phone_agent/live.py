"""Continuously sample video, but let only the turn owner request a proposed action."""
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
from queue import Empty, Queue
from threading import Event, Lock, Thread
from time import monotonic

from mobile.video import VideoSample, decode_samples
from runtime.application import ModelBinding
from models.base import ModelResponseError, ModelTimeout
from phone_agent.control import ChatHalted


@dataclass
class Plan:
    binding: ModelBinding
    context: dict
    space: str
    result: Future
    sample: VideoSample | None = None


class LiveSession:
    def __init__(self, config, control, open_stream, open_planner, progress, *, timeout):
        self.config = config
        self.control = control
        self.open_stream = open_stream
        self.open_planner = open_planner
        self.progress = progress
        self.timeout = timeout
        self.done = Event()
        self.ready = Event()
        self.lock = Lock()
        self.error = None
        self.latest = self.stream = None
        self.requests = Queue(maxsize=1)
        self.frames = self.decisions = 0
        self.input_started = self.last_motion = 0
        self.interrupted = Event()
        self.planned = None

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
            for target in (self._capture, self._pump):
                worker = Thread(target=target, name="phone-live-" + target.__name__, daemon=True)
                worker.start()
                workers.append(worker)
            start = monotonic()
            while not self.ready.wait(.05):
                self.control.check()
                self.check()
                if monotonic() - start > 15:
                    raise ChatHalted("Live 未能及时取得第一帧，已停止。")
            self.control.check()
            self.check()
            yield
        finally:
            self.close_stream()
            for worker in workers:
                # A slow HTTP response can outlive cancellation. Neither worker owns input.
                worker.join(.25)

    def _capture(self):
        try:
            for sample in decode_samples(self.stream.frames()):
                if not self._active():
                    return
                with self.lock:
                    if self.latest and self.latest.arrival >= sample.arrival:
                        continue
                    if self.latest and sample.arrival > self.input_started and sample.moved(self.latest):
                        self.last_motion = sample.arrival
                    # Keep even a transient change: another swipe could scroll past the target.
                    if self.planned and not self.interrupted.is_set() and sample.moved(self.planned):
                        self.interrupted.set()
                    self.latest = sample
        except ImportError:
            self._fail("未能加载 Live 视频解码器，请更新项目依赖并重启面板。")
            return
        except Exception:
            self._fail("Live 视频解码或传输失败，已停止操作。请检查设备连接和视频解码环境。")
            return
        self._fail("Live 画面流已中断，已停止操作。请检查设备连接和视频解码环境。")

    def _pump(self):
        planner = None
        try:
            planner = self.open_planner()
            self._exchange(planner)
        except ImportError:
            self._fail("未能加载 Live 通信组件，请更新项目依赖并重启面板。")
        except ModelResponseError:
            self._fail("Live 未返回唯一且完整的动作提案，已停止操作。")
        except ModelTimeout:
            self._fail("等待 Live 决策超时，已停止操作。")
        except Exception:
            self._fail("Live 决策服务连接失败，已停止操作。请检查模型、凭据和服务连接。")
        finally:
            if planner:
                planner.close()

    def _exchange(self, planner):
        previous = checked = pending = None
        next_send = last_send = 0
        while self._active():
            reply = planner.poll()
            if reply is not None:
                self._complete(pending, reply)
                pending = None
            request = None
            if pending is None:
                try:
                    request = self.requests.get_nowait()
                except Empty:
                    pass
            with self.lock:
                sample = self.latest
                if request:
                    self.planned = sample
                    self.interrupted.clear()
            now = monotonic()
            # A decision uses the newest exact pixels even inside the sampling interval.
            burst = self.input_started and now - self.input_started < 1
            due = min(next_send, last_send + .25) if burst else next_send
            if request or (sample is not None and sample is not checked and now >= due):
                checked = sample
                if sample is not previous and (sample.changed(previous) or
                                               (request is not None and sample.image != previous.image)):
                    if self.frames >= self.config.max_frames:
                        self._fail("已达到本次 Live 画面上限，已停止操作。")
                        return
                    jpeg = sample.jpeg()
                    if not self._active():
                        return
                    planner.push(self.frames + 1, jpeg)
                    previous = sample
                    last_send = now
                    next_send = now + self.config.interval_seconds
                    self.frames += 1
                    self._report()
                    self.ready.set()
            if request and self._active():
                request.sample = sample
                reply = planner.request(request.binding, request.context, request.space, sample.image.size,
                                        min(self.timeout, self.deadline - monotonic()))
                if reply is None:
                    pending = request
                else:
                    self._complete(request, reply)
            self.done.wait(.015)

    def _complete(self, request, reply):
        if self._active():
            self.decisions += 1
            self._report()
            request.result.set_result((request.sample, reply))

    def _report(self):
        if self.progress and self._active():
            self.progress(self.frames, self.decisions)

    def begin_input(self):
        with self.lock:
            self.input_started = monotonic()
            self.planned = None
            self.interrupted.clear()

    def decide(self, binding, context, space, capture):
        # A stationary display need not emit frames. Never relabel a pre-input
        # frame as post-input evidence; ask Android once if video hasn't caught up.
        end = max(self.input_started + .35, monotonic() + .12)
        while True:
            self.control.check()
            with self.lock:
                sample, last_motion = self.latest, self.last_motion
            if sample.arrival > self.input_started:
                # Let a moving list settle for a frame, without a fixed delay on every tap.
                if not self.input_started or monotonic() - last_motion >= .13 or monotonic() >= end:
                    break
            elif monotonic() >= end:
                self.refresh(capture())
                break
            self.control.wait(.02)
        request = Plan(binding, context, space, Future())
        self.requests.put_nowait(request)
        expires = monotonic() + self.timeout
        while True:
            self.control.check()
            if monotonic() >= expires:
                raise ChatHalted("等待 Live 决策超时，已停止操作。")
            try:
                return request.result.result(timeout=.05)
            except TimeoutError:
                continue

    def refresh(self, screen):
        sample = VideoSample.from_screen(screen)
        with self.lock:
            if self.latest.arrival <= sample.arrival:
                self.latest = sample

    def wait_for_change(self, reference, seconds):
        if not isinstance(reference, VideoSample):
            reference = VideoSample.from_screen(reference)
        end = monotonic() + seconds
        while (remaining := end - monotonic()) > 0:
            self.control.check()
            with self.lock:
                sample = self.latest
            if sample.arrival > reference.arrival and sample.changed(reference):
                return
            self.control.wait(min(.05, remaining))

    def scroll_interrupted(self):
        return self.interrupted.is_set()

from collections import deque
from io import BytesIO
from math import gcd
from time import monotonic
import wave

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtMultimedia import QAudioFormat, QAudioSink, QtAudio


class PcmPlayer(QObject):
    SOURCE_RATE = 48000
    FRAME_SIZE = 4
    finished = Signal()
    failed = Signal()
    started = Signal(object)
    reference = Signal(bytes, int)

    def __init__(self, parent):
        super().__init__(parent)
        self.sink = None
        self.volume = 1.0
        self.output = None
        self.pending = deque()
        self.markers = deque()
        self.scheduled_bytes = 0
        self.hold_open = False
        self.offset = 0
        self.idle_since = None
        self.timer = QTimer(self)
        self.timer.setInterval(10)
        self.timer.timeout.connect(self.check_state)

    @staticmethod
    def decode_pcm(content, rate=SOURCE_RATE):
        try:
            with wave.open(BytesIO(content), "rb") as wav:
                if wav.getsampwidth() != 2 or wav.getframerate() != PcmPlayer.SOURCE_RATE:
                    return b""
                channels = wav.getnchannels()
                pcm = wav.readframes(wav.getnframes())
        except (EOFError, wave.Error):
            return b""
        if channels not in (1, 2) or not pcm or len(pcm) % (channels * 2):
            return b""
        if rate != PcmPlayer.SOURCE_RATE:
            import numpy as np
            from scipy.signal import resample_poly

            samples = np.frombuffer(pcm, dtype="<i2").reshape(-1, channels).astype(np.float32)
            divisor = gcd(rate, PcmPlayer.SOURCE_RATE)
            samples = resample_poly(samples, rate // divisor, PcmPlayer.SOURCE_RATE // divisor, axis=0)
            pcm = np.clip(np.rint(samples), -32768, 32767).astype("<i2").tobytes()
        if channels == 2:
            return pcm
        stereo = bytearray(len(pcm) * 2)
        low, high = pcm[::2], pcm[1::2]
        stereo[::4] = stereo[2::4] = low
        stereo[1::4] = stereo[3::4] = high
        return bytes(stereo)

    def play(self, content, device, marker=None):
        fmt = QAudioFormat()
        preferred_rate = device.preferredFormat().sampleRate()
        fmt.setSampleRate(preferred_rate if preferred_rate > 0 else self.SOURCE_RATE)
        fmt.setChannelCount(2)
        fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
        if not device.isFormatSupported(fmt):
            fmt.setSampleRate(self.SOURCE_RATE)
        if not device.isFormatSupported(fmt):
            return False
        pcm = self.decode_pcm(content, fmt.sampleRate())
        if not pcm:
            return False
        self.stop()
        sink = self.sink = QAudioSink(device, fmt, self)
        sink.setVolume(self.volume)
        sink.setBufferSize(fmt.bytesForDuration(100000))
        self.output = sink.start()
        if self.output is None or sink.error() != QtAudio.Error.NoError:
            self.stop()
            return False
        self.pending.append(pcm)
        if marker is not None:
            self.markers.append((0, marker))
        self.scheduled_bytes = len(pcm)
        self.feed()
        self.timer.start()
        return True

    def enqueue(self, content, marker=None):
        if self.sink is None or self.sink.state() == QtAudio.State.StoppedState:
            return False
        pcm = self.decode_pcm(content, self.sink.format().sampleRate())
        if not pcm:
            return False
        self.pending.append(pcm)
        if marker is not None:
            self.markers.append((self.scheduled_bytes, marker))
        self.scheduled_bytes += len(pcm)
        self.idle_since = None
        self.feed()
        return True

    def pause(self):
        if self.sink is not None and self.sink.state() in (QtAudio.State.ActiveState, QtAudio.State.IdleState):
            self.sink.suspend()

    def resume(self):
        if self.sink is not None and self.sink.state() == QtAudio.State.SuspendedState:
            self.idle_since = None
            self.sink.resume()
            self.feed()

    def feed(self):
        available = self.sink.bytesFree()
        while self.pending and available >= self.FRAME_SIZE:
            pcm = self.pending[0]
            count = min(len(pcm) - self.offset, available)
            written = self.output.write(pcm[self.offset:self.offset + count])
            if written <= 0:
                return
            self.reference.emit(pcm[self.offset:self.offset + written], self.sink.format().sampleRate())
            self.offset += written
            available -= written
            if self.offset == len(pcm):
                self.pending.popleft()
                self.offset = 0

    def check_state(self):
        if self.sink is None:
            return
        state = self.sink.state()
        processed = self.sink.processedUSecs()
        while self.markers and processed > self.sink.format().durationForBytes(self.markers[0][0]):
            _, marker = self.markers.popleft()
            self.started.emit(marker)
        if state == QtAudio.State.StoppedState:
            self.stop()
            self.failed.emit()
            return
        if state == QtAudio.State.SuspendedState:
            return
        if self.pending:
            self.idle_since = None
            self.feed()
            return
        if state != QtAudio.State.IdleState:
            self.idle_since = None
            return
        if self.hold_open:
            return
        now = monotonic()
        if self.idle_since is None:
            self.idle_since = now
            return
        # Qt can report idle once its software queue drains, before the
        # Windows endpoint has played the final buffered samples.
        drain_time = self.sink.format().durationForBytes(self.sink.bufferSize()) / 1_000_000 + 0.02
        if now - self.idle_since >= drain_time:
            self.stop()
            self.finished.emit()

    def stop(self):
        self.timer.stop()
        sink, self.sink = self.sink, None
        if sink:
            sink.stop()
            sink.deleteLater()
        self.output = None
        self.pending.clear()
        self.markers.clear()
        self.scheduled_bytes = 0
        self.hold_open = False
        self.offset = 0
        self.idle_since = None


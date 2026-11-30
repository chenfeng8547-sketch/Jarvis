import base64
import logging
import json
import re
import threading
import time
from collections import deque
from desktop_runtime import APP_FILES as RESOURCE_ROOT
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, QUrl, Signal, Slot
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings
from PySide6.QtWebEngineWidgets import QWebEngineView

import monitor
from voice import (ENGLISH_WAKE_MATCH, MIN_SPEAKER_VOICE, MIN_WAKE_VOICE, OPENCLAW_WAKE_NAME, OWNER_MATCH, SPEAKER_MODEL, WAKE_NAME,
                   bilingual_wake_recognizer, bilingual_wake_text,
                   english_wake_detector, english_wake_score, local_recognizer, owner_threshold, personal_wake_matches,
                   recognize_utterance, sensevoice_recognizer, speaker_extractor, speaker_features, speaker_score, speech_rhythm,
                   desktop_wake, voiced_seconds, wake_command)


recognition_lock = threading.Lock()
speaker_lock = threading.Lock()
wake_lock = threading.Lock()
# openwakeword 的 __init__ 不是线程安全的：两个线程同时首次导入子模块会撞成循环导入。
oww_lock = threading.Lock()
_recognition_ready = False
_speech_vad = None
SHORT_REPLY_CONTROLS = {"短一点", "说短一点", "简短一点", "停止", "停一下", "先停一下", "别说了", "等等", "等一下", "stop"}


def needs_continuation(text):
    body = re.sub(r"[\s，,。.!！？?…]+$", "", text or "").casefold()
    if (re.match(r"^(?:请)?(?:首先|第一[件个项步])", body) or
            (len(body) >= 12 and re.match(r"^(?:请)?先", body))) and not re.search(r"再|然后|第二|最后", body):
        return True
    return not body or bool(re.search(
        r"(?:我需要你?|我想让你|我想请你|你能不能|你能帮我|麻烦你|请你|请帮我|帮我|给我|"
        r"然后|还有|而且|以及|并且|接下来|因为|所以|但是|如果|或者|比如|首先|"
        r"\b(?:and|or|because|but|then|if|i need you(?: to)?|can you|help me|for example))$", body))


def preload_recognition():
    global _recognition_ready
    try:
        with recognition_lock:
            if sensevoice_recognizer() is None:
                local_recognizer()
                logging.warning("SenseVoice 缺失、校验不符或加载失败，当前使用较小的 Zipformer 语音模型")
            else:
                logging.info("本机转写模型已就绪：SenseVoice")
        _recognition_ready = True
        return True
    except Exception:
        _recognition_ready = False
        logging.exception("语音识别预加载失败")
        return False


def preload_speech_vad():
    global _speech_vad
    with oww_lock:
        if _speech_vad is not None:
            return _speech_vad
        try:
            from openwakeword.vad import VAD

            _speech_vad = VAD(n_threads=1)
            logging.info("本机插话人声检测已准备")
        except Exception:
            logging.warning("插话人声检测不可用，将在整句声纹通过后切换回答", exc_info=True)
            return None
    return _speech_vad


def preload_wake():
    if SPEAKER_MODEL.is_file():
        try:
            with speaker_lock:
                speaker_extractor()
            logging.info("本机唤醒声纹模型已预加载")
        except (OSError, RuntimeError, ValueError):
            logging.warning("唤醒声纹模型预加载失败，核验时将重试", exc_info=True)
    with wake_lock:
        try:
            bilingual_wake_recognizer()
        except (OSError, RuntimeError, ValueError):
            logging.warning("本机唤醒模型预加载失败", exc_info=True)
        with oww_lock:
            try:
                english_wake_detector()
            except (OSError, RuntimeError, ValueError, AttributeError):
                logging.warning("英文唤醒模型预加载失败", exc_info=True)


def resolve_desktop_wake(text, samples, rate):
    if desktop_wake(text) is not None:
        return text
    # 首选已经听到了名字，但放在日期或句子中间时，禁止备用转写把它变成点名。
    compact = "".join(ch for ch in text if ch.isalnum())
    if "星期五" in compact or "数字生命" in compact or re.search(WAKE_NAME + "|" + OPENCLAW_WAKE_NAME, text):
        return text
    with wake_lock:
        try:
            alternative = bilingual_wake_text(samples, rate) or ""
        except (OSError, RuntimeError, ValueError):
            logging.warning("备用唤醒识别不可用", exc_info=True)
            return text
    wake = desktop_wake(alternative)
    # 备用模型只听到名字时，不能丢掉首选已经听到的后续内容。
    if wake and (wake[1] or len(compact) <= 3):
        logging.info("备用语音识别命中桌面唤醒词，模式 %s，继续核验声纹", wake[0])
        return alternative
    return text


def resolve_wake(text, samples, rate):
    if wake_command(text) is not None:
        return text
    # 普通句子中提到名字时，备用模型可能只留下名字。
    if re.search(WAKE_NAME, text):
        return text
    with wake_lock:
        bilingual = ""
        try:
            # 先用双语模型识别简称，再检查 Hey Jarvis 关键词。
            bilingual = bilingual_wake_text(samples[:rate * 5], rate) or ""
            if wake_command(bilingual) is not None:
                logging.info("中英双语识别命中唤醒词")
                if len(samples) > rate * 5:
                    complete = bilingual_wake_text(samples, rate) or ""
                    if wake_command(complete) is not None:
                        return complete
                    return text
                return bilingual
            if bilingual.strip(" .!?。！？").casefold() in {"javas", "jav vis"}:
                logging.info("中英双语识别命中 Javis 简称")
                return "Javis"
        except (OSError, RuntimeError, ValueError):
            logging.warning("双语唤醒识别不可用", exc_info=True)
        # 名字出现在普通句子的中间时，关键词模型也可能命中。
        if re.search(WAKE_NAME, bilingual):
            return text
        short_text = text.strip(" .!?。！？").casefold()
        if short_text in {"jvis", "jovis"} and not bilingual:
            logging.info("短音频转写命中 Javis 简称")
            return "Javis"
        if short_text == "java":
            return text
        try:
            score = english_wake_score(samples[:rate * 2], rate)
            logging.info("英文关键词评分 %.2f", score)
            if score >= ENGLISH_WAKE_MATCH:
                logging.info("英文唤醒词由本机关键词模型命中")
                return "Jarvis"
        except (OSError, RuntimeError, ValueError):
            logging.warning("英文关键词模型不可用", exc_info=True)
    return text


def wake_audio(samples, rate, wake):
    if not wake or wake[0] != "duplex" or not wake[1]:
        return {}
    import numpy as np
    if rate != 16000:
        from math import gcd
        from scipy.signal import resample_poly
        divisor = gcd(rate, 16000)
        samples = resample_poly(samples, 16000 // divisor, rate // divisor)
    pcm = np.clip(samples * 32768, -32768, 32767).astype("<i2").tobytes()
    return {"_wake_pcm": pcm}


class LiveAudio(QObject):
    realtime_samples = Signal(str, float)
    realtime_playing = Signal(int)
    realtime_idle = Signal(int)
    capture_ready = Signal()
    interrupted = Signal()
    output_started = Signal(object)
    output_finished = Signal()
    output_failed = Signal(str)
    rejected = Signal(int, int)
    heard = Signal(str, float)
    voice_sample = Signal(object, float)
    calibration_sample = Signal(object, int)
    state = Signal(str)
    input_level = Signal(int)
    capture_released = Signal()
    capture_release_failed = Signal(str)
    input_devices = Signal(list)
    device_fell_back = Signal()
    decoded = Signal(int, int, str, str, object, float, object)
    endpoint_checked = Signal(object, object)
    preloaded = Signal(int)
    preload_failed = Signal(int)

    def __init__(self, parent):
        super().__init__(parent)
        self.enabled = False
        self.capture_suspended = False
        self.device_id = ''
        self.session = 0
        self.turn = 0
        self.awaiting_wake = True
        self.enrolling = False
        self.calibration_ms = 0
        self.speaker_template = None
        self.session_owner = None
        self.session_owner_at = 0.0
        self.personal_wake = []
        self.decoding = False
        self.pending_decodes = deque(maxlen=4)
        self.recognition_ready = _recognition_ready
        self.voiceprint_required = False
        self.friday_open_wake = False
        self.desktop_wake_routing = False
        self.loading_session = None
        self.heard_at = None
        self.timing = {}
        self.speech_vad = None
        self.speech_detected = False
        self.vad_buffer = None
        self.vad_consecutive = 0
        self.vad_peak = 0.0
        self.vad_silence = 0
        self.vad_history = None
        self.vad_input = b""
        self.echo_frames = 0
        self.echo_checked = 0
        self.echo_score = 0.0
        self.echo_peak = 0.0
        self.echo_hold = 0
        self.output_pcm = bytearray()
        self.output_rate = 0
        self.output_at = 0.0
        self.output_samples = 0
        self.echo_alignment = None
        self.vad_frames = 0
        self.capture_id = 0
        self.capture_output = False
        self.playback_revision = 0
        self.playback_active = False
        self.playback_began = False
        self.playback_paused = False
        self.playback_marker = None
        self.output_playing = False
        self.output_ended_at = 0.0
        self.decoded.connect(self.deliver)
        self.endpoint_checked.connect(self.apply_endpoint)
        self.endpoint_pause = 0
        self.endpoint_key = None
        self.endpoint_result = None
        self.resumed_after_pause = False
        self.endpoint_waiting = False
        self.preloaded.connect(self.preload_finished)
        self.preload_failed.connect(self.preload_failure)
        self.stream = None
        self.is_loaded = False
        self.view = QWebEngineView()
        self.view.resize(1, 1)
        self.page = self.view.page()
        self.page.settings().setAttribute(QWebEngineSettings.WebAttribute.PlaybackRequiresUserGesture, False)
        self.page.permissionRequested.connect(self.permission)
        self.channel = QWebChannel(self.page)
        self.channel.registerObject("voice", self)
        self.page.setWebChannel(self.channel)
        self.url = QUrl.fromLocalFile(str((RESOURCE_ROOT / "assets") / "audio.html"))
        self.view.load(self.url)

    def permission(self, request):
        from PySide6.QtWebEngineCore import QWebEnginePermission

        if (self.enabled and self.page.url() == self.url
                and request.permissionType() == QWebEnginePermission.PermissionType.MediaAudioCapture):
            request.grant()
        else:
            request.deny()

    @Slot()
    def loaded(self):
        self.is_loaded = True
        if self.enabled:
            self.start_when_ready()

    def toggle(self, enabled):
        monitor.clear_audio_level("input")
        monitor.voiceprint_result("none")
        if not enabled:
            self.stop_output()
        self.enabled = enabled
        self.session_owner = None
        self.session_owner_at = 0.0
        self.capture_suspended = False
        self.input_level.emit(0)
        logging.info("常开麦克风 %s", "开启" if enabled else "关闭")
        self.session += 1
        self.stream = None
        self.decoding = False
        self.pending_decodes.clear()
        if enabled:
            self.start_when_ready()
        elif self.is_loaded:
            self.page.runJavaScript("stop()")

    def start_when_ready(self):
        if getattr(self, "realtime", False):
            if self.is_loaded:
                self.start_capture()
            return
        if not self.recognition_ready:
            self.state.emit("正在加载语音模型")
            if self.loading_session is None:
                self.loading_session = self.session
                threading.Thread(target=self.load_then_start,
                                 args=(self.session,), daemon=True).start()
            return
        if self.is_loaded:
            self.start_capture()

    def load_then_start(self, session):
        if not preload_recognition():
            self.preload_failed.emit(session)
            return
        if self.speech_vad is None:
            self.speech_vad = preload_speech_vad()
        self.preloaded.emit(session)

    @Slot(int)
    def preload_finished(self, session):
        self.recognition_ready = True
        if self.loading_session == session:
            self.loading_session = None
        if self.enabled and self.is_loaded and not self.capture_suspended and not getattr(self, "realtime", False):
            self.start_capture()

    @Slot(int)
    def preload_failure(self, session):
        if self.loading_session == session:
            self.loading_session = None
        if not self.enabled or getattr(self, "realtime", False):
            return
        if session != self.session:
            self.start_when_ready()
            return
        logging.warning("语音模型加载失败，麦克风保持关闭")
        self.state.emit("语音模型加载失败，请检查 models 目录")

    def configure_speaker(self, template, *, enrolling=False):
        self.turn += 1
        self.stream = None
        self.decoding = False
        self.pending_decodes.clear()
        self.speaker_template = template
        self.session_owner = None
        self.session_owner_at = 0.0
        self.enrolling = enrolling
        if self.is_loaded and self.enabled:
            self.page.runJavaScript(f"setEnrollment({json.dumps(enrolling)})")

    def start_capture(self):
        if self.capture_suspended:
            return
        if self.speech_vad is None and not getattr(self, "realtime", False):
            # 启动预热成功时不会走 load_then_start，这里补上实例引用，否则插话检测整场失效。
            self.speech_vad = preload_speech_vad()
        device, enrolling, standby = map(json.dumps, (self.device_id, self.enrolling, self.awaiting_wake))
        remote = json.dumps(getattr(self, "realtime", False))
        label = json.dumps(getattr(self, "realtime_output", ""))
        auto = json.dumps(getattr(self, "automatic_devices", False))
        mic = json.dumps(getattr(self, "automatic_input_label", ""))
        self.page.runJavaScript(
            f"duplexMode={remote}; duplexDeviceLabel={label}; automaticDevices={auto}; automaticInputLabel={mic}; "
            f"start({self.session}, {device}, {enrolling}, {standby}, {self.calibration_ms or 7000})")

    @Slot(int, str, float)
    def realtimeFrame(self, session, data, peak):
        if self.enabled and session == self.session and getattr(self, "realtime", False):
            self.realtime_samples.emit(data, peak)

    @Slot(int, int)
    def realtimePlayback(self, session, turn):
        if self.enabled and session == self.session and getattr(self, "realtime", False):
            self.realtime_playing.emit(turn)

    @Slot(int, int)
    def realtimeIdle(self, session, turn):
        if self.enabled and session == self.session and getattr(self, "realtime", False):
            self.realtime_idle.emit(turn)

    def set_awaiting_wake(self, standby):
        self.awaiting_wake = standby
        if standby:
            self.session_owner = None
            self.session_owner_at = 0.0
        if self.is_loaded and self.enabled:
            self.page.runJavaScript(f"setStandby({json.dumps(standby)})")

    def request_enrollment_sample(self):
        if self.enrolling and self.enabled and self.is_loaded:
            self.page.runJavaScript("requestEnrollmentSample()")

    def select_device(self, device_id):
        if device_id == self.device_id:
            return
        self.device_id = device_id
        self.session_owner = None
        self.session_owner_at = 0.0
        if self.enabled and not self.capture_suspended:
            self.toggle(True)

    @Slot(int)
    def deviceUnavailable(self, session):
        if self.enabled and session == self.session and self.device_id:
            logging.info("所选麦克风在本次采集中不可用，正在重试系统默认输入")
            self.state.emit("所选麦克风已断开，正在切回系统默认")
            self.select_device("")
            self.device_fell_back.emit()

    @Slot(int, str)
    def devices(self, session, data):
        if self.enabled and session == self.session:
            self.input_devices.emit(json.loads(data))

    @Slot(int, str)
    def status(self, session, state):
        if self.enabled and session == self.session:
            logging.info("麦克风状态 %s", state)
            self.state.emit(state)
            if state == "在听" and (self.recognition_ready or getattr(self, "realtime", False)):
                self.capture_ready.emit()

    @Slot(int, int)
    def level(self, session, value):
        if self.enabled and session == self.session:
            self.input_level.emit(value)
            if not self.enrolling:
                monitor.audio_level("input", value)

    @Slot(int, int)
    @Slot(int, int, int)
    def begin(self, session, rate, capture=0):
        if self.enabled and session == self.session and (
                self.enrolling or self.speaker_template or not self.voiceprint_required
                or (self.awaiting_wake and self.desktop_wake_routing and self.friday_open_wake)):
            logging.info("检测到说话")
            # 新的电平起音还不代表有效插话，不能让正在核验的上一句话失效。
            self.stream = []
            self.rate = rate
            self.capture_id = capture
            self.capture_output = self.playback_recent()
            self.endpoint_pause = 0
            self.endpoint_key = None
            self.endpoint_result = None
            self.resumed_after_pause = False
            self.frames = 0
            self.speech_detected = False
            self.vad_buffer = None
            self.vad_consecutive = 0
            self.vad_peak = 0.0
            self.vad_silence = 0
            self.vad_history = None
            self.vad_input = b""
            self.echo_frames = 0
            self.echo_checked = 0
            self.echo_score = 0.0
            self.echo_peak = 0.0
            self.echo_hold = 0
            self.echo_alignment = None
            self.vad_frames = 0
            if self.speech_vad is not None:
                self.speech_vad.reset_states()
            self.state.emit("录音中" if self.enrolling or self.awaiting_wake else "在听")

    @Slot(int, str)
    @Slot(int, str, int)
    @Slot(int, str, int, float)
    def frame(self, session, data, capture=0, level_silence=None):
        if self.stream is None or session != self.session or capture != self.capture_id:
            return
        pcm = base64.b64decode(data)
        if len(pcm) % 2:
            return
        self.stream.append(pcm)
        self.frames += len(pcm) // 2
        self.capture_output |= self.playback_recent()
        desktop_standby = self.awaiting_wake and self.desktop_wake_routing and not self.enrolling
        if not self.enrolling and (not self.awaiting_wake or desktop_standby):
            self.detect_interruption(pcm)
        # 待唤醒的短句不能被持续的环境音拖到普通对话的 30 秒上限。
        if self.frames >= (8 if desktop_standby else 30) * self.rate:
            self.finish_capture(self.endpoint_pause, reason="capture_limit")
        elif level_silence is not None:
            self.quiet(session, level_silence, capture)

    def quiet(self, session, silence, capture):
        if (self.stream is None or session != self.session or capture != self.capture_id or self.enrolling):
            return
        if self.awaiting_wake and self.desktop_wake_routing and self.speech_vad is not None:
            # 环境音可能始终高于网页的电平门槛，待命时也参考人声模型。
            # 未识别人声时留足 1.5 秒再提交，弱声仍有机会进转写。
            if self.speech_detected or self.vad_silence >= 1500:
                silence = max(silence, self.vad_silence)
        elif not self.awaiting_wake and self.speech_vad is not None:
            if not self.speech_detected and silence >= 900 and self.voiceprint_required:
                self.finish_capture(silence, reason="no_voice")
                return
            silence = min(silence, self.vad_silence)
        self.consider_endpoint(silence)

    def consider_endpoint(self, silence):
        if self.stream is None:
            return
        if silence < 260:
            if self.endpoint_pause >= 300:
                self.resumed_after_pause = True
            self.endpoint_key = None
            self.endpoint_result = None
        self.endpoint_pause = silence
        # For active speech, start local ASR during the pause and reuse its text if the user stops.
        spoken_ms = self.frames * 1000 / self.rate - silence
        minimum = 680 if self.awaiting_wake or spoken_ms >= 1650 else 360
        if self.endpoint_result is not None and silence >= minimum:
            if not needs_continuation(self.endpoint_result[0]) or silence >= 1500:
                # Short, uninterrupted turns can use ASR from the quiet period.
                # A long turn or a resumed sentence gets a final pass over every captured frame.
                reuse = self.endpoint_result[0] and spoken_ms < 1650 and not self.resumed_after_pause
                self.finish_capture(silence, self.endpoint_result if reuse else None,
                                    "pause_limit" if silence >= 1500 else "semantic")
                return
        if silence >= 1500:
            self.finish_capture(silence, reason="pause_limit")
            return
        if silence < minimum - 80 or self.endpoint_waiting or self.endpoint_key:
            return
        key = self.endpoint_key = (self.session, self.capture_id, self.frames)
        chunks, rate = self.stream.copy(), self.rate
        self.endpoint_waiting = True

        def probe():
            result = None
            try:
                import numpy as np

                if recognition_lock.acquire(blocking=False):
                    try:
                        samples = np.frombuffer(b"".join(chunks), dtype="<i2").astype(np.float32) / 32768
                        peak = float(np.max(np.abs(samples), initial=0))
                        if 0 < peak < .075:
                            samples *= min(4.0, .075 / peak)
                        started = time.monotonic()
                        text = recognize_utterance(samples, rate)
                        completed = time.monotonic()
                        result = text, completed, (completed - started) * 1000
                    finally:
                        recognition_lock.release()
            except (OSError, RuntimeError, ValueError):
                logging.warning("句尾预识别失败，将继续收音")
            finally:
                self.endpoint_checked.emit(key, result)
        threading.Thread(target=probe, name="语音句尾", daemon=True).start()

    @Slot(object, object)
    def apply_endpoint(self, key, result):
        self.endpoint_waiting = False
        if (key == self.endpoint_key and self.stream is not None
                and key[:2] == (self.session, self.capture_id)):
            if result is None:
                self.endpoint_key = None
                return
            self.endpoint_result = result
            self.consider_endpoint(self.endpoint_pause)

    def remember_output(self, pcm, rate):
        # 只保留真正写进播放器的最近四秒，不把尚未播放的队列当成回声参照。
        if not self.enabled or self.enrolling:
            return
        now = time.monotonic()
        if rate != self.output_rate or now - self.output_at > 5:
            self.output_pcm.clear()
            self.output_samples = 0
            self.echo_alignment = None
        elif now - self.output_at > .2:
            # 句间停顿使样本位置不再连续，但上一句的尾音仍可能正在回到麦克风。
            self.echo_alignment = None
        self.output_rate, self.output_at = rate, now
        self.output_samples += len(pcm) // 4
        self.output_pcm.extend(pcm)
        limit = rate * 4 * 4
        if len(self.output_pcm) > limit:
            del self.output_pcm[:-limit]

    def playback_similarity(self, samples):
        if not self.output_pcm or not self.playback_recent():
            return 0.0
        import numpy as np
        from math import gcd
        from scipy.signal import correlate, resample_poly

        reference = np.frombuffer(self.output_pcm, dtype="<i2").reshape(-1, 2).mean(axis=1)
        divisor = gcd(self.output_rate, 16000)
        reference = resample_poly(reference, 16000 // divisor, self.output_rate // divisor)
        if len(reference) < len(samples):
            return 0.0
        samples = samples - np.mean(samples)
        size = len(samples)
        totals = np.concatenate(([0.0], np.cumsum(reference)))
        squares = np.concatenate(([0.0], np.cumsum(reference * reference)))
        energy = np.maximum(0, squares[size:] - squares[:-size]
                            - (totals[size:] - totals[:-size]) ** 2 / size)
        norms = np.sqrt(energy) * np.linalg.norm(samples)
        scores = abs(correlate(reference, samples, mode="valid", method="fft")) / np.maximum(norms, 1.0)
        best = int(np.argmax(scores))
        value = min(1.0, float(scores[best]))
        start = round((self.output_samples - len(self.output_pcm) // 4) * 16000 / self.output_rate)
        if value >= .85:
            self.echo_alignment = (start + best + size, self.vad_frames)
        elif self.echo_alignment is not None:
            reference_end, capture_end = self.echo_alignment
            expected = reference_end + self.vad_frames - capture_end - size - start
            left, right = max(0, expected - 960), min(len(scores), expected + 961)
            # 同一个人的克隆音色有相似音高，不能拿几秒前的另一字当成当前回声。
            value = min(1.0, float(np.max(scores[left:right], initial=0))) if left < right else 0.0
        return value

    def playback_recent(self):
        return self.output_playing or time.monotonic() - max(self.output_at, self.output_ended_at) <= .8

    def finish_capture(self, tail_ms=0, preliminary=None, reason="silence"):
        # Python 的人声收尾与页面的电平收尾必须一起复位；编号隔离已在桥接队列中的旧帧。
        if self.is_loaded:
            self.page.runJavaScript(f"finishCapture({self.session}, {self.capture_id})")
        self.end(self.session, tail_ms, self.capture_id, preliminary, reason)

    def detect_interruption(self, pcm):
        if self.speech_vad is None:
            return
        try:
            import numpy as np
            from math import gcd
            from scipy.signal import resample_poly

            self.vad_input += pcm
            factor = gcd(self.rate, 16000)
            block = self.rate // factor * 2
            count = len(self.vad_input) // block * block
            samples = np.frombuffer(self.vad_input[:count], dtype="<i2").astype(np.float32)
            self.vad_input = self.vad_input[count:]
            if not len(samples):
                return
            if self.rate != 16000:
                samples = resample_poly(samples, 16000 // factor, self.rate // factor)
            self.vad_buffer = samples if self.vad_buffer is None else np.concatenate((self.vad_buffer, samples))
            while len(self.vad_buffer) >= 480:
                frame, self.vad_buffer = self.vad_buffer[:480], self.vad_buffer[480:]
                self.vad_frames += 480
                self.vad_history = frame if self.vad_history is None else np.concatenate((self.vad_history, frame))[-3840:]
                self.echo_checked += 480
                if len(self.vad_history) >= 3840 and self.echo_checked >= 1440:
                    self.echo_checked = 0
                    self.echo_score = self.playback_similarity(self.vad_history)
                    self.echo_peak = max(self.echo_peak, self.echo_score)
                # 网页的自动增益/降噪会改变回声波形；连续参照比单帧是否高于门槛可靠。
                # 已匹配的回声短暂变形时继续保护 240 ms，真正插话需出现持续的不同人声。
                if self.echo_score >= .55:
                    self.echo_hold = 240
                else:
                    self.echo_hold = max(0, self.echo_hold - 30)
                is_echo = self.echo_hold > 0
                score = float(self.speech_vad.predict(frame, frame_size=480))
                self.vad_peak = max(self.vad_peak, score)
                if is_echo:
                    self.echo_frames += 480
                different_voice = self.echo_score < .35 or not self.playback_recent()
                human = (score >= .5 and not is_echo and different_voice
                         and len(self.vad_history) >= 3840)
                self.vad_consecutive = self.vad_consecutive + 1 if human else 0
                self.vad_silence = 0 if score >= .35 and not is_echo else self.vad_silence + 30
                if self.vad_consecutive >= 3 and not self.speech_detected:
                    self.speech_detected = True
                    if not self.awaiting_wake:
                        self.state.emit("录音中")
                        logging.info("输入片段确认人声，评分 %.3f，播放相关 %.3f，开始插话核验", score, self.echo_score)
                        self.interrupted.emit()
        except Exception:
            self.speech_vad = None
            logging.warning("插话人声检测失败，本段等待完整声纹核验", exc_info=True)

    @Slot(int)
    @Slot(int, float)
    @Slot(int, float, int)
    def end(self, session, tail_ms=0, capture=None, preliminary=None, reason="manual"):
        if (self.stream is None or session != self.session
                or (capture is not None and capture != self.capture_id)):
            return
        chunks, self.stream = self.stream, None
        heard_at = time.monotonic()
        trace = None if self.enrolling else monitor.start_round("desktop", "voice", "device")
        if reason != "no_voice":
            monitor.event(trace, "speech_end_estimated", heard_at - max(0, tail_ms) / 1000)
        monitor.event(trace, "capture_end")
        if reason in {"semantic", "pause_limit", "capture_limit", "no_voice"}:
            monitor.event(trace, reason)
        if not chunks:
            # 空片段说明这次起音只是杂音或插话未成句，释放因它暂停的旧播报。
            if not self.awaiting_wake:
                self.rejected.emit(session, self.capture_id)
            return
        if not (self.enrolling or self.awaiting_wake):
            logging.info("输入片段人声检测 %s，最高分 %.3f",
                         "通过" if self.speech_detected else "未通过", self.vad_peak)
            if self.voiceprint_required and self.speech_vad is not None and not self.speech_detected:
                logging.info("已忽略非对话人声片段：%s，播放相关 %.3f",
                             "播放回声" if self.echo_frames else "未确认人声", self.echo_peak)
                self.state.emit("在听")
                monitor.event(trace, "input_rejected")
                self.rejected.emit(session, self.capture_id)
                return
        if self.calibration_ms:
            if self.frames * 1000 >= self.calibration_ms * self.rate:
                self.calibration_sample.emit(b"".join(chunks), self.rate)
            return
        playback = {"playback_overlap": self.capture_output, "playback_similarity": self.echo_peak,
                    "speech_detected": self.speech_detected if self.speech_vad is not None else None}
        if self.decoding:
            if len(self.pending_decodes) == self.pending_decodes.maxlen:
                logging.warning("待识别语音已排队 %d 句，丢弃最早一句", self.pending_decodes.maxlen)
            self.pending_decodes.append((self.rate, chunks, heard_at, tail_ms, playback, self.capture_id, trace, preliminary))
            logging.info("上一段语音仍在识别，已保留新一句（排队 %d）", len(self.pending_decodes))
            self.state.emit("识别中")
            return
        self.start_decode(self.rate, chunks, heard_at, tail_ms, playback, self.capture_id, trace, preliminary)

    def start_decode(self, rate, chunks, heard_at, tail_ms=0, playback=None, capture=None, trace=None, preliminary=None):
        self.turn += 1
        self.decoding = True
        if self.enrolling:
            logging.info("声纹录音已结束，正在提取特征")
        self.state.emit("识别中")
        self.heard_at = heard_at
        self.timing = {"id": f"{self.session}:{self.turn}", "endpoint": heard_at,
                       "capture": self.capture_id if capture is None else capture,
                       "speech_end": heard_at - max(0, tail_ms) / 1000, **(playback or {})}
        self.timing["monitor"] = trace
        monitor.timing(trace, "tail_ms", max(0, tail_ms))
        logging.info("语音轮次 %s 句尾等待 %.0f ms", self.timing["id"], tail_ms)
        threading.Thread(target=self.decode,
                         args=(self.session, self.turn, rate, chunks, self.speaker_template,
                               self.enrolling, self.awaiting_wake, self.heard_at, trace, preliminary), daemon=True).start()

    def decode(self, session, turn, rate, chunks, template, enrolling, awaiting_wake, heard_at, trace=None, preliminary=None):
        try:
            import numpy as np
            samples = np.frombuffer(b"".join(chunks), dtype="<i2").astype(np.float32) / 32768
            if not enrolling:
                # 仅补偿偏小的唤醒录音，保留相对响度和原有声纹门槛。
                peak = float(np.max(np.abs(samples), initial=0))
                if 0 < peak < .075:
                    gain = min(4.0, .075 / peak)
                    samples *= gain
                    logging.info("收音电平偏低，本机补偿 %.1f 倍", gain)
            seconds = voiced_seconds(samples, rate)
            if awaiting_wake and not enrolling and seconds < MIN_WAKE_VOICE:
                logging.info("唤醒片段有效发声 %.2f 秒，未达到识别长度", seconds)
                monitor.event(trace, "wake_too_short")
                self.decoded.emit(session, turn, "", "", None, 0.0, {})
                return
            desktop_standby = awaiting_wake and self.desktop_wake_routing
            def is_wake(text):
                return (desktop_wake(text) is not None if desktop_standby else wake_command(text) is not None)

            rejected = False
            if session != self.session or turn != self.turn:
                return
            started = time.monotonic()
            if enrolling or preliminary is not None:
                text = "" if enrolling else preliminary[0]
            else:
                with recognition_lock:
                    if session != self.session or turn != self.turn:
                        return
                    started = time.monotonic()
                    text = recognize_utterance(samples, rate)
            if not enrolling:
                queued = 0 if preliminary is not None else (started - heard_at) * 1000
                completed, elapsed = preliminary[1:] if preliminary is not None else (time.monotonic(), (time.monotonic() - started) * 1000)
                monitor.event(trace, "asr_done", completed)
                monitor.timing(trace, "asr_ms", elapsed)
                logging.info("语音轮次 %s:%s 转写 %.0f ms（排队 %.0f ms）", session, turn,
                             elapsed, queued)
                if desktop_standby:
                    text = resolve_desktop_wake(text, samples, rate)
                elif awaiting_wake and not is_wake(text):
                    text = resolve_wake(text, samples, rate)
                if (awaiting_wake and not desktop_standby and not is_wake(text) and self.personal_wake
                        and personal_wake_matches(samples, rate, self.personal_wake)):
                    logging.info("本人录入的 Javis 发音匹配，开始声纹核验")
                    text = "Javis"
                if awaiting_wake and not is_wake(text):
                    logging.info("本机未识别到唤醒词，有效发声 %.2f 秒", seconds)
                    monitor.event(trace, "wake_unmatched")
                    self.decoded.emit(session, turn, "", "待唤醒 · 这句未匹配到唤醒词", None, 0.0, {})
                    return
            wake = desktop_wake(text) if self.desktop_wake_routing and not enrolling else None
            verify_named_wake = desktop_standby or wake is not None
            if wake and wake[0] == "duplex" and self.friday_open_wake and not enrolling:
                logging.info("语音轮次 %s:%s 星期五测试免声纹唤醒", session, turn)
                metrics = speech_rhythm(samples, rate)
                self.decoded.emit(session, turn, text, "", None, seconds,
                                  {**metrics, **wake_audio(samples, rate, wake), "_verify": "unverified"})
                return
            if enrolling or text:
                with speaker_lock:
                    if session != self.session or turn != self.turn:
                        return
                    verification_started = time.monotonic()
                    signature, seconds = speaker_features(
                        samples, rate, enrollment=enrolling, short_wake=(awaiting_wake or verify_named_wake) and not enrolling)
                    if enrolling:
                        self.decoded.emit(session, turn, "", "", signature, seconds, {})
                        return
                    verifiable = template is not None and SPEAKER_MODEL.is_file()
                    if not verifiable and verify_named_wake:
                        self.decoded.emit(session, turn, "", "待唤醒 · 请先录入本人声纹", None, 0.0, {})
                        return
                    if not verifiable:
                        logging.info("声纹模板或模型不可用，本轮跳过核验直接转写")
                    elif signature is not None:
                        threshold = OWNER_MATCH if seconds < MIN_SPEAKER_VOICE else owner_threshold(seconds)
                        score = speaker_score(signature, template)
                        logging.info("语音轮次 %s:%s 声纹核验 %.0f ms", session, turn,
                                     (time.monotonic() - verification_started) * 1000)
                        logging.info("声纹评分 %.3f 阈值 %.2f 有效发声 %.2f 秒",
                                     score, threshold, seconds)
                        if score >= threshold:
                            trusted = signature if seconds >= 1.5 and score >= OWNER_MATCH else None
                            metrics = speech_rhythm(samples, rate)
                            metrics.update(wake_audio(samples, rate, wake))
                            if getattr(self, "archive_owner_audio", False) and not awaiting_wake:
                                metrics["_archive_pcm"] = (b"".join(chunks), rate)
                            self.decoded.emit(session, turn, text, "", trusted, seconds, {**metrics, "_verify": "matched"})
                            return
                        if not (self.voiceprint_required or verify_named_wake):
                            logging.info("声纹软校验未通过（未拦截），照常转写")
                            metrics = speech_rhythm(samples, rate)
                            self.decoded.emit(session, turn, text, "", None, seconds, {**metrics, "_verify": "unmatched"})
                            return
                        control = wake_command(text)
                        normalized = "".join(ch for ch in (text if control is None else control).casefold() if ch.isalnum())
                        # 只补核当前对话的短播报指令。原始声纹门槛不变，也不扩展到桌面命令或审批。
                        if (not awaiting_wake and not verify_named_wake and MIN_SPEAKER_VOICE <= seconds < .9 and score >= .30
                                and normalized in SHORT_REPLY_CONTROLS and self.session_owner is not None
                                and time.monotonic() - self.session_owner_at <= 120):
                            recent_score = speaker_score(signature, self.session_owner)
                            logging.info("短播报指令声纹复核：已录 %.3f，本轮 %.3f，阈值 %.2f",
                                         score, recent_score, threshold)
                            if recent_score >= threshold:
                                metrics = speech_rhythm(samples, rate)
                                self.decoded.emit(session, turn, text, "", None, seconds, {**metrics, "_verify": "matched"})
                                return
                    if verifiable and (self.voiceprint_required or verify_named_wake):
                        logging.info("语音未通过声纹核验，有效发声 %.2f 秒", seconds)
                        rejected = True
                    elif verifiable:
                        logging.info("声纹软校验未取到特征（未拦截），照常转写，有效发声 %.2f 秒", seconds)
                    if not rejected:
                        metrics = speech_rhythm(samples, rate)
                        self.decoded.emit(session, turn, text, "", None, seconds, {**metrics, "_verify": "unverified"})
                        return
            self.decoded.emit(session, turn, "", "声纹未通过，请再说一次" if rejected else "", None, 0.0,
                              {"_verify": "unmatched"} if rejected else {})
        except Exception:
            logging.exception("本机语音识别或声纹核验失败")
            monitor.event(trace, "asr_error")
            self.decoded.emit(session, turn, "", "语音识别失败，请重说", None, 0.0, {})

    def deliver(self, session, turn, text, error, signature, seconds, metrics):
        if not self.enabled or session != self.session or turn != self.turn:
            return
        if result := metrics.get("_verify"):
            monitor.voiceprint_result(result)
            monitor.event(self.timing.get("monitor"), "speaker_" + result)
        self.decoding = False
        self.state.emit("录音中" if self.stream is not None else error or "在听")
        if self.enrolling and not error:
            self.voice_sample.emit(signature, seconds)
        elif text:
            if clip := metrics.pop("_archive_pcm", None):
                self.timing["archive_pcm"] = clip
            if pcm := metrics.pop("_wake_pcm", None):
                self.timing["wake_pcm"] = pcm
            self.timing["voice_metrics"] = {**metrics, "playback_overlap": bool(self.timing.get("playback_overlap"))}
            if signature is not None and not self.timing.get("playback_overlap"):
                self.session_owner = signature.copy()
                self.session_owner_at = time.monotonic()
                logging.info("本轮本人声纹参照已更新，仅保留在当前麦克风会话")
            self.heard.emit(text, seconds)
        else:
            monitor.event(self.timing.get("monitor"), "input_rejected" if error else "asr_no_text")
            # 核验结果只释放对应片段的暂停，不等待后续杂音结束，也不释放新的真实插话。
            self.rejected.emit(session, self.timing.get("capture", self.capture_id))
        if self.pending_decodes:
            self.start_decode(*self.pending_decodes.popleft())

    def suspend_capture(self):
        if not self.enabled or self.capture_suspended:
            return False
        monitor.clear_audio_level("input")
        self.capture_suspended = True
        self.session += 1
        self.stream = None
        self.decoding = False
        self.pending_decodes.clear()
        self.input_level.emit(0)
        if self.is_loaded:
            self.page.runJavaScript(f"stop({self.session})")
        else:
            self.capture_released.emit()
        return True

    @Slot(int)
    def captureReleased(self, session):
        if self.enabled and self.capture_suspended and session == self.session:
            self.capture_released.emit()

    @Slot(int, str)
    def captureReleaseFailed(self, session, error):
        if self.enabled and self.capture_suspended and session == self.session:
            self.capture_release_failed.emit(error)

    def resume_capture(self):
        if self.enabled and self.capture_suspended:
            self.capture_suspended = False
            if self.is_loaded:
                self.start_capture()

    def set_output_playing(self, playing):
        if self.output_playing and not playing:
            self.output_ended_at = time.monotonic()
        self.output_playing = playing
        if self.is_loaded:
            self.page.runJavaScript(f"setExternalPlayback({json.dumps(playing)})")

    def play_ready_tone(self, device_label, volume):
        if self.enabled and self.is_loaded and self.awaiting_wake and not self.enrolling:
            self.page.runJavaScript(
                f"playReadyTone({self.session}, {json.dumps(device_label)}, {volume})")

    def play_output(self, content, device_label, marker=None, volume=1.0):
        if not self.enabled or not self.is_loaded or self.capture_suspended:
            return False
        self.playback_revision += 1
        revision, session = self.playback_revision, self.session
        self.playback_active, self.playback_began, self.playback_paused = True, False, False
        self.playback_marker = marker
        payload = base64.b64encode(content).decode("ascii")
        self.page.runJavaScript(f"playOutput({session}, {revision}, {json.dumps(payload)}, {json.dumps(device_label)}, {volume})")
        logging.info("常开播报使用同会话回声消除，设备 %s", device_label or "系统默认")
        def check_started():
            if (self.playback_active and not self.playback_began and not self.playback_paused
                    and revision == self.playback_revision
                    and session == self.session):
                self.playbackFailed(session, revision, "等待播放时钟启动超时")
        QTimer.singleShot(2500, check_started)
        return True

    def pause_output(self):
        if self.playback_active and self.is_loaded:
            self.playback_paused = True
            revision, started = self.playback_revision, time.monotonic()
            def paused(accepted):
                if accepted and self.playback_paused and revision == self.playback_revision:
                    logging.info("同会话暂停已在音频页面生效 %s:%s，桥接耗时 %.0f ms",
                                 self.session, revision, (time.monotonic() - started) * 1000)
            self.page.runJavaScript(f"pauseOutput({revision})", paused)

    def resume_output(self):
        if self.playback_active and self.is_loaded:
            self.playback_paused = False
            self.page.runJavaScript(f"resumeOutput({self.playback_revision})")

    def stop_output(self):
        self.playback_revision += 1
        self.playback_active = False
        self.playback_paused = False
        self.playback_marker = None
        self.set_output_playing(False)
        if self.is_loaded:
            self.page.runJavaScript("stopOutput()")

    @Slot(int, int, int)
    def outputLevel(self, session, revision, value):
        if (session == self.session and revision == self.playback_revision
                and self.playback_active and not self.playback_paused):
            monitor.audio_level("output", value)

    @Slot(int, int)
    def playbackStarted(self, session, revision):
        if (self.enabled and session == self.session and revision == self.playback_revision
                and self.playback_active and not self.playback_began):
            self.playback_began = True
            self.output_started.emit(self.playback_marker)

    @Slot(int, int)
    def playbackFinished(self, session, revision):
        if self.enabled and session == self.session and revision == self.playback_revision and self.playback_active:
            self.playback_active = False
            logging.info("同会话播报片段已完成 %s:%s", session, revision)
            self.output_finished.emit()

    @Slot(int, int, str)
    def playbackFailed(self, session, revision, error):
        if self.enabled and session == self.session and revision == self.playback_revision and self.playback_active:
            self.stop_output()
            self.set_output_playing(False)
            logging.warning("同会话播报失败：%s", error)
            self.output_failed.emit(error)

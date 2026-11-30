"""Local CosyVoice client and its separate Python worker."""

import base64
from fractions import Fraction
from io import BytesIO
import json
import logging
import mmap
from collections import OrderedDict
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
import shutil
import sys
import threading
from time import monotonic
import wave
from uuid import uuid4

from desktop_runtime import clone_runtime, worker_script


PREVIEW_TEXTS = ("我在。你今天想聊点什么？", "行，我先帮你打开计算器。你想算哪一笔？")
CLONE_LOW_CUT_HZ = 65
PHRASE_TIMEOUT = 12
MODEL_TIMEOUT = 90


def wav_bytes(samples, rate):
    import numpy as np

    samples = np.asarray(samples).reshape(-1)
    if not len(samples) or not np.all(np.isfinite(samples)):
        raise ValueError("没有有效的音频")
    pcm = np.clip(np.rint(samples * 32768), -32768, 32767).astype("<i2")
    output = BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframes(pcm.tobytes())
    return output.getvalue()


def read_reference(path, start, duration, cancelled=None):
    if Path(path).suffix.lower() in {".mp4", ".mov"}:
        return read_video_reference(path, start, duration, cancelled)
    import soundfile

    with soundfile.SoundFile(path) as source:
        if not 8000 <= source.samplerate <= 192000 or not 1 <= source.channels <= 8:
            raise ValueError("录音采样率或声道数不受支持")
        rate = source.samplerate
        offset = round(start * rate)
        if offset >= len(source):
            raise ValueError("片段起点超过了录音长度")
        source.seek(offset)
        data = source.read(round(duration * rate), dtype="float32", always_2d=True)
    return reference_audio(data.mean(axis=1), rate)


def read_video_reference(path, start, duration, cancelled):
    import numpy as np

    bundled = Path(__file__).with_name("media") / "ffmpeg.exe"
    executable = str(bundled) if bundled.is_file() else shutil.which("ffmpeg")
    if not executable:
        raise ValueError("找不到本机视频解码组件。请检查安装，或导入音频文件。")
    command = [executable, "-nostdin", "-v", "error", "-protocol_whitelist", "file",
               "-ss", str(start), "-i", str(Path(path).resolve()), "-t", str(duration),
               "-map", "0:a:0", "-vn", "-sn", "-dn", "-ac", "1", "-ar", "16000",
               "-f", "s16le", "pipe:1"]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          creationflags=subprocess.CREATE_NO_WINDOW) as process:
        deadline = monotonic() + 25
        while True:
            try:
                audio, error = process.communicate(timeout=.2)
                break
            except subprocess.TimeoutExpired:
                if (cancelled and cancelled()) or monotonic() >= deadline:
                    process.kill()
                    process.communicate()
                    raise TimeoutError("视频片段读取已取消或超时")
        if process.returncode:
            if b"matches no streams" in error:
                raise ValueError("这个视频没有可用音轨。")
            raise ValueError("视频音轨读取失败，请换一个片段或文件。")
    samples = np.frombuffer(audio, dtype="<i2").astype(np.float32) / 32768
    return reference_audio(samples, 16000)


def reference_audio(samples, rate):
    import numpy as np
    from scipy.signal import resample_poly

    if len(samples) < 3 * rate:
        raise ValueError("所选片段太短，至少需要 3 秒")
    if not np.all(np.isfinite(samples)):
        raise ValueError("录音包含无效采样")
    ratio = Fraction(16000, rate)
    samples = resample_poly(samples, ratio.numerator, ratio.denominator).astype(np.float32)
    frame = 320
    blocks = samples[:len(samples) // frame * frame].reshape(-1, frame)
    rms = np.sqrt(np.mean(blocks ** 2, axis=1))
    strong_level = float(np.quantile(rms, .95))
    if strong_level < .001:
        raise ValueError("录音音量太低或没有可用的声音")
    active = np.flatnonzero(rms >= max(.0008, strong_level * .10))
    if len(active) < 75:
        raise ValueError("录到的有效声音太短，请连续自然说几句再试听")
    start = max(0, (int(active[0]) - 8) * frame)
    end = min(len(samples), (int(active[-1]) + 11) * frame)
    if end - start < 48000:
        start = max(0, min(start, end - 48000, len(samples) - 48000))
        end = max(end, start + 48000)
    samples = samples[start:end].copy()
    # 只补电平，不改音高或停顿，也不让峰值削波。
    peak = float(np.max(np.abs(samples)))
    samples *= min(6.0, max(1.0, .06 / strong_level), .9 / peak)
    return wav_bytes(samples, 16000), samples


def join_preview(clips):
    output = BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
        for index, clip in enumerate(clips):
            with wave.open(BytesIO(clip), "rb") as source:
                if (source.getnchannels(), source.getsampwidth(), source.getframerate()) != (1, 2, 48000):
                    raise ValueError("试听音频格式不匹配")
                if index:
                    wav.writeframes(b"\x00" * 38400)
                wav.writeframes(source.readframes(source.getnframes()))
    return output.getvalue()


def prepare_clone_playback(content, text, *, noise_reduction, pause_ms=None):
    from voice import prepare_speech_wav
    import numpy as np

    wav = prepare_speech_wav(content, noise_reduction=noise_reduction, low_cut_hz=CLONE_LOW_CUT_HZ)
    with wave.open(BytesIO(wav), "rb") as source:
        rate = source.getframerate()
        samples = np.frombuffer(source.readframes(source.getnframes()), dtype="<i2")
    frame = rate // 100
    blocks = samples[:len(samples) // frame * frame].reshape(-1, frame).astype(np.float32)
    if not blocks.size:
        return wav
    rms = np.sqrt(np.mean(blocks ** 2, axis=1))
    voiced = np.flatnonzero(rms >= max(45, float(np.max(rms)) * .014))
    if not voiced.size:
        return wav

    # 保留短的字间间隔，只拉开已经存在的停顿，避免在发音中途切断。
    parts = []
    start = 0
    for left, right in zip(voiced[:-1], voiced[1:]):
        gap = int(right - left - 1)
        if gap < 11:
            continue
        # 去掉长停顿中间的静音，或者在中间补一点，保留两端原有过渡。
        desired = (min(35, max(14, round(pause_ms / 10))) if pause_ms is not None
                   else min(30, max(16, gap + 3)))
        adjustment = (desired - gap) * frame
        center = (int(left + right + 1) * frame) // 2
        if adjustment < 0:
            parts.append(samples[start:center + adjustment // 2])
            start = center - adjustment // 2
        elif adjustment > 0:
            parts.extend((samples[start:center], np.zeros(adjustment, dtype=np.int16)))
            start = center
    trailing = len(samples) - (int(voiced[-1]) + 1) * frame
    terminal_pause = 16 if text.rstrip().endswith(("。", "？", "！", ".", "?", "!")) else 9
    padding = max(0, terminal_pause * frame - trailing)
    if not parts and not padding:
        return wav
    parts.extend((samples[start:], np.zeros(padding, dtype=np.int16)))
    return wav_bytes(np.concatenate(parts).astype(np.float32) / 32768, rate)


def prepare_clone_chunk(content, state, *, final, text, noise_reduction):
    """每段话共享滤波与重采样状态，只在真正句尾补停顿。"""
    import numpy as np
    from scipy.signal import resample_poly, sosfilt
    from voice import speech_output_filter, limit_speech_peaks

    if content:
        with wave.open(BytesIO(content), "rb") as source:
            rate = state["rate"] = source.getframerate()
            samples = np.frombuffer(source.readframes(source.getnframes()), dtype="<i2").astype(np.float32)
    else:
        rate = state.get("rate", 24000)
        samples = np.empty(0, np.float32)
    state["raw"] = np.concatenate((state.get("raw", np.empty(0, np.float32)), samples))
    if not state["raw"].size:
        return b""
    ratio = Fraction(48000, rate)
    all_samples = resample_poly(state["raw"], ratio.numerator, ratio.denominator)
    # 保留重采样 FIR 尾部，下块到达后再输出，避免块边界的补零伪影。
    end = len(all_samples) if final else max(0, len(all_samples) - 64)
    start = state.get("produced", 0)
    samples = all_samples[start:end].copy()
    state["produced"] = end
    if not samples.size:
        return b""
    if noise_reduction:
        sos = speech_output_filter(CLONE_LOW_CUT_HZ)
        samples, state["zi"] = sosfilt(sos, samples, zi=state.get("zi", np.zeros((len(sos), 2))))
        limit_speech_peaks(samples.reshape(-1, 1), ceiling=13000, block=480)
    if not state.get("started"):
        active = np.flatnonzero(np.abs(samples) >= 100)
        trim = min(max(0, int(active[0]) - 1920), 14400) if active.size else 0
        samples = samples[trim:]
        fade = min(384, len(samples))
        samples[:fade] *= np.linspace(0, 1, fade)
        state["started"] = True
    if final:
        fade = min(384, len(samples))
        samples[-fade:] *= np.linspace(1, 0, fade)
        active = np.flatnonzero(np.abs(samples) >= 100)
        trailing = len(samples) - int(active[-1]) - 1 if active.size else len(samples)
        pause = 7680 if text.rstrip().endswith(tuple("。！？.!?")) else 4320
        samples = np.concatenate((samples, np.zeros(max(0, pause - trailing))))
    return wav_bytes(samples / 32768, 48000)


class CloneSpeech:
    def __init__(self, reference, transcript):
        self.reference = reference
        self.transcript = transcript
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.process = None
        self.pending = False
        self.ready = False
        self.generated = False
        self.request_id = 0
        self.audio_cache = OrderedDict()
        self.cache_lock = threading.Lock()
        from core import speech_units
        from voice import speech_rhythm
        import numpy as np
        with wave.open(BytesIO(reference), "rb") as source:
            samples = np.frombuffer(source.readframes(source.getnframes()), dtype="<i2").astype(np.float32) / 32768
            rhythm = speech_rhythm(samples, source.getframerate())
        self.reference_pace = speech_units(transcript) / max(1, rhythm.get("span_seconds", 0))

    def close(self):
        self.closed.set()
        self.stop_process()
        with self.cache_lock:
            self.audio_cache.clear()

    def stop_process(self):
        self.ready = False
        self.generated = False
        self.pending = False
        process = self.process
        if process and process.poll() is None:
            try:
                # Windows venv 启动器可能另起 Python 子进程，只停父进程会留下模型。
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=subprocess.CREATE_NO_WINDOW, timeout=3)
                process.wait(timeout=1)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                process.kill()
            except OSError:
                process.terminate()
        if process and process.stdin:
            try:
                process.stdin.close()
            except (OSError, ValueError):
                pass
        self.process = None

    @staticmethod
    def read_replies(process, replies):
        try:
            for line in process.stdout:
                if line.startswith("JARVIS_CLONE "):
                    replies.put(json.loads(line.removeprefix("JARVIS_CLONE ")))
        finally:
            replies.put(None)
            process.stdout.close()

    def receive(self, deadline, cancelled, on_chunk=None):
        while not self.closed.is_set() and not cancelled():
            remaining = deadline - monotonic()
            if remaining <= 0:
                self.stop_process()
                raise TimeoutError("克隆音色合成超时")
            try:
                reply = self.replies.get(timeout=min(remaining, .05))
            except Empty:
                continue
            if reply is None:
                self.pending = False
                self.ready = False
                if self.closed.is_set() or cancelled():
                    return None
                raise RuntimeError("克隆语音进程已退出")
            if reply.get("id") != self.request_id:
                continue
            if "seq" in reply:
                if reply["seq"] != self.next_sequence:
                    self.stop_process()
                    raise RuntimeError("克隆音频分块顺序异常")
                self.next_sequence += 1
            if "error" not in reply and "audio" in reply and on_chunk is not None:
                on_chunk(base64.b64decode(reply["audio"], validate=True), bool(reply.get("done")))
            elif "error" not in reply and reply.get("done") and on_chunk is not None:
                on_chunk(b"", True)
            if not reply.get("done", True):
                continue
            self.pending = False
            return reply
        return None

    def request(self, request, timeout, cancelled=lambda: False, on_chunk=None):
        queued_at = monotonic()
        deadline = queued_at + timeout
        while not self.closed.is_set() and not cancelled():
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("等待克隆语音进程超时")
            if self.lock.acquire(timeout=min(remaining, .05)):
                break
        else:
            return None
        try:
            acquired_at = monotonic()
            if self.closed.is_set() or cancelled():
                return None
            if not self.process or self.process.poll() is not None:
                self.ready = False
                self.generated = False
                if request["action"] != "prepare":
                    raise RuntimeError("克隆音色正在准备或进程已退出")
                runtime, python, model = clone_runtime()
                if not python.is_file() or not (model / "cosyvoice2.yaml").is_file():
                    raise RuntimeError("找不到本机 CosyVoice2 环境或模型")
                if self.process:
                    self.process.stdin.close()
                # 每个模型进程独享一字节取消信号；必须排空上一条回复后才可复位。
                cancel_name = "Local\\JarvisClone-" + uuid4().hex
                self.cancel_signal = mmap.mmap(-1, 1, tagname=cancel_name)
                self.process = subprocess.Popen(
                    [str(python), "-u", str(worker_script("clone_speech.py")), "--worker"],
                    cwd=runtime, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, encoding="utf-8",
                    env={**os.environ, "JARVIS_CLONE_CANCEL": cancel_name, "JARVIS_COSY_ROOT": str(runtime),
                         "JARVIS_COSY_MODEL": str(model), "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
                         "OMP_NUM_THREADS": "4", "MKL_NUM_THREADS": "4"},
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                if self.closed.is_set():
                    self.stop_process()
                    return None
                self.replies = Queue()
                self.pending = False
                threading.Thread(target=self.read_replies, args=(self.process, self.replies), daemon=True).start()
            if self.pending and self.receive(deadline, cancelled) is None:
                return None
            drained_at = monotonic()
            if request["action"] == "prepare" and self.ready:
                return {}
            if self.closed.is_set() or cancelled():
                return None
            self.request_id += 1
            self.cancel_signal[0] = 0
            self.next_sequence = 0
            request = {**request, "id": self.request_id}
            try:
                self.process.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
                self.process.stdin.flush()
            except (OSError, ValueError) as error:
                self.stop_process()
                if self.closed.is_set() or cancelled():
                    return None
                raise RuntimeError("克隆语音进程通信中断") from error
            self.pending = True
            sent_at = monotonic()
            try:
                reply = self.receive(deadline, cancelled, on_chunk)
            finally:
                if self.pending and request["action"] == "speech":
                    self.cancel_signal[0] = 1
            if reply is None:
                return None
            if "error" in reply:
                raise RuntimeError(reply["error"])
            if request["action"] == "prepare":
                self.ready = True
            else:
                if reply.get("audio") or reply.get("seq", 0) > 0:
                    self.generated = True
                logging.info("克隆请求 #%s 排队 %.0f ms，等待旧片段 %.0f ms，合成通信 %.0f ms",
                             self.request_id, (acquired_at - queued_at) * 1000,
                             (drained_at - acquired_at) * 1000, (monotonic() - sent_at) * 1000)
            return reply
        finally:
            self.lock.release()

    def prepare(self, cancelled=lambda: False):
        if self.ready and self.process.poll() is None:
            return True
        request = {"action": "prepare", "audio": base64.b64encode(self.reference).decode("ascii"),
                   "transcript": self.transcript}
        return self.request(request, MODEL_TIMEOUT, cancelled) is not None

    def wav(self, text, mood, cancelled=lambda: False, *, pace=1.0, on_chunk=None, timeout=PHRASE_TIMEOUT):
        key = (text, mood, round(pace, 4))
        if self.closed.is_set() or cancelled():
            return b""
        if on_chunk is None:
            with self.cache_lock:
                cached = self.audio_cache.get(key)
                if cached:
                    self.audio_cache.move_to_end(key)
                    logging.info("克隆播报命中本轮音色缓存，%s 字", len(text))
                    return b"" if cancelled() else cached
        reply = self.request({"action": "speech", "text": text, "mood": mood, "pace": pace,
                              "stream": on_chunk is not None}, timeout, cancelled, on_chunk)
        if on_chunk is not None:
            return b""
        content = base64.b64decode(reply["audio"], validate=True) if reply else b""
        if content and not cancelled() and not self.closed.is_set():
            with self.cache_lock:
                if self.closed.is_set() or cancelled():
                    return b""
                self.audio_cache[key] = content
                self.audio_cache.move_to_end(key)
                while len(self.audio_cache) > 64 or sum(map(len, self.audio_cache.values())) > 12 * 1024 * 1024:
                    self.audio_cache.popitem(last=False)
        return content


def worker_model(cancel_signal):
    COSY_ROOT = Path(os.environ["JARVIS_COSY_ROOT"])
    for path in (COSY_ROOT, COSY_ROOT / "stubs", COSY_ROOT / "third_party" / "Matcha-TTS"):
        sys.path.insert(0, str(path))
    # Use the built-in frontend without downloading optional text resources.
    sys.modules["wetext"] = None
    sys.modules["ttsfrd"] = None
    # WORLD is only imported by the training helpers.
    from types import ModuleType
    sys.modules.setdefault("pyworld", ModuleType("pyworld"))

    import onnxruntime
    import soundfile
    import torch
    import torchaudio

    inference_session = onnxruntime.InferenceSession

    def cpu_session(*args, **kwargs):
        kwargs["providers"] = ["CPUExecutionProvider"]
        return inference_session(*args, **kwargs)

    onnxruntime.InferenceSession = cpu_session
    import cosyvoice.cli.frontend as frontend
    from cosyvoice.cli.cosyvoice import AutoModel

    def load_wav(source, target_rate, min_sr=16000):
        source.seek(0)
        data, rate = soundfile.read(source, dtype="float32", always_2d=True)
        speech = torch.from_numpy(data.mean(axis=1)).unsqueeze(0)
        return torchaudio.functional.resample(speech, rate, target_rate) if rate != target_rate else speech

    frontend.load_wav = load_wav
    model = AutoModel(model_dir=os.environ["JARVIS_COSY_MODEL"], fp16=torch.cuda.is_available())
    # 此进程只接收整句文本。正常耗尽生成器，让 CosyVoice 自己回收本句的状态。
    infer_tokens = model.model.llm.inference
    render_audio = model.model.token2wav

    def tokens(**kwargs):
        if not cancel_signal[0]:
            for token in infer_tokens(**kwargs):
                if cancel_signal[0]:
                    break
                yield token

    def render(**kwargs):
        if cancel_signal[0]:
            # 上游用样本数计算 RTF，因此保留一帧；取消后的音频不会发给播放器。
            return torch.zeros(1, 1)
        return render_audio(**kwargs)

    model.model.llm.inference = tokens
    model.model.token2wav = render
    return model


def worker():
    from contextlib import redirect_stdout

    protocol = sys.stdout
    sys.stdin.reconfigure(encoding="utf-8")
    protocol.reconfigure(encoding="utf-8")
    cancel_signal = mmap.mmap(-1, 1, tagname=os.environ["JARVIS_CLONE_CANCEL"], access=mmap.ACCESS_READ)
    model = None
    with redirect_stdout(sys.stderr):
        for line in sys.stdin:
            request = {}
            try:
                request = json.loads(line)
                if request["action"] == "prepare":
                    if model is None:
                        model = worker_model(cancel_signal)
                    reference = BytesIO(base64.b64decode(request.pop("audio"), validate=True))
                    if not model.add_zero_shot_spk(request.pop("transcript"), reference, "jarvis"):
                        raise ValueError("参考音色提取失败")
                    reference.close()
                    reply = {}
                else:
                    import numpy as np

                    speed = {"温和": .96, "简洁": 1.06}.get(request["mood"], 1.0) * request.get("pace", 1.0)
                    streaming = bool(request.get("stream"))
                    # CosyVoice2 在流式推理中会修改此值；每句话必须从原始窗口开始。
                    model.model.token_hop_len = 25
                    if streaming:
                        sequence = 0
                        for item in model.inference_zero_shot(
                                request["text"], "", "", zero_shot_spk_id="jarvis", stream=True, speed=1.0):
                            if cancel_signal[0]:
                                continue
                            audio = wav_bytes(item["tts_speech"].detach().cpu().numpy().reshape(-1), model.sample_rate)
                            # 各块立即发送；最后另发结束消息，由主进程完成句尾处理。
                            print("JARVIS_CLONE " + json.dumps({"id": request["id"], "seq": sequence,
                                  "audio": base64.b64encode(audio).decode("ascii"), "done": False}),
                                  file=protocol, flush=True)
                            sequence += 1
                        reply = {"seq": sequence}
                        print("JARVIS_CLONE " + json.dumps({**reply, "id": request["id"], "done": True}),
                              file=protocol, flush=True)
                        continue
                    chunks = [item["tts_speech"].detach().cpu().numpy().reshape(-1)
                              for item in model.inference_zero_shot(
                                  request["text"], "", "", zero_shot_spk_id="jarvis", stream=False, speed=speed)]
                    if cancel_signal[0]:
                        reply = {"cancelled": True}
                    else:
                        audio = wav_bytes(np.concatenate(chunks), model.sample_rate)
                        reply = {"audio": base64.b64encode(audio).decode("ascii")}
            except Exception as error:
                reply = {"error": f"本机 CosyVoice2 处理失败（{type(error).__name__}）"}
            print("JARVIS_CLONE " + json.dumps({**reply, "id": request.get("id"), "done": True}, ensure_ascii=False),
                  file=protocol, flush=True)


if __name__ == "__main__" and sys.argv[1:] == ["--worker"]:
    worker()

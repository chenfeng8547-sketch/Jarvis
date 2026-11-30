import base64
import json
import logging
import re
from functools import lru_cache
from desktop_runtime import APP_FILES as RESOURCE_ROOT
from pathlib import Path
from desktop_runtime import speech_models


RATE = 16000


MODEL_DIR = speech_models() / "sherpa-onnx-streaming-zipformer-zh-14M-2023-02-23"
BILINGUAL_DIR = MODEL_DIR.with_name("sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20")
SENSEVOICE_DIR = MODEL_DIR.with_name("sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17")
TTS_DIR = MODEL_DIR.parent / "kokoro-multi-lang-v1_1"
TTS_VOICE = 101
GENTLEMAN_DIR = TTS_DIR.with_name("kokoro-int8-multi-lang-v1_0")
SPEAKER_MODEL = MODEL_DIR.parent / "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"
SPEAKER_MODEL_ID = f"{SPEAKER_MODEL.name}:f682b514c05d947e"
OWNER_MATCH = 0.60
ENGLISH_WAKE_MATCH = 0.30
MIN_WAKE_VOICE = .24
MIN_SPEAKER_VOICE = .36
WAKE_NAME = r"(?:贾维斯|(?i:jarvis|jrvis|javis)(?![A-Za-z0-9_]))"
OPENCLAW_WAKE_NAME = r"(?:(?i:open[\s-]*cl(?:aw|oud))(?![A-Za-z0-9_])|桌面备用)"
PERSONAL_VOICE_ROUTES = {"personal", "personal_offline"}


def wake_command(text):
    match = re.match(
        r"^[\s，,。！？!?“\"]*(?:(?:嘿|嗨|(?i:hey))[\s，,]*)?(?:请)?(?:切换到?\s*|进入\s*)?"
        + WAKE_NAME +
        r"[\s，,。.！？!?、：:”\"]*", text)
    return text[match.end():].strip() if match else None


def digital_wake(text):
    match = re.fullmatch(r"\s*(?:(?:" + WAKE_NAME + r"|星期五)[，,：:\s]*)?"
                         r"(?:请)?(?:切换到?|进入)?(在线|离线)?数字生命(?:模式)?"
                         r"(?:[，,：:]\s*(.+?)|[。！？!?.\s]*)", text)
    if match:
        return ("personal_offline" if match[1] == "离线" else "personal"), (match[2] or "").strip()
    return None


def openclaw_utterance(text):
    match = re.match(r"^[\s，,。！？!?“\"]*(?:(?:那|好的?|(?i:alright|ok)\b)[\s，,]*)?"
                     r"(?:请)?(?:(?:用|让|切换到?|换成?|打开|启动)\s*)?"
                     + OPENCLAW_WAKE_NAME + r"[\s，,。.！？!?、：:\"”]*", text)
    if not match:
        return None
    body = text[match.end():].strip()
    return re.sub(r"^" + OPENCLAW_WAKE_NAME + r"[\s，,。.！？!?、：:\"”]*", "", body, count=1)


def openclaw_wake(text):
    if re.fullmatch(r"\s*画\s+open[\s-]+cloud[\s.。！!]*", text, re.I):
        return "openclaw", ""
    body = openclaw_utterance(text)
    if body is None:
        return None
    if body.strip("。！？!? .") in {"", "打开", "启动"}:
        return "openclaw", ""
    if re.match(r"^(?:请|帮我|再|继续|\s)*(?:查?看|观察|点|展开|打开(?:文件|查看|帮助)|接手|接管)", body):
        return "openclaw", body
    return None


def desktop_wake(text):
    """从桌面待命转写中识别点名和同一句里的指令。"""
    if mode := digital_wake(text):
        return mode
    if mode := openclaw_wake(text):
        return mode
    friday = re.match(r"^[\s，,。！？!?“\"]*(?:(?:请)?(?:切换到?|换回?|回到|切回)\s*)?"
                      r"星期五(?=$|[\s，,。.！？!?、：:]|请|帮我|打开|点|你好|在吗|给我|讲(?:个|一个|一下|点))(.*)$", text)
    if friday:
        body = friday[1].lstrip(" ，,。.！？!?、：:").strip()
        body = re.sub(r"^星期五(?=[\s，,。.！？!?、：:]|在吗|你好|$)[\s，,。.！？!?、：:]*", "", body)
        if not re.match(r"^(?:的|是|下午|上午|晚上|早上|中午|凌晨|见|我会|我有|有空|不见|天气)", body):
            return "duplex", body
    personal = wake_command(text)
    return ("personal", personal) if personal is not None else None


WAKE_STANDBY = {"待机", "回到待机", "进入待机", "先待机", "下次再聊", "结束对话", "停止对话", "先到这吧", "先到这里", "再见"}


def transducer_files(directory):
    def model(component):
        files = sorted(directory.glob(f"{component}*.onnx"))
        if not files:
            raise FileNotFoundError(f"缺少语音识别模型 {component}")
        return str(next((file for file in files if ("int8" in file.name) == (component != "decoder")), files[0]))

    return {component: model(component) for component in ("encoder", "decoder", "joiner")}


@lru_cache(maxsize=1)
def bilingual_wake_recognizer():
    import sherpa_onnx

    if not BILINGUAL_DIR.is_dir():
        return None
    return sherpa_onnx.OnlineRecognizer.from_transducer(
        tokens=str(BILINGUAL_DIR / "tokens.txt"), **transducer_files(BILINGUAL_DIR),
        num_threads=2, sample_rate=RATE, feature_dim=80, decoding_method="modified_beam_search",
    )


def bilingual_wake_text(samples, rate):
    import numpy as np

    recognizer = bilingual_wake_recognizer()
    if recognizer is None:
        return None
    stream = recognizer.create_stream()
    stream.accept_waveform(rate, samples)
    stream.accept_waveform(rate, np.zeros(rate // 4, dtype=np.float32))
    stream.input_finished()
    while recognizer.is_ready(stream):
        recognizer.decode_stream(stream)
    return recognizer.get_result(stream).strip()


def normalize_transcript(text):
    text = re.sub(r"(?<![A-Za-z])(?:python|pyython)(?![A-Za-z])", "Python", text, flags=re.I)
    return re.sub(r"(?<![A-Za-z])giwork[ -]+tree(s?)(?![A-Za-z])", r"Git worktree\1", text, flags=re.I)


@lru_cache(maxsize=1)
def speaker_extractor():
    import sherpa_onnx

    if not SPEAKER_MODEL.is_file():
        raise FileNotFoundError("缺少本机声纹模型")
    config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=str(SPEAKER_MODEL), num_threads=2, provider="cpu")
    return sherpa_onnx.SpeakerEmbeddingExtractor(config)


def speaker_features(samples, rate, *, enrollment=False, short_wake=False):
    import numpy as np

    width = rate // 50
    complete = len(samples) // width * width
    if not complete:
        return None, 0.0
    frames = samples[:complete].reshape(-1, width)
    energy = np.sqrt(np.mean(frames * frames, axis=1))
    voiced = np.flatnonzero(energy >= max(.003, float(energy.max()) * .04))
    seconds = len(voiced) * width / rate
    minimum = MIN_WAKE_VOICE if short_wake else MIN_SPEAKER_VOICE
    if seconds < (1.0 if enrollment else minimum):
        return None, seconds
    start = max(0, (int(voiced[0]) - 3) * width)
    end = min(len(samples), (int(voiced[-1]) + 4) * width)
    extractor = speaker_extractor()
    stream = extractor.create_stream()
    stream.accept_waveform(rate, samples[start:end])
    stream.input_finished()
    if not extractor.is_ready(stream):
        return None, seconds
    vector = np.asarray(extractor.compute(stream), dtype=np.float32)
    norm = np.linalg.norm(vector)
    if not np.isfinite(norm) or norm <= 0:
        return None, seconds
    return vector / norm, seconds


def speaker_score(signature, template):
    import numpy as np

    if len(signature) != len(template):
        return 0.0
    return float(np.dot(signature, template))


def speech_rhythm(samples, rate):
    """只提取节奏数字，去掉句首预留和句尾等待，不保存音频。"""
    import numpy as np

    width = rate // 50
    complete = len(samples) // width * width
    if not complete:
        return {}
    frames = np.asarray(samples[:complete], dtype=np.float32).reshape(-1, width)
    energy = np.sqrt(np.mean(frames * frames, axis=1))
    voiced = np.flatnonzero(energy >= max(.003, float(energy.max()) * .04))
    if not voiced.size:
        return {}
    gaps = np.diff(voiced) - 1
    pauses = gaps[gaps >= 6] * 20
    return {"span_seconds": round((int(voiced[-1]) - int(voiced[0]) + 1) * .02, 3),
            "pause_ms": round(float(np.median(pauses))) if pauses.size else 0,
            "pause_count": int(pauses.size)}


def voiced_seconds(samples, rate):
    import numpy as np

    width = rate // 50
    complete = len(samples) // width * width
    if not complete:
        return 0.0
    frames = samples[:complete].reshape(-1, width)
    energy = np.sqrt(np.mean(frames * frames, axis=1))
    voiced = np.flatnonzero(energy >= max(.003, float(energy.max()) * .04))
    return len(voiced) * width / rate


def wake_features(samples, rate):
    import numpy as np
    from scipy.fft import dct
    from scipy.signal import butter, resample_poly, sosfilt
    from math import gcd

    factor = gcd(rate, RATE)
    samples = resample_poly(samples, RATE // factor, rate // factor)
    samples = sosfilt(butter(2, 85, "highpass", fs=RATE, output="sos"), samples)
    if len(samples) < 400:
        return None
    frames = np.lib.stride_tricks.sliding_window_view(samples, 400)[::160]
    energy = np.sqrt(np.mean(frames ** 2, axis=1))
    voiced = np.flatnonzero(energy >= max(.004, float(energy.max()) * .08))
    if len(voiced) < 20:
        return None
    if voiced[-1] - voiced[0] > 160:
        # 短词和相隔较远的瞬时噪声可能被切在同一段，只忽略很短的孤立峰。
        groups = np.split(voiced, np.flatnonzero(np.diff(voiced) > 20) + 1)
        voiced = np.concatenate([group for group in groups if len(group) > 4] or [voiced[:0]])
    if len(voiced) < 20 or voiced[-1] - voiced[0] > 160:
        return None
    frames = frames[max(0, voiced[0] - 3):voiced[-1] + 4]
    spectrum = abs(np.fft.rfft(frames * np.hanning(400), n=512)) ** 2
    edges = 700 * (np.exp(np.linspace(np.log1p(80 / 700), np.log1p(7600 / 700), 26)) - 1)
    frequencies = np.fft.rfftfreq(512, 1 / RATE)
    filters = np.maximum(0, np.minimum(
        (frequencies - edges[:-2, None]) / np.diff(edges)[:-1, None],
        (edges[2:, None] - frequencies) / np.diff(edges)[1:, None]))
    cepstra = dct(np.log(np.maximum(spectrum @ filters.T, 1e-7)), norm="ortho")[:, 1:13]
    return (cepstra / np.maximum(np.linalg.norm(cepstra, axis=1, keepdims=True), 1e-6)).astype(np.float32)


def wake_distance(first, second, *, edge_frames=0):
    import numpy as np

    if not .57 <= len(first) / len(second) <= 1.75:
        return float("inf")
    # Compare the same sounds across different speaking speeds.
    cost = np.maximum(0, 1 - np.asarray(first) @ np.asarray(second).T)
    previous = np.full(len(second) + 1, np.inf)
    edge_penalty = .10
    previous[:edge_frames + 1] = np.arange(edge_frames + 1) * edge_penalty
    best = np.inf
    for i, row in enumerate(cost, 1):
        current = np.full(len(second) + 1, np.inf)
        if i <= edge_frames:
            current[0] = i * edge_penalty
        center = round(i * len(second) / len(first))
        for j in range(max(1, center - 14), min(len(second), center + 14) + 1):
            current[j] = min(previous[j - 1] + 2 * row[j - 1],
                             previous[j] + row[j - 1] + .06, current[j - 1] + row[j - 1] + .06)
        if len(first) - i <= edge_frames:
            best = min(best, current[-1] + (len(first) - i) * edge_penalty)
        previous = current
    for remaining in range(1, edge_frames + 1):
        best = min(best, previous[-1 - remaining] + remaining * edge_penalty)
    return float(best / (len(first) + len(second)))


def personal_wake_matches(samples, rate, examples):
    if len(examples) < 2:
        return False
    features = wake_features(samples, rate)
    if features is None:
        logging.info("本人唤醒词比对：这一段未提取到短词特征")
        return False
    distances = sorted(wake_distance(features, example) for example in examples)
    if distances[0] <= .075 and distances[1] <= .105:
        return True
    # 校准样本本身有发音差异时，允许有限的浮动，仍要求两条样本匹配。
    spread = max(min(wake_distance(example, other) for j, other in enumerate(examples) if i != j)
                 for i, example in enumerate(examples))
    nearest_limit = max(.075, min(.09, spread + .012))
    if distances[0] <= nearest_limit and distances[1] <= .105:
        return True
    # 起音和收尾可能因噪声抑制少几帧，只允许在两端略微错开。
    aligned = sorted(wake_distance(features, example, edge_frames=8) for example in examples)
    matched = aligned[0] <= nearest_limit and aligned[1] <= .105
    logging.info("本人唤醒词比对：片段 %.2f 秒，最接近两条距离 %.3f / %.3f，门槛 %.3f / %.3f，%s",
                 len(features) / 100, aligned[0], aligned[1], nearest_limit, .105,
                 "匹配" if matched else "未匹配")
    return matched


def owner_threshold(seconds):
    return .45 if seconds < .9 else .50 if seconds < 1.5 else .55


def average_speaker(signatures):
    import numpy as np

    average = np.mean(signatures, axis=0)
    return (average / np.linalg.norm(average)).tolist()


@lru_cache(maxsize=1)
def local_speech():
    import sherpa_onnx

    if not (TTS_DIR / "model.onnx").is_file():
        raise FileNotFoundError(f"缺少 Kokoro v101 播报模型：{TTS_DIR / 'model.onnx'}")
    return sherpa_onnx.OfflineTts(sherpa_onnx.OfflineTtsConfig(
        model=sherpa_onnx.OfflineTtsModelConfig(
            kokoro=sherpa_onnx.OfflineTtsKokoroModelConfig(
                model=str(TTS_DIR / "model.onnx"), voices=str(TTS_DIR / "voices.bin"),
                tokens=str(TTS_DIR / "tokens.txt"),
                lexicon=f"{TTS_DIR / 'lexicon-us-en.txt'},{TTS_DIR / 'lexicon-zh.txt'}",
                dict_dir=str(TTS_DIR / "dict")),
            num_threads=8)),
    )


@lru_cache(maxsize=1)
def gentleman_speech():
    import sherpa_onnx

    files = ("model.int8.onnx", "voices.bin", "tokens.txt", "lexicon-gb-en.txt", "lexicon-zh.txt")
    if not all((GENTLEMAN_DIR / name).is_file() for name in files):
        return None
    return sherpa_onnx.OfflineTts(sherpa_onnx.OfflineTtsConfig(
        model=sherpa_onnx.OfflineTtsModelConfig(
            kokoro=sherpa_onnx.OfflineTtsKokoroModelConfig(
                model=str(GENTLEMAN_DIR / files[0]), voices=str(GENTLEMAN_DIR / files[1]),
                tokens=str(GENTLEMAN_DIR / files[2]),
                lexicon=f"{GENTLEMAN_DIR / files[3]},{GENTLEMAN_DIR / files[4]}",
                dict_dir=str(TTS_DIR / "dict"),
            ), num_threads=6)),
    )


def speech_wav(text, mood="自然", *, gentleman=False, cancelled=None, pace=1.0):
    import numpy as np

    from io import BytesIO
    import wave

    speed = {"温和": 0.96, "简洁": 1.10}.get(mood, 1.04) * min(1.1, max(.9, pace))
    tts = gentleman_speech() if gentleman else None
    if tts is None:
        tts, speaker = local_speech(), TTS_VOICE
    else:
        chinese = any("\u3400" <= character <= "\u9fff" for character in text)
        speaker = 50 if chinese else 26
    callback = None if cancelled is None else lambda _samples, _progress: int(not cancelled())
    audio = tts.generate(text, sid=speaker, speed=speed, callback=callback)
    samples = np.asarray(audio.samples, dtype=np.float32)
    if audio.sample_rate <= 0 or not samples.size:
        return b""
    pcm = np.clip(np.rint(samples * 32768), -32768, 32767).astype("<i2")
    buffer = BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(audio.sample_rate)
        output.writeframes(pcm.tobytes())
    return buffer.getvalue()


def prepare_speech_wav(content, *, noise_reduction=True, low_cut_hz=105):
    """Remove excess silence and condition synthesized PCM for playback."""
    import numpy as np
    from math import gcd
    from io import BytesIO
    import wave

    try:
        with wave.open(BytesIO(content), "rb") as source:
            params = source.getparams()
            pcm = source.readframes(params.nframes)
    except (EOFError, wave.Error):
        return content
    if params.sampwidth != 2 or not pcm:
        return content
    samples = np.frombuffer(pcm, dtype="<i2").reshape(-1, params.nchannels)
    frame = max(1, params.framerate // 100)
    active = np.flatnonzero(np.max(np.abs(samples.astype(np.int32)), axis=1) >= 100)
    if not active.size:
        return content
    start = min(max(0, int(active[0]) - 4 * frame), 30 * frame)
    end = max(min(len(samples), int(active[-1]) + 1 + 8 * frame), len(samples) - 30 * frame)
    from scipy.signal import resample_poly, sosfilt

    samples = samples[start:end].astype(np.float32)
    rate = 48000
    if params.framerate != rate:
        divisor = gcd(rate, params.framerate)
        samples = resample_poly(samples, rate // divisor,
                                params.framerate // divisor, axis=0)
    if noise_reduction:
        samples = sosfilt(speech_output_filter(low_cut_hz), samples, axis=0)
        limit_speech_peaks(samples, ceiling=13000, block=rate // 100)
    fade = min(rate // 125, len(samples) // 2)
    if fade:
        ramp = np.linspace(0, 1, fade, dtype=np.float32)[:, None]
        samples[:fade] *= ramp
        samples[-fade:] *= ramp[::-1]
    buffer = BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setparams(params)
        output.setframerate(rate)
        output.writeframes(np.clip(np.rint(samples), -32768, 32767).astype("<i2").tobytes())
    return buffer.getvalue()


@lru_cache(maxsize=2)
def speech_output_filter(low_cut_hz=105):
    from scipy.signal import butter

    return butter(4, (low_cut_hz, 6300), btype="bandpass", fs=48000, output="sos")


def limit_speech_peaks(samples, *, ceiling, block):
    import numpy as np

    starts = np.arange(0, len(samples), block)
    peaks = np.maximum.reduceat(np.max(np.abs(samples), axis=1), starts)
    gains = ceiling / np.maximum(ceiling, peaks)
    # Each interpolated boundary uses the lower gain of its adjacent blocks.
    # This gives a smooth attack/release without exceeding either block's ceiling.
    boundaries = np.r_[gains[0], np.minimum(gains[:-1], gains[1:]), gains[-1]]
    envelope = np.interp(np.arange(len(samples)), np.r_[starts, len(samples)], boundaries)
    samples *= envelope[:, None]


@lru_cache(maxsize=1)
def sensevoice_recognizer():
    import sherpa_onnx

    model = SENSEVOICE_DIR / "model.int8.onnx"
    if not model.is_file() or model.stat().st_size != 239233841:
        return None
    try:
        return sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(model), tokens=str(SENSEVOICE_DIR / "tokens.txt"),
            num_threads=4, language="auto", use_itn=True,
        )
    except RuntimeError:
        return None


def recognize_utterance(samples, rate):
    import numpy as np

    recognizer = sensevoice_recognizer()
    if recognizer is not None:
        stream = recognizer.create_stream()
        stream.accept_waveform(rate, samples)
        recognizer.decode_stream(stream)
        return normalize_transcript(stream.result.text.strip())

    recognizer = local_recognizer()
    stream = recognizer.create_stream()
    stream.accept_waveform(rate, samples)
    stream.accept_waveform(rate, np.zeros(rate // 4, dtype=np.float32))
    stream.input_finished()
    while recognizer.is_ready(stream):
        recognizer.decode_stream(stream)
    return normalize_transcript(recognizer.get_result(stream).strip())


@lru_cache(maxsize=1)
def local_recognizer():
    import sherpa_onnx

    return sherpa_onnx.OnlineRecognizer.from_transducer(
        tokens=str(MODEL_DIR / "tokens.txt"), **transducer_files(MODEL_DIR), num_threads=2,
        sample_rate=RATE, feature_dim=80, enable_endpoint_detection=True,
        decoding_method="modified_beam_search", hotwords_score=2.0,
        hotwords_file=str((RESOURCE_ROOT / "assets") / "asr_hotwords.txt"),
        rule1_min_trailing_silence=8.0, rule2_min_trailing_silence=1.25,
        rule3_min_utterance_length=30,
    )


def listen_local(stop, ready, partial, wake=False):
    import numpy as np
    import sounddevice as sd

    recognizer = local_recognizer()
    stream = recognizer.create_stream()
    detector = wake_detector() if wake else None
    listening = not wake
    text = ""
    remaining = 375
    with sd.InputStream(samplerate=RATE, channels=1, dtype="int16") as microphone:
        if listening:
            ready()
        while not stop.is_set() and remaining:
            samples, _ = microphone.read(1280)
            samples = samples.ravel()
            if not listening and max(detector.predict(samples).values(), default=0) >= 0.5:
                recognizer.reset(stream)
                listening = True
                ready()
                continue
            stream.accept_waveform(RATE, samples.astype(np.float32) / 32768)
            while recognizer.is_ready(stream):
                recognizer.decode_stream(stream)
            result = recognizer.get_result(stream).strip()
            endpoint = recognizer.is_endpoint(stream)
            if not listening:
                if result.startswith("贾维斯"):
                    listening = True
                    ready()
                else:
                    if endpoint:
                        recognizer.reset(stream)
                    continue
            remaining -= 1
            if wake:
                result = result.removeprefix("贾维斯").lstrip("，,、 ")
            if result != text:
                text = result
                partial(text)
            if endpoint:
                if wake and not text and remaining > 325:
                    recognizer.reset(stream)
                    continue
                break
    if not listening:
        return ""
    stream.accept_waveform(RATE, np.zeros(4800, dtype=np.float32))
    stream.input_finished()
    while recognizer.is_ready(stream):
        recognizer.decode_stream(stream)
    result = recognizer.get_result(stream).strip()
    if wake:
        result = result.removeprefix("贾维斯").lstrip("，,、 ")
    return result or text


def wake_detector():
    from openwakeword import MODELS
    from openwakeword.model import Model

    model = Path(MODELS["hey_jarvis"]["model_path"]).with_suffix(".onnx")
    if not model.is_file():
        raise FileNotFoundError("缺少本机 Hey Jarvis 唤醒模型")
    return Model(wakeword_models=[str(model)], inference_framework="onnx")


@lru_cache(maxsize=1)
def english_wake_detector():
    return wake_detector()


def english_wake_score(samples, rate):
    from math import gcd

    import numpy as np
    from scipy.signal import resample_poly

    factor = gcd(RATE, rate)
    if rate != RATE:
        samples = resample_poly(samples, RATE // factor, rate // factor)
    pcm = np.clip(np.rint(samples * 32768), -32768, 32767).astype(np.int16)
    detector = english_wake_detector()
    detector.reset()
    predictions = detector.predict_clip(pcm)
    return max((max(frame.values(), default=0) for frame in predictions), default=0)


def wait_for_wake(microphone, detector, stop):
    while not stop.is_set():
        samples, _ = microphone.read(1280)
        if max(detector.predict(samples.ravel()).values(), default=0) >= 0.5:
            return not stop.is_set()
    return False


def listen(profile, wake, stop, ready, partial):
    import numpy as np
    if profile.get("local"):
        return listen_local(stop, ready, partial, wake)

    import keyring
    import sounddevice as sd
    from websockets.sync.client import connect

    if wake:
        detector = wake_detector()
        with sd.InputStream(samplerate=RATE, channels=1, dtype="int16") as microphone:
            if not wait_for_wake(microphone, detector, stop):
                return ""
    if stop.is_set():
        return ""
    if not profile["url"].startswith("wss://"):
        raise ValueError("转写接口需使用 wss://")
    key = keyring.get_password("JarvisPublic", profile["name"])
    if not key:
        raise ValueError("请配置转写 API Key")
    with connect(profile["url"], additional_headers={"Authorization": "Bearer " + key},
                 open_timeout=8, close_timeout=1) as socket:
        socket.send(json.dumps({
            "type": "session.update", "session": {"type": "transcription", "audio": {
                "input": {"format": {"type": "audio/pcm", "rate": 24000},
                          "transcription": {"model": profile["model"], "language": "zh"},
                          "turn_detection": None}
            }}
        }))
        ready()
        heard = False
        silent = 0
        with sd.InputStream(samplerate=24000, channels=1, dtype="int16") as microphone:
            for index in range(200):
                if stop.is_set():
                    break
                samples, _ = microphone.read(2400)
                socket.send(json.dumps({"type": "input_audio_buffer.append",
                                        "audio": base64.b64encode(samples.astype("<i2").tobytes()).decode()}))
                loud = np.sqrt(np.mean(samples.astype("float32") ** 2)) > 350
                heard = heard or loud
                silent = 0 if loud else silent + 1
                if (heard and silent >= 12) or (not heard and silent >= 70):
                    break
                try:
                    event = json.loads(socket.recv(timeout=0))
                    if event["type"] == "error":
                        raise RuntimeError("转写服务拒绝会话")
                except TimeoutError:
                    pass
        if index < 2 or not heard:
            return ""
        socket.send('{"type":"input_audio_buffer.commit"}')
        text = ""
        while True:
            event = json.loads(socket.recv(timeout=12))
            if event["type"].endswith("transcription.delta"):
                text += event["delta"]
                partial(text)
            elif event["type"].endswith("transcription.completed"):
                return event["transcript"]
            elif event["type"] == "error" or event["type"].endswith("transcription.failed"):
                raise RuntimeError("转写服务未能识别本次录音")

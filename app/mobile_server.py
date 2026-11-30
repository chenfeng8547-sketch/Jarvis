"""手机访问服务：托管 PWA、配对鉴权、对话/语音/桌面指令。

只在电脑局域网内监听；电脑仍是唯一的数据与模型来源。
"""
import asyncio
import base64
import io
import json
import logging
import queue
import re
import socket
import threading
import time
import wave
from functools import partial
from desktop_runtime import APP_FILES as RESOURCE_ROOT
from pathlib import Path

from PySide6.QtCore import QObject, Signal

import dialogue
import mobile_auth
import monitor

ROOT = RESOURCE_ROOT
STATIC = ROOT / "mobile"
PORT = 18765
MAX_AUDIO = 10 * 1024 * 1024
_asr_lock = threading.Lock()
_tts_lock = threading.Lock()


def lan_address():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("223.5.5.5", 80))
            return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"


class MobileServer(QObject):
    desktop_requested = Signal()

    def __init__(self, store, profile_provider, fallback_provider, parent=None, *, speak_provider=None):
        super().__init__(parent)
        self.store = store
        self.profile_provider = profile_provider
        self.fallback_provider = fallback_provider
        self.speak_provider = speak_provider
        self.desktop_jobs = queue.Queue()
        self.profile_sync_lock = threading.Lock()
        self.profile_sync = {}
        self._app = None
        self._server = None
        self._thread = None
        self.port = PORT
        self._monitor_lock = threading.Lock()
        self._monitor_connections = set()

    @property
    def monitor_sessions(self):
        with self._monitor_lock:
            return len(self._monitor_connections)

    @property
    def running(self):
        return bool(self._thread and self._thread.is_alive())

    def address(self, tls=False):
        return f"{'https' if tls else 'http'}://{lan_address()}:{self.port}"

    def create_pairing(self):
        return mobile_auth.new_pairing(self.store)

    def pairing_remaining(self):
        return mobile_auth.pending(self.store)

    def devices(self):
        return mobile_auth.devices(self.store)

    def revoke(self, device_id):
        return mobile_auth.revoke(self.store, device_id)

    def start(self, port=PORT, tls_cert=None, tls_key=None):
        if self.running:
            return True
        try:
            import uvicorn
        except ImportError:
            logging.warning("缺少 uvicorn，手机访问无法启动")
            return False
        self.port = port
        self._app = self._app or self._build_app()
        # pythonw 没有控制台（sys.stdout 为 None），uvicorn 默认日志配色探测会直接抛错，
        # 这里完全跳过它的 dictConfig，沿用本进程的 logging 配置。
        config = uvicorn.Config(self._app, host="0.0.0.0", port=port, log_level="warning",
                                log_config=None, access_log=False,
                                ssl_certfile=tls_cert, ssl_keyfile=tls_key)
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, name="mobile-server", daemon=True)
        self._thread.start()
        logging.info("手机访问已启动：%s（局域网 %s）", self.address(bool(tls_cert)), lan_address())
        return True

    def stop(self):
        if self._server:
            self._server.should_exit = True
        if self._thread:
            self._thread.join(timeout=5)
        self._server = self._thread = None
        logging.info("手机访问已停止")

    def run_desktop(self, command, cancel=None, timeout=60):
        # 桌面操作必须回到 Qt 主线程派发；这里只排队等结果。
        box, done = {}, threading.Event()
        self.desktop_jobs.put((command, cancel or threading.Event(), box, done))
        self.desktop_requested.emit()
        if not done.wait(timeout):
            return "桌面操作超时，请查看电脑上的结果。"
        return box.get("reply") or box.get("error") or "操作没有返回结果。"

    def _build_app(self):
        from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
        from fastapi.middleware.cors import CORSMiddleware
        from fastapi.staticfiles import StaticFiles

        app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        # App 的 WebView 源是 http://localhost，服务器是另一个源，跨域请求需要放行
        app.add_middleware(CORSMiddleware,
                           allow_origins=["http://localhost", "https://localhost", "capacitor://localhost"],
                           allow_methods=["*"], allow_headers=["*"])
        server = self

        def device_for(request):
            header = request.headers.get("authorization", "")
            token = header[7:].strip() if header.lower().startswith("bearer ") else ""
            device = mobile_auth.verify(self.store, token)
            if not device:
                raise HTTPException(status_code=401, detail="设备未授权，请重新配对")
            return device

        @app.get("/health")
        async def health():
            profile = self.profile_provider() or {}
            return {"ok": True, "app": "jarvis", "model": profile.get("model", "")}

        @app.post("/api/pair")
        async def pair(request: Request):
            body = await request.json()
            try:
                token, device_id = mobile_auth.redeem(self.store, str(body.get("code", "")),
                                                      str(body.get("label", "手机")))
            except ValueError as error:
                raise HTTPException(status_code=403, detail=str(error))
            return {"token": token, "device": device_id}

        @app.get("/api/memory")
        async def memories(request: Request):
            device_for(request)
            scope = request.query_params.get("scope", "通用")
            return {"memories": [{"scope": row[0], "note": row[1], "source": row[2], "hits": row[3],
                                  "updated": row[4], "topic": row[5]} for row in self.store.memories(scope)]}

        @app.post("/api/memory")
        async def remember(request: Request):
            device_for(request)
            body = await request.json()
            note = str(body.get("note", "")).strip()[:300]
            if not note:
                raise HTTPException(status_code=400, detail="记忆内容不能为空")
            ok = self.store.remember(str(body.get("scope", "通用")), note, "explicit", explicit=True,
                                     topic=body.get("topic") or None)
            return {"ok": bool(ok)}

        @app.delete("/api/memory")
        async def forget(request: Request):
            device_for(request)
            body = await request.json()
            return {"ok": self.store.forget(str(body.get("scope", "通用")), str(body.get("note", "")))}

        @app.post("/api/asr")
        async def asr(request: Request):
            device_for(request)
            body = await request.json()
            try:
                raw = base64.b64decode(str(body.get("wav", "")), validate=True)
            except ValueError:
                raise HTTPException(status_code=400, detail="音频格式无效")
            return await asyncio.to_thread(_transcribe, raw)

        @app.post("/api/tts")
        async def tts(request: Request):
            device_for(request)
            body = await request.json()
            text = str(body.get("text", ""))[:500]
            if not text.strip():
                raise HTTPException(status_code=400, detail="文本不能为空")
            return await asyncio.to_thread(_synthesize, text, str(body.get("mood", "自然")))

        @app.get("/api/profile")
        async def profile_snapshot(request: Request):
            device = device_for(request)
            sync_id = request.query_params.get("sync", "")
            if sync_id:
                with self.profile_sync_lock:
                    pending = self.profile_sync.get(sync_id)
                    if not pending or time.monotonic() >= pending["until"]:
                        raise HTTPException(status_code=409, detail="同步请求已失效，请从电脑重试")
                    if pending.get("device") not in (None, device["id"]):
                        raise HTTPException(status_code=409, detail="同步请求已由另一台设备领取")
                    pending["device"] = device["id"]
            return await asyncio.to_thread(dialogue.profile_snapshot, self.store,
                                           compact=bool(sync_id) or request.query_params.get("format") == "compact")

        @app.post("/api/profile/receipt")
        async def profile_receipt(request: Request):
            device = device_for(request)
            body = await request.json()
            sync_id = body.get("sync") if isinstance(body, dict) else None
            if not isinstance(sync_id, str) or not re.fullmatch(r"[a-f0-9]{32}", sync_id):
                raise HTTPException(status_code=400, detail="无效的同步编号")
            with self.profile_sync_lock:
                pending = self.profile_sync.get(sync_id)
                if (not pending or time.monotonic() >= pending["until"]
                        or pending.get("device") != device["id"]):
                    raise HTTPException(status_code=409, detail="同步请求已失效")
                pending["saved"] = body.get("saved") is True
                pending["ready"].set()
            return {"ok": True}

        @app.get("/api/devices")
        async def devices(request: Request):
            device_for(request)
            return {"devices": mobile_auth.devices(self.store)}

        @app.post("/api/revoke")
        async def revoke(request: Request):
            device_for(request)
            body = await request.json()
            return {"ok": mobile_auth.revoke(self.store, str(body.get("id", "")))}

        @app.websocket("/ws")
        async def websocket(ws: WebSocket):
            await ws.accept()
            try:
                hello = json.loads(await asyncio.wait_for(ws.receive_text(), timeout=15))
            except (asyncio.TimeoutError, ValueError, WebSocketDisconnect):
                await ws.close(code=4001)
                return
            device = mobile_auth.verify(self.store, hello.get("token")) if hello.get("type") == "hello" else None
            if not device:
                await ws.send_text(json.dumps({"type": "error", "message": "设备未授权，请重新配对"},
                                              ensure_ascii=False))
                await ws.close(code=4001)
                return
            session = _Session(server, ws, asyncio.get_running_loop(), device,
                               bool(hello.get("speak", True)),
                               monitor_client=hello.get("monitorClient"))
            # 连上就先告诉手机一声，否则界面在收到第一条消息前会一直停在“离线”
            await ws.send_text(json.dumps({"type": "status", "text": "在听"}, ensure_ascii=False))
            with server._monitor_lock:
                server._monitor_connections.add(session)
            try:
                await session.run()
            except WebSocketDisconnect:
                pass
            except Exception:
                logging.warning("手机会话异常", exc_info=True)
            finally:
                session.stop()
                with server._monitor_lock:
                    server._monitor_connections.discard(session)

        if not STATIC.is_dir():
            STATIC.mkdir(parents=True, exist_ok=True)
        app.mount("/", StaticFiles(directory=str(STATIC), html=True), name="static")
        return app


def _transcribe(raw):
    import numpy as np

    import voice

    if not raw or len(raw) > MAX_AUDIO:
        return {"text": "", "error": "录音为空或过大"}
    try:
        with wave.open(io.BytesIO(raw), "rb") as source:
            rate = source.getframerate()
            frames = source.readframes(source.getnframes())
    except (wave.Error, EOFError):
        # 手机端直接发 16k 单声道 PCM，没有 WAV 头。
        rate, frames = 16000, raw
    samples = np.frombuffer(frames[:len(frames) // 2 * 2], dtype="<i2").astype("float32") / 32768
    with _asr_lock:
        text = voice.recognize_utterance(samples, rate).strip()
    return {"text": text}


def _synthesize(text, mood):
    import voice

    with _tts_lock:
        wav = voice.speech_wav(text, mood)
    return {"wav": base64.b64encode(wav).decode("ascii"), "mood": mood}


class _Session:
    """单条手机连接：同一时间只处理一轮对话，其余消息仍可接收（例如打断）。"""

    def __init__(self, server, ws, loop, device, speak=True, *, monitor_client=None):
        self.server = server
        self.ws = ws
        self.loop = loop
        self.device = device
        self.speak = speak
        self.cancel = threading.Event()
        self.busy = threading.Event()
        self.pending = None
        self.recording_id = None
        self.audio = bytearray()
        self.recording = False
        self.tasks = set()
        self.monitor_evidence = "device" if monitor_client == "android" else "unverified"
        self.monitor_turns = {}
        self.monitor_round = None

    async def _push(self, payload):
        trace = None
        if payload["type"] == "audio":
            trace, submitted = self.monitor_turns.get(payload.get("request"), (None, 0))
        try:
            await self.ws.send_text(json.dumps(payload, ensure_ascii=False))
            if trace:
                monitor.timing(trace, "server_audio_ms", (time.monotonic() - submitted) * 1000)
        except Exception:
            logging.info("手机连接已断开，丢弃下行消息")

    def send(self, payload):
        # run() 自己就在事件循环线程里（回 ping 等），再从同一线程等 future 会自锁 30 秒
        try:
            in_loop = asyncio.get_running_loop() is self.loop
        except RuntimeError:
            in_loop = False
        if in_loop:
            self.loop.create_task(self._push(payload))
            return
        try:
            asyncio.run_coroutine_threadsafe(self._push(payload), self.loop).result(timeout=30)
        except Exception:
            logging.info("手机连接已断开，丢弃下行消息")

    async def run(self):
        while True:
            message = await self.ws.receive()
            if message.get("type") == "websocket.disconnect":
                return
            if message.get("bytes") is not None:
                if self.recording and len(message["bytes"]) <= MAX_AUDIO - len(self.audio):
                    self.audio.extend(message["bytes"])
                continue
            try:
                data = json.loads(message.get("text") or "{}")
            except ValueError:
                continue
            kind = data.get("type")
            if kind == "audio_begin":
                self.audio.clear()
                self.recording = True
                self.recording_id = data.get("request")
                self.send({"type": "status", "text": "正在录音"})
            elif kind == "audio_end" and self.recording:
                self.recording = False
                payload = bytes(self.audio)
                self.audio.clear()
                self.spawn(self.recording_id, partial(self.process_audio, payload),
                           "voice", data.get("tailMs"), time.monotonic())
            elif kind == "text":
                question = str(data.get("text", "")).strip()[:2000]
                if question:
                    self.spawn(data.get("request"), partial(self.process_text, question, "text"),
                               "text", None, time.monotonic())
            elif kind == "playback_metric":
                request = data.get("request")
                if type(request) is int and request in self.monitor_turns:
                    trace, _ = self.monitor_turns[request]
                    monitor.timing(trace, "reply_ms", data.get("replyMs"))
                    monitor.timing(trace, "interrupt_ms", data.get("interruptMs"))
            elif kind == "prefer":
                self.speak = bool(data.get("speak", True))
            elif kind == "stop":
                self.stop()
                self.send({"type": "status", "text": "已停止"})
            elif kind == "ping":
                self.send({"type": "pong"})

    def stop(self):
        self.pending = None
        self.cancel.set()
        self.recording = False
        self.audio.clear()

    def spawn(self, request, action, input_kind="text", tail_ms=None, submitted=None):
        request = request if isinstance(request, int) and not isinstance(request, bool) else None
        if self.busy.is_set():
            self.cancel.set()
            self.pending = (request, action, input_kind, tail_ms, submitted)
            return
        self.busy.set()
        cancel = self.cancel = threading.Event()
        trace = self.monitor_round = monitor.start_round("mobile_connected", input_kind, self.monitor_evidence)
        monitor.timing(trace, "tail_ms", tail_ms)
        self.monitor_turns[request] = (trace, submitted if submitted is not None else time.monotonic())
        if len(self.monitor_turns) > 8:
            self.monitor_turns.pop(next(iter(self.monitor_turns)))

        def emit(payload):
            if not cancel.is_set():
                if request is not None:
                    payload = {**payload, "request": request}
                self.send(payload)

        async def runner():
            try:
                await asyncio.to_thread(action, cancel, emit)
            except Exception as error:
                logging.warning("手机轮次失败", exc_info=True)
                emit({"type": "error", "message": str(error)[:200] or "处理失败"})
            finally:
                self.busy.clear()
                if self.pending:
                    pending, self.pending = self.pending, None
                    self.spawn(*pending)

        task = asyncio.create_task(runner())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def process_audio(self, payload, cancel, emit):
        started = time.monotonic()
        if not payload:
            emit({"type": "error", "message": "没有录到声音"})
            return
        emit({"type": "status", "text": "正在识别"})
        result = _transcribe(payload)
        monitor.timing(self.monitor_round, "asr_ms", (time.monotonic() - started) * 1000)
        logging.info("手机联机转写 %.0f ms", (time.monotonic() - started) * 1000)
        if cancel.is_set():
            return
        if result.get("error"):
            emit({"type": "error", "message": result["error"]})
            return
        text = result.get("text", "")
        if not text:
            emit({"type": "error", "message": "没听清，再说一次"})
            return
        emit({"type": "transcript", "text": text})
        if re.sub(r"[\s，。！？,.!?]+", "", text) in {"停", "停一下", "停止", "停下", "先停一下", "别说了", "停止播报"}:
            emit({"type": "done", "text": ""})
            return
        self.process_text(text, "voice", cancel, emit, seconds=len(payload) / 2 / 16000)

    def process_text(self, question, input_kind, cancel, emit, seconds=0.0, speak=None):
        from desktop import desktop_command
        from origin_control import direct_origin_actions
        from tools import memory_result, mobile_memory_intent, select_tool

        if cancel.is_set():
            return
        speak = self.speak if speak is None else speak
        trace = self.monitor_round

        store = self.server.store
        turn_id = store.record_turn("", question, seconds=seconds, scope="通用",
                                    input_kind=input_kind, metrics={"playback_overlap": False} if seconds else None)
        emit({"type": "start", "turn": turn_id})
        profile = self.server.profile_provider()
        memory = mobile_memory_intent(question)
        if memory:
            # 手机语音未做本人声纹核验，Store 会拒绝写入。文字与已有设备授权规则一致。
            if memory[0] == "read_memory" or (memory[0] == "remember_note" and input_kind == "text"):
                select_tool(store, profile, question, memory, cancel)
            if cancel.is_set():
                return
            monitor.event(trace, "route_memory")
            monitor.event(trace, "tool_begin")
            try:
                reply = memory_result(store, "通用", memory, turn_id)
            finally:
                monitor.event(trace, "tool_end")
            with store.db() as db:
                db.execute("UPDATE turns SET reply=?,route='memory',observation_state='done' WHERE id=?", (reply, turn_id))
            emit({"type": "reply", "turn": turn_id, "text": reply})
            if speak:
                _speak_block(self, reply, turn_id, cancel, emit, trace=trace)
            emit({"type": "done", "turn": turn_id, "text": reply})
            return
        origin_sheets = direct_origin_actions(question) == [{"action": "list"}]
        command = ("origin_sheets", question, "") if origin_sheets else desktop_command(question)
        if command:
            if command[0] == "open" and not command[2] and not Path(command[1]).drive:
                select_tool(store, profile, question, ("open_target", command[1]), cancel)
            if cancel.is_set():
                return
            route = "origin" if origin_sheets else "desktop"
            emit({"type": "status", "text": "正在读取电脑上的 Origin 工作表" if origin_sheets else "正在电脑上操作"})
            monitor.event(trace, f"route_{route}")
            monitor.event(trace, "tool_begin")
            try:
                reply = self.server.run_desktop(command, cancel)
            finally:
                monitor.event(trace, "tool_end")
            with store.db() as db:
                db.execute("UPDATE turns SET reply=?,route=?,observation_state='done' WHERE id=?",
                           (reply, route, turn_id))
            emit({"type": "reply", "turn": turn_id, "text": reply})
            if speak and not cancel.is_set():
                _speak_block(self, reply, turn_id, cancel, emit, trace=trace)
            emit({"type": "done", "turn": turn_id, "text": reply})
            return

        if not profile:
            emit({"type": "error", "message": "请在电脑的「设置 → 模型」添加对话模型"})
            return
        if not dialogue.endpoint_approved(store, profile):
            emit({"type": "error", "message": "这个对话模型还没在电脑上授权，请先在电脑发一条消息同意一次"})
            return
        messages, memories, style = dialogue.build_messages(
            store, question, scope="通用", voice=input_kind == "voice", before_turn=turn_id)
        from core import LOCAL_MODEL

        profiles = [profile]
        fallback = self.server.fallback_provider()
        if (fallback and fallback != profile and profile != LOCAL_MODEL
                and dialogue.endpoint_approved(store, fallback)):
            profiles.append(fallback)

        audio_queue = queue.Queue()
        tts_thread = None
        if speak:
            tts_thread = threading.Thread(target=_tts_worker, args=(self, audio_queue, turn_id, cancel, emit, trace, style),
                                          name="mobile-tts", daemon=True)
            tts_thread.start()

        parts, sentences, seq = [], dialogue.SentenceStream(), 0
        error = None
        started = time.monotonic()
        for index, selected in enumerate(profiles):
            try:
                for piece in dialogue.stream_once(selected, messages, cancel):
                    if not parts:
                        monitor.timing(trace, "model_ms", (time.monotonic() - started) * 1000)
                        logging.info("手机联机回合 #%s 模型首字 %.0f ms", turn_id, (time.monotonic() - started) * 1000)
                    parts.append(piece)
                    emit({"type": "delta", "text": piece})
                    if speak:
                        for sentence in sentences.feed(piece):
                            seq += 1
                            audio_queue.put((seq, sentence))
                break
            except Exception as failure:
                if cancel.is_set() or parts:
                    error = failure
                    break
                if index + 1 < len(profiles):
                    emit({"type": "status", "text": "主模型不可用，改用备用模型"})
                    continue
                error = failure
                break
        if speak and tts_thread:
            if not cancel.is_set():
                for sentence in sentences.flush():
                    seq += 1
                    audio_queue.put((seq, sentence))
            audio_queue.put(None)
            deadline = time.monotonic() + 120
            while tts_thread.is_alive() and not cancel.is_set() and time.monotonic() < deadline:
                tts_thread.join(.05)
            if tts_thread.is_alive() and not cancel.is_set():
                emit({"type": "error", "message": "语音合成超时，已保留文字"})
                cancel.set()

        reply = "".join(parts)
        if cancel.is_set():
            reply += "（回答被打断）"
        with store.db() as db:
            db.execute("""UPDATE turns SET reply=?,route='chat',used_memories=?,used_voice_style=?,
                          observation_state='done' WHERE id=?""",
                       (reply, json.dumps(memories, ensure_ascii=False),
                        json.dumps(style, ensure_ascii=False), turn_id))
        if not reply:
            emit({"type": "error", "message": str(error)[:200] if error else "对话模型没有返回内容"})
            return
        emit({"type": "done", "turn": turn_id, "text": reply})


def _tts_worker(session, audio_queue, turn_id, cancel, emit, trace, style):
    for item in iter(audio_queue.get, None):
        if cancel.is_set():
            return
        seq, text = item
        _speak_block(session, text, turn_id, cancel, emit, seq, trace=trace,
                     mood=style["mood"], pace=style["pace_factor"])


def _speak_block(session, text, turn_id, cancel, emit, seq=1, *, trace=None, mood="自然", pace=1.0):
    import voice

    if cancel.is_set():
        return
    started = time.monotonic()
    try:
        provider = session.server.speak_provider
        if provider:
            wav = provider(text, cancel, mood, pace)
        else:
            with _tts_lock:
                wav = b"" if cancel.is_set() else voice.speech_wav(text, mood, pace=pace, cancelled=cancel.is_set)
    except Exception:
        logging.warning("手机播报合成失败", exc_info=True)
        if not cancel.is_set():
            emit({"type": "warning", "message": "手机播报暂不可用，已保留文字"})
        return
    if wav and not cancel.is_set():
        monitor.timing(trace, "tts_ms", (time.monotonic() - started) * 1000)
        logging.info("手机联机回合 #%s 正式音频 #%s %.0f ms", turn_id, seq, (time.monotonic() - started) * 1000)
        emit({"type": "audio", "turn": turn_id, "seq": seq, "wav": base64.b64encode(wav).decode("ascii")})


def ensure_certificate():
    """生成局域网自签证书（含 IP SAN）；返回（cert, key）路径。"""
    from core import ROOT as DATA

    cert = DATA / "mobile_cert.pem"
    key = DATA / "mobile_key.pem"
    if cert.is_file() and key.is_file():
        return str(cert), str(key)
    DATA.mkdir(parents=True, exist_ok=True)
    from datetime import datetime, timedelta, timezone

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key_obj = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Jarvis Mobile")])
    now = datetime.now(timezone.utc)
    builder = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
               .public_key(key_obj.public_key()).serial_number(x509.random_serial_number())
               .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=825))
               .add_extension(x509.SubjectAlternativeName([
                   x509.DNSName("localhost"),
                   x509.IPAddress(__import__("ipaddress").ip_address(lan_address())),
                   x509.IPAddress(__import__("ipaddress").ip_address("127.0.0.1"))]), critical=False))
    certificate = builder.sign(key_obj, hashes.SHA256())
    key.write_bytes(key_obj.private_bytes(serialization.Encoding.PEM,
                                          serialization.PrivateFormat.TraditionalOpenSSL,
                                          serialization.NoEncryption()))
    cert.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    return str(cert), str(key)

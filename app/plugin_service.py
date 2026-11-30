"""Jarvis 插件服务。授权由本机界面签发，HTTP 和 MCP 共用。"""
import hashlib
import io
import ipaddress
import logging
from pathlib import Path
import secrets
import socket
import threading
import time
import uuid
import wave

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

import project_review

PORT = 18776
SCOPES = ("review", "desktop", "asr", "tts", "owner_voice")


class DesktopRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: uuid.UUID
    action: Literal["open_app", "open_file", "locate_file"]
    app: str = Field(max_length=48)
    target: str = Field(default="", max_length=180)


class Speech(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=300)
    voice: Literal["default", "owner"] = "default"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def project_id(project):
    return digest(project["path"].casefold())[:32]


def interfaces():
    import psutil
    active = psutil.net_if_stats()
    hosts = {"127.0.0.1"}
    for name, entries in psutil.net_if_addrs().items():
        if name not in active or not active[name].isup:
            continue
        for entry in entries:
            if entry.family != socket.AF_INET:
                continue
            address = ipaddress.ip_address(entry.address)
            if not address.is_private or address.is_unspecified or address.is_loopback:
                continue
            # Windows 会保留已断开网卡的地址；只列出当前可绑定的接口。
            with socket.socket() as probe:
                try:
                    probe.bind((entry.address, 0))
                except OSError:
                    continue
            hosts.add(entry.address)
    return sorted(hosts)


class PluginService:
    def __init__(self, store, notify):
        self.store = store
        self.notify = notify
        self.lock = threading.RLock()
        self.audio = threading.Lock()
        self.server = self.thread = None
        self.host = None
        self.enabled = threading.Event()
        with store.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS plugin_requests
                (client TEXT, id TEXT, body TEXT, created REAL, status TEXT, result TEXT,
                 PRIMARY KEY(client,id))""")
            db.execute("CREATE TABLE IF NOT EXISTS plugin_key_usage (client TEXT PRIMARY KEY, last_used TEXT)")

    def clients(self):
        return self.store.get("plugin_clients_v1", {})

    def grant(self, label, scopes, projects, *, public_token=None):
        token = public_token or "jv_" + secrets.token_urlsafe(32)
        key = digest(token)
        with self.lock:
            clients = self.clients()
            clients[key] = dict(name=label, scopes=list(scopes), projects=list(projects),
                                id=str(uuid.uuid4()), masked=token[:7]+"••••"+token[-4:],
                                created=time.strftime("%Y-%m-%d"), public=bool(public_token))
            self.store.set("plugin_clients_v1", clients)
        return token

    def key_rows(self):
        with self.store.db() as db:
            usage = dict(db.execute("SELECT client,last_used FROM plugin_key_usage"))
        return [dict(name=c["name"], id=c.get("id") or str(uuid.uuid5(uuid.NAMESPACE_OID, key)),
                     masked=c.get("masked", "••••（旧 Key）"), created=c.get("created"),
                     last_used=usage.get(key)) for key,c in reversed(self.clients().items()) if c.get("public")]

    def revoke(self, key):
        with self.lock:
            clients = self.clients()
            clients.pop(key, None)
            self.store.set("plugin_clients_v1", clients)
            with self.store.db() as db:
                db.execute("DELETE FROM plugin_key_usage WHERE client=?", (key,))
                db.execute("UPDATE plugin_requests SET status='revoked' WHERE client=? AND status='pending'", (key,))

    def check(self, key, scope):
        client = self.clients().get(key)
        if not self.enabled.is_set() or not client:
            raise HTTPException(401, "插件未授权或授权已撤销")
        if scope not in client["scopes"]:
            raise HTTPException(403, "插件缺少此项权限")
        return client

    def projects(self, key):
        allowed = self.check(key, "review")["projects"]
        return {project_id(p): p for p in self.store.projects().values() if project_id(p) in allowed}

    def read_review(self, key, ident):
        p = self.projects(key).get(ident)
        if not p:
            raise HTTPException(404, "项目不可访问")
        rows = project_review.records(self.store, p["path"], ("review", "proposal"), 1)
        if not rows:
            return {"status": "empty"}
        row = rows[0]
        try:
            signature = project_review.observe(p)[1]
        except (OSError, ValueError, TimeoutError):
            signature = None
        self.check(key, "review")
        return dict(status=("unverified" if signature in (None,"missing") else
                    "current" if signature == row["signature"] else "needs_review"),
                    revision=row["revision"], created=row["created"], verdict=row["verdict"],
                    report=row["report"], review_id=row["id"], handoff_id=row["parent"])

    def submit(self, key, spec):
        from duplex_desktop import APPS
        if spec.app not in APPS or (spec.action != "open_app" and spec.app not in ("Origin","SolidWorks")):
            raise HTTPException(422, "应用不在可用清单中")
        if spec.action == "open_app" and spec.target or spec.action != "open_app" and (
                not spec.target.strip() or Path(spec.target).name != spec.target or ":" in spec.target):
            raise HTTPException(422, "请指定当前文件框内的可见文件名")
        ident, body = str(spec.id), spec.model_dump_json()
        with self.lock:
            self.check(key, "desktop")
            with self.store.db() as db:
                db.execute("UPDATE plugin_requests SET status='expired' WHERE client=? AND status='pending' AND created<=?",
                           (key,time.time()-60))
                pending=db.execute("SELECT count(*) FROM plugin_requests WHERE client=? AND status='pending'",(key,)).fetchone()[0]
                if pending>=6 and not db.execute("SELECT 1 FROM plugin_requests WHERE client=? AND id=?",(key,ident)).fetchone():
                    raise HTTPException(429,"请先处理现有审批")
                inserted = db.execute("INSERT OR IGNORE INTO plugin_requests VALUES (?,?,?,?,'pending','')",
                                      (key, ident, body, time.time())).rowcount
                if db.execute("SELECT body FROM plugin_requests WHERE client=? AND id=?", (key,ident)).fetchone()[0] != body:
                    raise HTTPException(409, "同一编号已用于其他动作")
            if inserted:
                self.notify(key, ident)
        return self.result(key, ident)

    def result(self, key, ident):
        self.check(key, "desktop")
        with self.store.db() as db:
            db.execute("UPDATE plugin_requests SET status='expired' WHERE client=? AND id=? AND status='pending' AND created<=?",
                       (key, ident, time.time()-60))
            row = db.execute("SELECT status,result FROM plugin_requests WHERE client=? AND id=?", (key,ident)).fetchone()
        if not row:
            raise HTTPException(404, "找不到本插件的请求")
        return dict(id=ident,status=row[0],result=row[1])

    def transition(self, key, ident, old, new, result=""):
        with self.lock, self.store.db() as db:
            if new == "running":
                self.check(key, "desktop")
            return bool(db.execute("""UPDATE plugin_requests SET status=?, result=? WHERE client=? AND id=?
                AND status=? AND (?!='running' OR created>?)""",
                (new,result,key,ident,old,new,time.time()-60)).rowcount)

    def app(self):
        api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        @api.middleware("http")
        async def validate_request(request: Request, call_next):
            # 在框架解析 JSON 之前核验令牌与请求大小。
            try:
                key = auth(request)
            except HTTPException:
                return Response(status_code=401)
            if not self.enabled.is_set() or key not in self.clients():
                return Response(status_code=401)
            if request.method == "POST":
                size = request.headers.get("content-length", "")
                limit = 964096 if request.url.path.endswith("/transcriptions") else 8192
                if not size.isascii() or not size.isdecimal() or len(size)>9:
                    return Response(status_code=411)
                if int(size)>limit:
                    return Response(status_code=413)
            response = await call_next(request)
            if response.status_code < 400:
                with self.lock:
                    if key in self.clients():
                        with self.store.db() as db:
                            db.execute("""INSERT INTO plugin_key_usage VALUES (?,date('now','localtime'))
                                ON CONFLICT(client) DO UPDATE SET last_used=excluded.last_used
                                WHERE last_used!=excluded.last_used""", (key,))
            return response

        def auth(request: Request):
            value = request.headers.get("authorization","")
            if request.headers.get("origin") or not value.startswith("Bearer ") or len(value)>256:
                raise HTTPException(401,"需要独立插件令牌")
            return digest(value[7:])

        @api.get("/api/v1/projects")
        def projects(key=Depends(auth)):
            return [{"id":i,"name":p["name"]} for i,p in self.projects(key).items()]

        @api.get("/api/v1/projects/{ident}/review")
        def review(ident: str,key=Depends(auth)):
            return self.read_review(key,ident)

        @api.post("/api/v1/desktop/requests", status_code=202)
        def submit(spec: DesktopRequest,key=Depends(auth)):
            return self.submit(key,spec)

        @api.get("/api/v1/desktop/requests/{ident}")
        def result(ident: str,key=Depends(auth)):
            return self.result(key,ident)

        @api.post("/api/v1/speech/transcriptions")
        async def transcribe(request: Request,key=Depends(auth)):
            self.check(key,"asr")
            raw=bytearray()
            async for chunk in request.stream():
                if len(raw)+len(chunk)>964096:
                    raise HTTPException(413,"音频超过 30 秒或文件过大")
                raw.extend(chunk)
            try:
                with wave.open(io.BytesIO(raw)) as wav:
                    frames=wav.getnframes()
                    if (wav.getframerate(),wav.getnchannels(),wav.getsampwidth())!=(16000,1,2) or not 0<frames<=480000:
                        raise ValueError
                    pcm=wav.readframes(frames)
                    if len(pcm)!=2*frames:
                        raise ValueError
            except (ValueError,EOFError,wave.Error):
                raise HTTPException(422,"需要完整的单声道 16 kHz、16 位 PCM WAV")
            def recognize():
                import numpy as np
                import voice
                return voice.recognize_utterance(np.frombuffer(pcm,dtype="<i2").astype("float32")/32768,16000)
            text=await run_in_threadpool(self.audio_job,key,"asr",recognize)
            return {"text":text}

        @api.post("/api/v1/speech/synthesis")
        def synthesize(spec: Speech,key=Depends(auth)):
            scope="owner_voice" if spec.voice=="owner" else "tts"
            self.check(key,"tts")
            def render():
                import voice
                if not spec.text.strip():
                    raise HTTPException(422,"合成文本为空")
                if spec.voice=="default":
                    return voice.speech_wav(spec.text,"自然")
                from clone_speech import CloneSpeech
                profile,_=self.store.clone_profile("owner")
                if not profile:
                    raise HTTPException(503,"尚未保存本人克隆音色")
                engine=CloneSpeech(*profile)
                def cancelled():
                    return not self.enabled.is_set() or key not in self.clients()
                try:
                    if engine.prepare(cancelled):
                        return engine.wav(spec.text,"自然",cancelled)
                finally:
                    engine.close()
            wav=self.audio_job(key,scope,render)
            if not wav:
                raise HTTPException(503,"语音组件未生成音频")
            return Response(wav,media_type="audio/wav",headers={"Cache-Control":"no-store"})
        return api

    def audio_job(self,key,scope,fn):
        self.check(key,scope)
        if not self.audio.acquire(blocking=False):
            raise HTTPException(429,"语音组件正在处理另一个请求")
        try:
            self.check(key,scope)
            try:
                result=fn()
            except HTTPException:
                raise
            except Exception as exc:
                logging.warning("插件语音组件失败 %s",type(exc).__name__)
                raise HTTPException(503,"请在 Jarvis 检查识别模型或播报组件") from exc
            self.check(key,scope)
            return result
        finally:
            self.audio.release()

    def start(self,host):
        import uvicorn
        if host not in interfaces():
            raise ValueError("请选择当前网卡地址")
        if self.server:
            raise ValueError("请先关闭现有插件监听")
        tls={}
        if host!="127.0.0.1":
            cert,key=plugin_certificate(host)
            tls=dict(ssl_certfile=cert,ssl_keyfile=key)
        config=uvicorn.Config(self.app(),host=host,port=PORT,access_log=False,log_config=None,
                              limit_concurrency=24,timeout_keep_alive=3,**tls)
        config.load()
        sock=socket.socket()
        try:
            sock.bind((host,PORT))
            sock.listen(32)
            with self.store.db() as db:
                db.execute("UPDATE plugin_requests SET status='interrupted' WHERE status IN ('pending','running')")
            self.server=uvicorn.Server(config)
            self.enabled.set()
            self.thread=threading.Thread(target=self.server.run,kwargs={"sockets":[sock]},daemon=True)
            self.thread.start()
        except Exception:
            self.enabled.clear()
            self.server=None
            sock.close()
            raise
        self.host=host
        return tls.get("ssl_certfile")

    def stop(self):
        self.enabled.clear()
        if not self.server:
            return
        self.server.should_exit=True
        self.thread.join(3)
        if self.thread.is_alive():
            return
        self.server=self.thread=None
        with self.store.db() as db:
            db.execute("UPDATE plugin_requests SET status='interrupted' WHERE status='pending'")


def plugin_certificate(host):
    from datetime import datetime,timedelta,timezone
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes,serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from core import ROOT
    cert,key=(ROOT/f"plugin-{host}.{suffix}" for suffix in ("crt","key"))
    if not (cert.exists() and key.exists()):
        private=rsa.generate_private_key(public_exponent=65537,key_size=2048)
        name=x509.Name([x509.NameAttribute(x509.oid.NameOID.COMMON_NAME,"Jarvis Plugins")])
        now=datetime.now(timezone.utc)
        public=private.public_key()
        issued=(x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(private.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(days=1))
                .not_valid_after(now+timedelta(days=365))
                .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(host))]),False)
                .add_extension(x509.BasicConstraints(ca=False,path_length=None),True)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(public),False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(public),False)
                .sign(private,hashes.SHA256()))
        key.write_bytes(private.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption()))
        cert.write_bytes(issued.public_bytes(serialization.Encoding.PEM))
    return str(cert),str(key)


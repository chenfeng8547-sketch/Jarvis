"""出站连接 Vercel。业务请求仍走插件服务的原授权和桌面审批。"""
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
from urllib.parse import urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener

import httpx
import keyring
from plugin_service import SCOPES, project_id

PORTAL_SETTINGS = "public_api_origin"
PORTAL_CREDENTIALS = "JarvisPublicAPIKeysPortal"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def portal_origin(value):
    try:
        parsed = urlsplit(value.strip())
        if (parsed.scheme == "https" and parsed.hostname and not parsed.username
                and not parsed.password and parsed.port in (None, 443) and parsed.path in ("", "/")
                and not parsed.query and not parsed.fragment
                and re.fullmatch(r"[a-zA-Z0-9.-]+", parsed.hostname)):
            return "https://" + parsed.hostname.lower()
    except ValueError:
        pass
    raise ValueError("请填写部署站点的 HTTPS 根地址")


class PublicAPI:
    def __init__(self, service, status):
        self.service = service
        self.status = status
        self.stop_event = threading.Event()
        self.thread = None
        self.secret = None
        self.origin = ""
        self.opener = build_opener(NoRedirect())

    def configure(self, origin, secret):
        if self.thread and self.thread.is_alive():
            raise ValueError("请先关闭公网连接")
        origin = portal_origin(origin)
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", secret.strip()):
            raise ValueError("连接密钥应为 32 至 128 位随机字母、数字、下划线或短横线")
        keyring.set_password(PORTAL_CREDENTIALS, origin, secret.strip())
        self.service.store.set(PORTAL_SETTINGS, origin)

    def sign(self, text):
        return hmac.new(self.secret, text.encode(), hashlib.sha256).hexdigest()

    def start(self):
        if self.thread and self.thread.is_alive():
            if self.stop_event.is_set():
                raise ValueError("上一次连接正在关闭，请稍后重试")
            return
        origin = self.service.store.get(PORTAL_SETTINGS, "")
        if not origin:
            raise ValueError("请先配置公网 API 站点和连接密钥")
        self.origin = portal_origin(origin)
        secret = keyring.get_password(PORTAL_CREDENTIALS, self.origin)
        if not secret:
            raise ValueError("请重新保存该站点的连接密钥")
        self.secret = secret.encode()
        self.stop_event.clear()
        self.thread = threading.Thread(target=self.run, daemon=True, name="Jarvis 公网连接")
        self.thread.start()

    def stop(self):
        self.stop_event.set()

    def login_url(self):
        ticket = str(int(time.time()) + 240) + "." + secrets.token_hex(16)
        return self.origin + "/#ticket=" + ticket + "." + self.sign("login:" + ticket)

    def exchange(self, route, payload, scan=False):
        req = Request(self.origin + "/api/bridge/" + route, data=json.dumps(payload).encode(),
                      headers={"Authorization": "Bearer " + self.sign("connector"),
                               "Content-Type": "application/json", "X-Scan": "1" if scan else "0"})
        with self.opener.open(req, timeout=18) as response:
            return json.load(response)

    async def dispatch(self, job, client):
        route, method = job["route"], job["method"]
        raw = base64.b64decode(job["body"], validate=True)
        if route == "keys" or route.startswith("keys/"):
            status = 200
            if method == "GET" and route == "keys/options":
                value = [{"id": project_id(p), "name": p["name"]} for p in self.service.store.projects().values()]
            elif method == "GET" and route == "keys":
                value = self.service.key_rows()
            elif method == "POST" and route == "keys":
                options = json.loads(raw)
                label = options.get("name")
                if not isinstance(label, str) or not 1 <= len(label.strip()) <= 48:
                    return 422, "application/json", b'{"detail":"Invalid name"}'
                scopes = options.get("scopes", ["desktop", "asr", "tts"])
                projects = options.get("projects", [])
                available = {project_id(p) for p in self.service.store.projects().values()}
                if (not isinstance(scopes, list) or not scopes or not all(s in SCOPES for s in scopes)
                        or not isinstance(projects, list) or not all(isinstance(p,str) and p in available for p in projects)
                        or ("review" in scopes and not projects) or ("owner_voice" in scopes and "tts" not in scopes)):
                    return 422, "application/json", json.dumps({"detail":"请选择有效的能力和授权项目"}, ensure_ascii=False).encode()
                random = secrets.token_hex(24)
                token = "jv1_" + random + "_" + self.sign("api:" + random)[:32]
                self.service.grant(label.strip(), scopes, projects, public_token=token)
                value = {"token": token}
            elif method == "DELETE" and route.startswith("keys/"):
                ident = route.split("/")[1]
                key = next((k for k,v in self.service.clients().items() if v.get("public") and v.get("id")==ident), None)
                if key:
                    self.service.revoke(key)
                value = {"ok": True}
            else:
                status, value = 405, {"detail":"不支持的管理操作"}
            return status, "application/json", json.dumps(value, ensure_ascii=False).encode()
        if not route.startswith("v1/") or ".." in route or urlsplit(route).query:
            raise ValueError("接口无效")
        response = await client.request(method, "/api/"+route, content=raw, headers={
            "Authorization":"Bearer "+job["auth"],
            "Content-Type":"audio/wav" if route.endswith("/transcriptions") else "application/json"})
        if len(response.content)>3000000:
            return 413,"application/json",json.dumps({"detail":"音频过长，请缩短文本"},ensure_ascii=False).encode()
        return response.status_code,response.headers.get("content-type","application/json").split(";")[0],response.content

    def run(self):
        async def loop():
            last_scan = 0
            replies = {}
            online = False
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.service.app()),base_url="http://localhost") as client:
                while not self.stop_event.is_set():
                    try:
                        full = time.monotonic()-last_scan>35
                        jobs = self.exchange("poll", {}, full)
                        if full:
                            last_scan=time.monotonic()
                        if not online:
                            self.status("公网 API 已连接")
                            online=True
                        for job in jobs:
                            if self.stop_event.is_set() or job["deadline"]<time.time()*1000:
                                continue
                            ident=job["id"]
                            if ident not in replies:
                                try:
                                    status,mime,body=await self.dispatch(job,client)
                                except Exception:
                                    status,mime,body=503,"application/json",b'{"detail":"Jarvis unavailable"}'
                                replies[ident]=(time.time(),dict(id=ident,status=status,type=mime,
                                    body=base64.b64encode(body).decode("ascii")))
                            if not self.stop_event.is_set() and job["deadline"] >= time.time()*1000:
                                self.exchange("result",replies[ident][1])
                        replies={i:r for i,r in replies.items() if r[0]>time.time()-65}
                        self.stop_event.wait(.15 if jobs else 3)
                    except Exception as exc:
                        if online or not last_scan:
                            logging.warning("公网 API 连接失败 %s",type(exc).__name__)
                        online=False
                        self.status("公网暂未连上，正在重试")
                        self.stop_event.wait(6)
        try:
            asyncio.run(loop())
        finally:
            self.status("公网 API 已关闭")


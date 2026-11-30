"""Claude Code 中英翻译代理。

终端里输入中文，代理先翻成英文送给 Anthropic，再把英文回复按句实时翻回中文。
用法：
    python translate_proxy.py --target https://api.anthropic.com
    ANTHROPIC_BASE_URL=http://127.0.0.1:18767 claude
"""

import argparse
import asyncio
import hashlib
import json
import re
import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path
from urllib.parse import urlsplit

import core

CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
# 句界：排除 3.14 这类小数；换行也可切分
BOUNDARY = re.compile(r"(?<=[^\d])[.!?](?=\s|$)|\n")
FENCE = "```"
FENCE_BLOCK = re.compile(r"(```.*?```)", re.S)
REMINDER = "<system-reminder"
PORT = 18767
MIN_CHUNK = 40
MAX_CHUNK = 200

DROP_REQUEST_HEADERS = {
    "host", "content-length", "content-encoding", "transfer-encoding",
    "connection", "accept-encoding", "keep-alive", "proxy-connection", "upgrade",
}

TRANSLATE_PROMPT = {
    "zh2en": "你是翻译引擎。把用户给出的中文翻译成简洁自然的英文。"
             "必须原样保留 Markdown 结构、代码块、行内代码、URL、文件路径和占位符；只输出译文，不要解释。",
    "en2zh": "你是翻译引擎。把用户给出的英文翻译成简洁自然的中文。"
             "必须原样保留 Markdown 结构、代码块、行内代码、URL、文件路径和占位符；只输出译文，不要解释。",
}


def log(message):
    try:
        print(message, flush=True)
    except Exception:
        pass


# ---------- 配置与翻译引擎 ----------

def load_profile():
    """从贾维斯 SQLite 只读取当前对话模型，不写库。"""
    path = Path(core.ROOT) / "jarvis.sqlite3"
    if not path.is_file():
        raise SystemExit("没有找到贾维斯配置，请先打开一次贾维斯")
    db = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        settings = dict(db.execute("SELECT name, value FROM settings"))
    finally:
        db.close()
    models = json.loads(settings.get("models") or "{}")
    candidates = [models.get(settings.get("model_choice") or ""),
                  models.get(settings.get("fallback") or "")] + list(models.values())
    # 本地模型是 http 地址，翻译引擎需要在线服务，跳过
    for profile in candidates:
        if profile and str(profile.get("url", "")).startswith("https://"):
            return profile
    raise SystemExit("贾维斯里还没有可用的在线对话模型，请先在设置里配置")


class Translator:
    """复用 core.client 的 OpenAI 兼容通道，带双向 LRU 缓存。"""

    def __init__(self, profile, limit=500, timeout=15):
        self.profile = profile
        self.client = core.client(profile)
        self.limit = limit
        self.timeout = timeout
        self.cache = OrderedDict()
        self.lock = threading.Lock()

    @staticmethod
    def _key(direction, text):
        return hashlib.sha256((direction + "\0" + text).encode("utf-8")).hexdigest()

    def _remember(self, key, value):
        with self.lock:
            self.cache[key] = value
            self.cache.move_to_end(key)
            while len(self.cache) > self.limit:
                self.cache.popitem(last=False)

    def translate(self, text, direction):
        if not text.strip():
            return ""
        key = self._key(direction, text)
        with self.lock:
            cached = self.cache.get(key)
            if cached is not None:
                self.cache.move_to_end(key)
                return cached
        try:
            reply = self.client.chat.completions.create(
                model=self.profile["model"],
                messages=[{"role": "system", "content": TRANSLATE_PROMPT[direction]},
                          {"role": "user", "content": text}],
                temperature=0, timeout=self.timeout)
            result = (reply.choices[0].message.content or "").strip()
        except Exception as error:
            log(f"翻译失败（{direction}）：{error}")
            return ""
        if not result:
            return ""
        self._remember(key, result)
        # 反向登记，让下一轮历史回传时直接命中
        back = "en2zh" if direction == "zh2en" else "zh2en"
        self._remember(self._key(back, result), text.strip())
        return result

    async def atranslate(self, text, direction):
        return await asyncio.to_thread(self.translate, text, direction)


def translate_markdown(text, translator, direction="zh2en"):
    """代码围栏内的内容原样保留，只翻普通文字。"""
    out = []
    for piece in FENCE_BLOCK.split(text):
        if not piece:
            continue
        if piece.startswith(FENCE) or not piece.strip():
            out.append(piece)
        else:
            out.append(translator.translate(piece, direction) or piece)
    return "".join(out)


# ---------- 请求改写 ----------

def split_reminder(text):
    pos = text.find(REMINDER)
    if pos < 0:
        return text, ""
    return text[:pos], text[pos:]


def translatable(block):
    if not isinstance(block, dict) or block.get("type") != "text":
        return False
    head, _ = split_reminder(block.get("text") or "")
    return bool(head.strip()) and bool(CJK.search(head)) and not head.lstrip().startswith("<")


def rewrite_text(text, translator):
    head, tail = split_reminder(text)
    if not CJK.search(head) or head.lstrip().startswith("<"):
        return text
    return translate_markdown(head, translator) + tail


def rewrite_messages(body, translator):
    """user 的正文和 assistant 的历史回复都统一转成英文上送，防止模型语言漂移。"""
    for message in body.get("messages") or []:
        if message.get("role") not in ("user", "assistant"):
            continue
        content = message.get("content")
        if isinstance(content, str):
            message["content"] = rewrite_text(content, translator)
        elif isinstance(content, list):
            for block in content:
                if translatable(block):
                    block["text"] = rewrite_text(block["text"], translator)
    return body


def rewrite_body(raw, translator, debug=None):
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
        return raw
    if debug:
        debug("request", body)
    rewrite_messages(body, translator)
    if debug:
        debug("sent", body)
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def rewrite_response(data, content_type, translator, debug=None):
    """非流式响应：把 text block 翻成中文。"""
    if "json" not in content_type:
        return data
    try:
        obj = json.loads(data)
    except json.JSONDecodeError:
        return data
    blocks = obj.get("content") if isinstance(obj, dict) else None
    changed = False
    for block in blocks or []:
        if isinstance(block, dict) and block.get("type") == "text" and (block.get("text") or "").strip():
            text = translate_markdown(block["text"], translator, "en2zh")
            if text:
                block["text"] = text
                changed = True
    if not changed:
        return data
    if debug:
        debug("response", obj)
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


# ---------- SSE 流式改写 ----------

def delta_event(index, text):
    data = {"type": "content_block_delta", "index": index,
            "delta": {"type": "text_delta", "text": text}}
    return ("event: content_block_delta\ndata: " +
            json.dumps(data, ensure_ascii=False) + "\n\n").encode("utf-8")


class StreamRewriter:
    """reader 按 SSE 事件边界切分并缓冲，writer 顺序翻译后写出，保证同一 index 保序。"""

    def __init__(self, translator, debug=None, limit=3):
        self.translator = translator
        self.debug = debug
        self.limit = limit
        self.state = {}
        self.pending = set()

    async def run(self, response):
        queue = asyncio.Queue()
        self.semaphore = asyncio.Semaphore(self.limit)
        reader = asyncio.create_task(self._read(response, queue))
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                if item[0] == "raw":
                    yield item[1]
                else:
                    # 翻译任务在入队时就已并发启动，这里只按入队顺序取结果
                    yield delta_event(item[1], await item[2])
        finally:
            reader.cancel()
            for task in list(self.pending):
                task.cancel()

    def _queue_text(self, index, chunk, queue):
        """先启动翻译任务再入队，保证多句并发、输出保序。"""
        task = asyncio.create_task(self._translate(index, chunk))
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)
        queue.put_nowait(("text", index, task))

    async def _translate(self, index, chunk):
        async with self.semaphore:
            text = await self.translator.atranslate(chunk, "en2zh") or chunk
        if self.debug:
            self.debug("translate", {"index": index, "en": chunk, "zh": text})
        return text

    async def _read(self, response, queue):
        lines = []
        try:
            async for line in response.aiter_lines():
                if line == "":
                    if lines:
                        self._event(lines, queue)
                        lines = []
                    continue
                lines.append(line)
            if lines:
                self._event(lines, queue)
            for index in list(self.state):
                self._flush(index, queue)
        except Exception as error:
            log(f"读取上游流失败：{error}")
        finally:
            queue.put_nowait(None)

    def _event(self, lines, queue):
        raw = ("\n".join(lines) + "\n\n").encode("utf-8")
        name, payload = "", []
        for line in lines:
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                payload.append(line[5:].lstrip())
        data = "\n".join(payload)
        if not name and data:
            try:
                name = json.loads(data).get("type", "")
            except (json.JSONDecodeError, AttributeError):
                pass
        if name == "content_block_delta":
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                obj = None
            delta = (obj or {}).get("delta") or {}
            if delta.get("type") == "text_delta" and isinstance(obj.get("index"), int):
                self._feed(obj["index"], delta.get("text") or "", queue)
                return
        elif name == "content_block_stop":
            try:
                index = json.loads(data).get("index")
            except (json.JSONDecodeError, AttributeError):
                index = None
            if isinstance(index, int):
                self._flush(index, queue)
        queue.put_nowait(("raw", raw))

    def _feed(self, index, text, queue):
        state = self.state.setdefault(index, {"buf": "", "fence": False})
        while text:
            if state["fence"]:
                pos = text.find(FENCE)
                if pos < 0:
                    queue.put_nowait(("raw", delta_event(index, text)))
                    return
                queue.put_nowait(("raw", delta_event(index, text[:pos + 3])))
                state["fence"] = False
                text = text[pos + 3:]
                continue
            pos = text.find(FENCE)
            state["buf"] += text if pos < 0 else text[:pos]
            self._drain(index, state, queue)
            if pos < 0:
                return
            # 代码围栏开始：先送出已完成的普通文本，再原样透传反引号
            self._flush(index, queue)
            queue.put_nowait(("raw", delta_event(index, FENCE)))
            state["fence"] = True
            text = text[pos + 3:]

    def _drain(self, index, state, queue):
        while True:
            buf = state["buf"]
            cut = -1
            for match in BOUNDARY.finditer(buf):
                if match.end() >= MIN_CHUNK:
                    cut = match.end()
                    break
            if cut < 0 and len(buf) >= MAX_CHUNK:
                cut = buf.rfind(" ", MIN_CHUNK, MAX_CHUNK)
                cut = MAX_CHUNK if cut < MIN_CHUNK else cut + 1
            if cut <= 0:
                return
            self._queue_text(index, buf[:cut], queue)
            state["buf"] = buf[cut:]

    def _flush(self, index, queue):
        state = self.state.get(index)
        if not state or not state["buf"]:
            return
        if state["buf"].strip():
            self._queue_text(index, state["buf"], queue)
        else:
            queue.put_nowait(("raw", delta_event(index, state["buf"])))
        state["buf"] = ""


# ---------- 调试记录 ----------

def redact(value):
    if isinstance(value, dict):
        return {k: "***" if k.lower() in {"x-api-key", "authorization"} else redact(v)
                for k, v in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


class Debug:
    def __init__(self, path):
        self.path = Path(path)

    def __call__(self, kind, data):
        record = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "kind": kind, "data": redact(data)}
        with open(self.path, "a", encoding="utf-8") as file:
            file.write(json.dumps(record, ensure_ascii=False) + "\n")


# ---------- 服务 ----------

def check_target(target, port):
    url = urlsplit(target)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise SystemExit(f"目标地址无效：{target}")
    default = 443 if url.scheme == "https" else 80
    if url.hostname in {"127.0.0.1", "localhost", "::1"} and (url.port or default) == port:
        raise SystemExit("代理目标指向了自己，会形成死循环，请更换 --target")


def make_app(translator, target, debug=None):
    from fastapi import FastAPI, Request
    from fastapi.responses import Response, StreamingResponse
    import httpx
    from starlette.background import BackgroundTask

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    http = httpx.AsyncClient(trust_env=False,
                             timeout=httpx.Timeout(connect=10, read=None, write=60, pool=30))
    root = target.rstrip("/")

    @app.get("/__health")
    async def health():
        return {"ok": True, "target": root, "model": translator.profile.get("model", "")}

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    async def forward(path: str, request: Request):
        raw = await request.body()
        if request.method == "POST" and path.strip("/") == "v1/messages" and raw:
            raw = rewrite_body(raw, translator, debug)
        url = root + "/" + path
        if request.url.query:
            url += "?" + request.url.query
        headers = {k: v for k, v in request.headers.items() if k.lower() not in DROP_REQUEST_HEADERS}
        upstream = http.build_request(request.method, url, content=raw, headers=headers)
        response = await http.send(upstream, stream=True)
        content_type = response.headers.get("content-type", "")
        if "text/event-stream" not in content_type:
            data = await response.aread()
            await response.aclose()
            return Response(content=rewrite_response(data, content_type, translator, debug),
                            status_code=response.status_code,
                            headers={"content-type": content_type or "application/json"})
        rewriter = StreamRewriter(translator, debug)
        return StreamingResponse(rewriter.run(response), media_type="text/event-stream",
                                 headers={"cache-control": "no-cache", "x-accel-buffering": "no"},
                                 background=BackgroundTask(response.aclose))

    return app


def main():
    parser = argparse.ArgumentParser(description="Claude Code 中英翻译代理")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--target", default="https://api.anthropic.com",
                        help="真正的上游地址；用中转站时填中转地址")
    parser.add_argument("--debug", nargs="?", const=str(Path(core.ROOT) / "translate_proxy.jsonl"),
                        help="把请求/译文写成 jsonl，便于排查")
    args = parser.parse_args()
    check_target(args.target, args.port)
    try:
        translator = Translator(load_profile())
    except SystemExit:
        raise
    except Exception as error:
        raise SystemExit(f"翻译模型不可用：{error}")
    debug = Debug(args.debug) if args.debug else None
    app = make_app(translator, args.target, debug)
    import uvicorn

    log(f"翻译代理已启动：http://127.0.0.1:{args.port} -> {args.target}")
    log(f"翻译模型：{translator.profile.get('name')} / {translator.profile.get('model')}")
    log(f"使用方式：ANTHROPIC_BASE_URL=http://127.0.0.1:{args.port} claude")
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning", log_config=None)


if __name__ == "__main__":
    main()

"""本机面板的只读状态和实时电平。"""

from collections import OrderedDict, deque
from contextlib import closing
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import math
import os
import sqlite3
import tempfile
import threading
import time
from uuid import uuid4


MAX_ROUNDS = 60
STAGES = {
    "tail_ms", "asr_ms", "model_ms", "tts_ms", "server_audio_ms", "reply_ms",
    "ack_ms", "interrupt_ms", "stop_submit_ms",
}
EVENTS = {
    "speech_end_estimated", "capture_end", "semantic", "pause_limit", "capture_limit", "no_voice",
    "asr_done", "asr_no_text", "asr_error", "wake_unmatched", "input_rejected",
    "speaker_matched", "speaker_unmatched", "speaker_unverified",
    "dispatch", "route_chat", "route_desktop", "route_origin", "route_project", "route_memory",
    "model_request", "model_first_text", "model_done", "model_error", "tool_begin", "tool_end",
    "tool_timeout", "permission_denied", "tts_submit", "first_audio", "playback_started", "stop_submitted",
}
_rounds = {"desktop": OrderedDict(), "mobile_connected": OrderedDict()}
_lock = threading.Lock()
_meter_lock = threading.Lock()
_levels = {source: deque(maxlen=24) for source in ("input", "output")}
_verification = "none"


def audio_level(source, value):
    now = time.monotonic()
    with _meter_lock:
        levels = _levels[source]
        if levels and now - levels[-1][0] > .45:
            levels.clear()
        levels.append((now, max(0, min(20, round(value / 5)))))


def clear_audio_level(source):
    with _meter_lock:
        _levels[source].clear()


def audio_pcm(pcm, _rate):
    # 只计算电平。播放器原有 PCM 和回声参考路径仍由音频模块管理。
    samples = memoryview(pcm)[:len(pcm) // 4 * 4].cast("h")
    stride = max(1, len(samples) // 320)
    sampled = samples[::stride]
    if sampled:
        rms = math.sqrt(sum(value * value for value in sampled) / len(sampled)) / 32768
        audio_level("output", (20 * math.log10(max(rms, .001)) + 60) * 2)


def voiceprint_result(result):
    global _verification
    with _meter_lock:
        _verification = result


def audio_snapshot():
    now = time.monotonic()
    with _meter_lock:
        snapshot = {source: [value for _, value in levels] if levels and now - levels[-1][0] < .6 else []
                    for source, levels in _levels.items()}
        snapshot["verification"] = _verification
    return snapshot


class _AudioMeterHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(.6)
        super().setup()

    def do_GET(self):
        # 只为 Next.js 的本机中转返回数据，普通网页不能直接读取。
        if (self.path != "/audio" or self.headers.get("Host") != "127.0.0.1:18766"
                or self.headers.get("X-Jarvis-Monitor") != "audio" or self.headers.get("Origin")):
            self.send_error(404)
            return
        payload = json.dumps(audio_snapshot(), separators=(",", ":")).encode("ascii")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        pass


def serve_audio_meter():
    try:
        with HTTPServer(("127.0.0.1", 18766), _AudioMeterHandler) as server:
            server.serve_forever()
    except OSError as error:
        logging.warning("本机声波面板未启动：%s", type(error).__name__)

TASK_STATES = {"pending", "approved", "running", "paused", "needs_review", "failed", "completed", "interrupted"}
RELEASE_STATES = {"unconfigured", "prepared", "running", "unknown", "published_unverified", "published"}
ROLES = {"前端": "frontend", "后端": "backend", "项目实现": "implementation", "部署": "deployment"}
PHASES = {
    "等待任务范围确认": "approval", "准备独立工作区": "workspace",
    "运行登记的检查命令": "checks", "验收 · ": "checks", "独立验收助手核对交付": "review",
    "验收未通过": "review_failed", "核对版本，准备合回本地": "merge",
    "本地交付完成": "delivered", "程序重启": "paused", "已暂停": "paused",
    "需要处理": "failed", "执行已批准的发布": "publishing", "发布完成": "published",
    "发布结果待核对": "publish_review", "发布核对完成": "published", "发布曾中断": "publish_review",
}


def utc_now():
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def start_round(route, input_kind, evidence):
    round_id = uuid4().hex
    with _lock:
        runs = _rounds[route]
        runs[round_id] = {"id": round_id, "at": utc_now(), "route": route, "input": input_kind,
                          "evidence": evidence, "timings": {}}
        if len(runs) > MAX_ROUNDS:
            runs.popitem(last=False)
    return round_id


def timing(round_id, stage, ms):
    if not round_id or stage not in STAGES or type(ms) not in (float, int):
        return
    if not math.isfinite(ms) or not 0 <= ms <= 300_000:
        return
    with _lock:
        for runs in _rounds.values():
            if row := runs.get(round_id):
                row["timings"].setdefault(stage, round(ms))
                return


def event(round_id, name, at=None):
    if not round_id or name not in EVENTS:
        return
    stamp = time.monotonic() if at is None else at
    with _lock:
        row = next((runs[round_id] for runs in _rounds.values() if round_id in runs), None)
        if row is None:
            return
        events = row.setdefault("events", [])
        if len(events) >= 48 or (name in {"first_audio", "playback_started"} and any(e[0] == name for e in events)):
            return
        events.append((name, round(stamp * 1000)))
    logging.info("语音链路 %s %s 单调时钟=%dms", round_id, name, round(stamp * 1000))


def voice_rounds():
    with _lock:
        return [{**row, "timings": row["timings"].copy(), "events": list(row.get("events", []))}
                for runs in _rounds.values() for row in reversed(runs.values()) if row["timings"] or row.get("events")]


def task_phase(phase):
    for prefix, code in PHASES.items():
        if phase.startswith(prefix):
            return code
    if any(phase.startswith(role + " · ") for role in ROLES):
        return "implementation"
    return "unknown"


def task_snapshot(root):
    db_path = (root / "jarvis.sqlite3").resolve().as_uri() + "?mode=ro"
    db = sqlite3.connect(db_path, uri=True, timeout=.25)
    try:
        db.execute("BEGIN")
        rows = db.execute("""SELECT id,state,phase,release_state FROM tasks
            ORDER BY CASE WHEN state='running' OR release_state='running' THEN 0
                          WHEN state IN ('pending','approved','paused','needs_review') THEN 1 ELSE 2 END,
                     id DESC LIMIT 10""").fetchall()
        result = []
        for task_id, state, phase, release in rows:
            steps = db.execute("""SELECT id,role,attempt,state,started,finished FROM task_steps
                                  WHERE task_id=? ORDER BY id DESC LIMIT 12""", (task_id,)).fetchall()
            events = db.execute("""SELECT id,phase,created FROM task_events
                                   WHERE task_id=? ORDER BY id DESC LIMIT 12""", (task_id,)).fetchall()
            result.append({
                "id": task_id, "state": state if state in TASK_STATES else "unknown",
                "phase": task_phase(phase or ""), "release": release if release in RELEASE_STATES else None,
                "steps": [{"id": step_id, "role": ROLES[role], "attempt": attempt,
                           "state": step if step in TASK_STATES else "unknown",
                           "started": started, "finished": finished or None}
                          for step_id, role, attempt, step, started, finished in reversed(steps) if role in ROLES],
                "events": [{"id": event_id, "phase": task_phase(label), "at": at}
                           for event_id, label, at in reversed(events)],
            })
        return result
    finally:
        db.close()


def record_desktop(store, context, app, action, stage, result):
    session, turn, entry = context
    try:
        with store.db() as db:
            db.execute("PRAGMA busy_timeout=250")
            db.execute("""
                INSERT INTO desktop_receipts(session,turn,entry,app,action,stage,result,created)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(session,turn) DO UPDATE SET
                    app=excluded.app, action=excluded.action, stage=excluded.stage, result=excluded.result
                WHERE desktop_receipts.action='feedback'
            """, (session, turn, entry, app, action, stage, result, utc_now()))
    except sqlite3.Error as error:
        logging.warning("桌面回执写入失败：%s", type(error).__name__)


def desktop_feedback(store, context, previous):
    session, turn, entry = context
    try:
        with store.db() as db:
            db.execute("PRAGMA busy_timeout=250")
            if previous and db.execute(
                    "UPDATE desktop_receipts SET feedback=1 WHERE session=? AND turn=?",
                    (session, previous)).rowcount:
                return "已给上一轮桌面回执标记「用户反馈没打开」，可以和窗口核对结果对照。"
            db.execute("""
                INSERT INTO desktop_receipts(session,turn,entry,app,action,stage,result,feedback,created)
                VALUES(?,?,?,'','feedback',?,?,1,?) ON CONFLICT(session,turn) DO NOTHING
            """, (session, previous or turn, entry, "no_dispatch" if previous else "unknown", "reported", utc_now()))
        if previous:
            return "已记录。上一轮没有操作回执，卡点待核对。"
        return "已记录。当前会话里还无法确定你指的是哪一次。"
    except sqlite3.Error as error:
        logging.warning("桌面故障反馈写入失败：%s", type(error).__name__)
        return "暂时写不了本机故障记录。"


def desktop_receipts(db, limit=10, app=None):
    rows = db.execute("""
        SELECT id,app,action,entry,stage,result,feedback,created FROM desktop_receipts
        WHERE (? IS NULL OR lower(app)=lower(?)) ORDER BY id DESC LIMIT ?
    """, (app, app, limit))
    return [dict(zip(("id", "app", "action", "entry", "stage", "result", "feedback", "at"), row))
            for row in rows]


def main():
    import argparse
    from desktop import APP_ALIASES
    from desktop_runtime import USER_DATA

    parser = argparse.ArgumentParser(description="只读查询 Jarvis 本机桌面回执")
    parser.add_argument("--desktop-receipts", metavar="应用", nargs="?", const="", required=True,
                        help="应用名或别名，省略应用名时返回最近回执")
    args = parser.parse_args()
    app = args.desktop_receipts
    app = APP_ALIASES.get(app.casefold(), app) if app else None
    uri = (USER_DATA / "jarvis.sqlite3").as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=.25)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='desktop_receipts'").fetchone():
                parser.exit(1, "当前库还没有桌面回执表，启动新版 Jarvis 后再查询。\n")
            print(json.dumps(desktop_receipts(db, limit=20, app=app), ensure_ascii=False, indent=2))
    except sqlite3.Error as error:
        parser.exit(1, f"本机回执暂不可读（{type(error).__name__}）。\n")


def desktop_work_command(text):
    text = text.strip().rstrip("。？！?!. ")
    if text in {"做到哪了", "现在做到哪了", "刚才做到哪了", "刚才做了什么", "刚刚做了什么",
                "桌面任务进度", "刚才的操作结果", "现在进行到哪了"}:
        return "desktop_progress"
    if text in {"停", "停止", "停下", "停一下", "先停一下", "停止操作", "停止任务", "取消操作", "取消任务", "别点了"}:
        return "desktop_stop"
    return None


def claim_desktop_work(store, context, target):
    session, turn, _ = context
    with store.db() as db:
        inserted = db.execute(
            """INSERT INTO desktop_work(session,turn,target,updated) VALUES(?,?,?,?)
               ON CONFLICT(session,turn) DO NOTHING""",
            (session, turn, target, utc_now())).rowcount
        if inserted:
            return None
        row = db.execute("SELECT state,receipt FROM desktop_work WHERE session=? AND turn=?",
                         (session, turn)).fetchone()
    if row[0] == "running":
        return "这一轮已在处理，请稍等。"
    return row[1] or "这一轮已有操作记录，请先核对结果。"


def finish_desktop_work(store, context, reply, *, cancelled=False):
    session, turn, _ = context
    if reply.startswith(("已打开文件", "已打开 ", "当前已打开 ", "工作表有 ", "已核对输入", "已核对草稿",
                           "已打开「", "已选中「", "已进入")) or reply.endswith("已在前台。"):
        state = "verified"
    else:
        state = "cancelled" if cancelled else "finished"
    with store.db() as db:
        db.execute("UPDATE desktop_work SET state=?,receipt=?,updated=? WHERE session=? AND turn=? AND state='running'",
                   (state, reply[:2500], utc_now(), session, turn))


def desktop_work_status(store):
    with store.db() as db:
        row = db.execute("SELECT target,state,receipt FROM desktop_work ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return "还没有可查询的桌面操作。"
    target, state, receipt = row
    if state == "running":
        return f"上次记录是「{target}」正在处理，目前没有最终回执，请核对软件窗口。"
    if state == "cancelled":
        return "上一次桌面操作已停止等待。" + (" " + receipt if receipt else "")
    return f"上一次是「{target}」。{receipt}"


def desktop_feedback_intent(text):
    return text.strip().rstrip("。！! ") in {"刚才没打开", "刚才没有打开", "刚才没开", "刚才还是没打开"}


def publish(root, state):
    try:
        tasks = task_snapshot(root)
    except sqlite3.Error:
        tasks = None
    receipts = None
    try:
        db_uri = (root / "jarvis.sqlite3").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(db_uri, uri=True, timeout=.25)) as db:
            receipts = desktop_receipts(db)
    except sqlite3.Error:
        pass
    snapshot = {"version": 1, **state, "tasks": tasks, "rounds": voice_rounds(), "desktopReceipts": receipts}
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=root, prefix=".monitor-",
                                         suffix=".tmp", delete=False) as handle:
            temporary = handle.name
            json.dump(snapshot, handle, ensure_ascii=False, separators=(",", ":"))
        os.replace(temporary, root / "monitor-status.json")
        temporary = None
    except OSError as error:
        logging.warning("本机监控快照未更新：%s", type(error).__name__)
    finally:
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass


if __name__ == "__main__":
    main()

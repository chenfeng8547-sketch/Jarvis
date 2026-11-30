"""3.0 高频工具。模型选择工具，本机保留原有授权与操作参数。"""

import json
import logging
import re
import time

from core import client
from dialogue import endpoint_approved, fast_options

TOOL_ENDPOINTS = {"https://api.deepseek.com", "https://ark.cn-beijing.volces.com/api/v3",
                  "https://dashscope.aliyuncs.com/compatible-mode/v1", "https://api.openai.com/v1"}


def memory_intent(question):
    request = question.strip().rstrip("。！？!? ")
    if re.fullmatch(r"(?:请|帮我|请帮我)?(?:查|查看|查一下|列出)(?:一下)?(?:我的|已保存的|已记住的)?记忆", request):
        return "read_memory", ""
    note = re.fullmatch(r"(?:请|帮我|请帮我)?(?:记下|记住|记一下)[：:，, ]*([\s\S]{1,160})", request)
    if note and note[1].strip() and not re.match(r"哪些|什么|了什么", note[1]):
        return "remember_note", note[1].strip()
    return None


def mobile_memory_intent(question):
    request = question.strip().rstrip("。！？!? ")
    removal = re.fullmatch(r"(?:请|帮我|请帮我)?忘掉[：:，, ]*([^\r\n]{1,160})", request)
    if removal and removal[1].strip():
        return "forget_note", removal[1].strip()
    return memory_intent(question)


def memory_result(store, scope, intent, turn_id):
    name, note = intent
    if name == "read_memory":
        notes = [row[1] for row in store.memories(scope)[:5]]
        return "我记下了这些。" + "。".join(notes) + "。" if notes else "这个场景还没有已保存的记忆。"
    if name == "forget_note":
        with store.db() as db:
            turn = db.execute("SELECT input_kind,speaker_check FROM turns WHERE id=?", (turn_id,)).fetchone()
        if not turn or (turn[0] in {"voice", "dictation"} and turn[1] != "matched"):
            return "这次没有核验为本人，请用文字删除这条记忆。"
        if store.forget(scope, note, active_only=True):
            return "已从电脑的记忆里忘掉这条。"
        return "没找到这条记忆。可以先查一下我的记忆，再用完整的那句话删除。"
    from core import memory_candidate, speech_pace

    pace = speech_pace(note)
    # 明确记下的事项可以包含日期，但单轮回答要求不能变成长期习惯。
    if re.match(r"(?:这次|这回|本次|这轮|今天)(?:就|请|先|只|回答|说)", note):
        return "这句是本轮的要求，我没把它设为长期偏好。"
    is_note = re.match(r"(?:明天|后天|今天|下[周星期]|\d{1,2}[月号日点])", note) is not None
    if not is_note and not memory_candidate(note):
        return "我没有把这句话存为长期偏好。你可以直接说明具体要记的内容。"
    topic = "事项：" + note if is_note else "说话节奏" if pace is not None else None
    if not store.remember("通用" if is_note or pace is not None else scope, note, "explicit", True,
                          topic=topic, turn_id=turn_id):
        return "这条记忆没有写入。如果是语音，请用核验通过的本人语音或文字再试。"
    store.invalidate_voice_styles()
    return "记下了。" + note + "。"


def select_tool(store, profile, question, intent, cancel):
    """只向已批准且已知支持 tools 的接口传本轮指令。异常时沿用确定的本地动作。"""
    if not profile or not profile.get("native_tools") or not endpoint_approved(store, profile) or cancel.is_set():
        return False
    url = profile["url"].rstrip("/")
    if url not in TOOL_ENDPOINTS:
        return False
    name, value = intent
    label, description = {
        "open_target": ("target", "打开用户当前明确指定的应用或网址"),
        "read_memory": (None, "查看已保存的个人记忆"),
        "remember_note": ("note", "记下用户明确要求保存的原话"),
    }[name]
    parameters = {"type": "object", "properties": {label: {"type": "string"}} if label else {},
                  "required": [label] if label else [], "additionalProperties": False}
    started = time.monotonic()
    try:
        with client(profile) as api:
            request = api.with_options(timeout=4).chat.completions.create(
                model=profile["model"], stream=True, max_tokens=160,
                messages=[{"role": "system", "content": "只按这条请求判断工具。参数照抄请求中的目标或需保存的内容，不补充和改写。"},
                          {"role": "user", "content": question}],
                tools=[{"type": "function", "function": {"name": name, "description": description,
                                                             "parameters": parameters}}],
                **fast_options(profile))
            calls = {}
            with request:
                for chunk in request:
                    if cancel.is_set() or time.monotonic() - started > 4:
                        return False
                    if not chunk.choices:
                        continue
                    for call in chunk.choices[0].delta.tool_calls or []:
                        fields = calls.setdefault(call.index, ["", ""])
                        if call.function:
                            fields[0] += call.function.name or ""
                            fields[1] += call.function.arguments or ""
            expected = {label: value} if label else {}
            if len(calls) == 1:
                action, raw = next(iter(calls.values()))
                if action == name and json.loads(raw or "{}") == expected:
                    logging.info("原生工具 %s 已确认 %.0f ms", name, (time.monotonic() - started) * 1000)
                    return True
            logging.info("原生工具 %s 无有效调用，沿用本地指令", name)
    except Exception as error:
        logging.info("原生工具 %s 未完成（%s），沿用本地指令", name, type(error).__name__)
    return False

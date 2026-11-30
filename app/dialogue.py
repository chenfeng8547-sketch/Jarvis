"""手机端对话组装：提示词、近期对话、记忆、流式输出与分句。

电脑端现有对话流程留在 jarvis.py；这里只服务手机通道，避免拆动主窗口。
"""
import json
import re
from pathlib import Path

from core import LOCAL_MODEL, client, local_reply_parts, speech_pace

PHONE_PROMPT = Path(__file__).with_name("phone_prompt.txt")
SENTENCE_END = re.compile(r"[。！？!?；;\n]")
MODEL_PRESETS = {
    "OpenAI": ("https://api.openai.com/v1", "gpt-4.1-mini"),
    "豆包（火山方舟）": ("https://ark.cn-beijing.volces.com/api/v3", "doubao-seed-2-0-lite-260428"),
    "通义（阿里百炼）": ("https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-plus"),
}


def fast_options(profile):
    url = profile["url"].rstrip("/")
    model = profile["model"]
    if (url == "https://api.deepseek.com" and model in {"deepseek-flash", "deepseek-v4-flash"}
            or url == MODEL_PRESETS["豆包（火山方舟）"][0] and model.startswith("doubao-seed-2-")):
        return {"extra_body": {"thinking": {"type": "disabled"}}}
    if url == MODEL_PRESETS["通义（阿里百炼）"][0] and model == "qwen-plus":
        return {"extra_body": {"enable_thinking": False}}
    return {}


def reply_mood(question):
    if "赶时间" in question:
        return "简洁"
    if re.search(r"(?:有点|很|太|好|今天)累|难过|心烦|烦躁|想找人聊", question):
        return "温和"
    return "自然"


def approved_style_prompt(profile):
    if not profile.get("wording") and not profile.get("examples") and not profile.get("observed_traits"):
        return ""
    return ("\n以下是已保存的表达资料。observed_traits 来自本人反复出现的说法，仅参考其语气和句式。遵从本轮请求，"
            "覆盖用户提出的每一项，保持实际工具回执和事实。\n" + json.dumps(profile, ensure_ascii=False))


def prompt_text():
    try:
        return PHONE_PROMPT.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return "你是用户的随身助理，直接、简短地用口语回答。"


def recent_dialogue(store, limit=10, budget=4600, *, before_turn=None):
    with store.db() as db:
        rows = db.execute("""SELECT question, reply FROM turns WHERE corrected=0
            AND (? IS NULL OR id < ?) AND reply<>''
            AND route IN ('chat','desktop','memory','mobile') ORDER BY id DESC LIMIT ?""",
            (before_turn, before_turn, limit)).fetchall()
    history, remaining = [], budget
    for question, reply in rows:
        question = (question or "")[:600]
        if not question or remaining <= len(question):
            break
        reply = (reply or "（上一轮没有完成）")[:min(1200, remaining - len(question))]
        history.append((question, reply))
        remaining -= len(question) + len(reply)
    return history


def build_messages(store, question, *, scope="通用", voice=False, before_turn=None):
    memories = store.memories(scope)
    # 同桌面一样，仅使用已确认的措辞、示例和语速偏好。
    pace = speech_pace(question)
    if pace is None:
        pace = next((value for _, note, source, _, _, topic, _ in memories
                     if source == "explicit" and topic == "说话节奏" and (value := speech_pace(note)) is not None), 1.0)
    style = {"pace_factor": pace, "mood": reply_mood(question)}
    rules = [prompt_text(), "当前场景 " + scope + "。当前表达风格 " + style["mood"] + "。"]
    rules.append("紧接最近一轮理解指代：‘它’‘那然后呢’默认延续上一件事；换了话题就跟着换。"
                 "操作回执只证明当时报告的结果，不代表你看到了实时屏幕。")
    if voice:
        rules.append("这是手机语音对话。按用户本轮主要使用的语言回答，保留英文术语。"
                     "默认一两句，先用6到10个汉字直接回答当前问题，以句号收尾，再补充必要细节。不要用空泛应声。语音转写可能缺标点或有同音字，"
                     "只有听错会改变答案时才简短确认那个词。")
    rules.append(approved_style_prompt(store.get("approved_voice_style", {})))
    rules.append("相关记忆（偏好资料）\n" + json.dumps(memories, ensure_ascii=False))
    messages = [{"role": "system", "content": "\n".join(rules)}]
    for old_question, old_reply in reversed(recent_dialogue(store, before_turn=before_turn)):
        messages.extend([{"role": "user", "content": old_question},
                         {"role": "assistant", "content": old_reply}])
    messages.append({"role": "user", "content": question})
    return messages, memories, style


def completion_text(result, profile, cancel=None):
    def content():
        for chunk in result:
            if cancel is not None and cancel.is_set():
                return
            if chunk.choices and chunk.choices[0].delta.content:
                yield chunk.choices[0].delta.content

    return local_reply_parts(content()) if profile == LOCAL_MODEL else content()


def stream_once(profile, messages, cancel=None):
    with client(profile) as api:
        with api.chat.completions.create(model=profile["model"], messages=messages, stream=True,
                                         **fast_options(profile)) as result:
            yield from completion_text(result, profile, cancel)


def profile_snapshot(store, scope="通用", *, compact=False):
    """导出离线人设快照：提示词、显式记忆、表达风格和几句真实对话。"""
    memories = store.memories(scope)
    if compact:
        approved = store.get("approved_voice_style", {})
        pace = next((value for _, note, source, _, _, topic, _ in memories
                     if source == "explicit" and topic == "说话节奏" and (value := speech_pace(note)) is not None), 1.0)
        return {
            "prompt": prompt_text(),
            "memories": [{"scope": row[0], "note": row[1], "topic": row[5]} for row in memories],
            "style": {
                "pace_factor": pace,
                "language_patterns": approved.get("wording", [])[:3],
            },
            "few_shot": approved.get("examples", [])[:2],
        }
    style = store.voice_style(scope)
    with store.db() as db:
        rows = db.execute("""SELECT question, reply FROM turns WHERE corrected=0
            AND route IN ('chat','desktop','memory','mobile') AND length(reply)>20
            ORDER BY id DESC LIMIT 3""").fetchall()
    return {
        "prompt": prompt_text(),
        "memories": [{"scope": row[0], "note": row[1], "source": row[2], "topic": row[5]}
                     for row in memories],
        "style": style,
        "few_shot": [{"user": question, "assistant": reply} for question, reply in reversed(rows)],
    }


def endpoint_approved(store, profile):
    from core import LOCAL_MODEL

    if profile == LOCAL_MODEL:
        return True
    return bool(profile) and profile.get("url") in store.get("approved_endpoints", [])


class SentenceStream:
    """把模型的增量文字切成适合逐句合成的片段。"""

    def __init__(self):
        self.buffer = ""
        self.first = True

    def feed(self, piece):
        self.buffer += piece
        parts = []
        while True:
            match = SENTENCE_END.search(self.buffer)
            if self.first:
                clause = re.search(r"(?<=.{6})[，：,]", self.buffer)
                if clause and (not match or clause.start() < match.start()):
                    match = clause
            if not match or match.end() < 4 and len(self.buffer) < 60:
                break
            parts.append(self.buffer[:match.end()])
            self.buffer = self.buffer[match.end():]
            self.first = False
        if len(self.buffer) >= 60:
            cut = max(self.buffer.rfind("，", 0, 60), self.buffer.rfind(",", 0, 60),
                      self.buffer.rfind("、", 0, 60))
            if cut >= 20:
                parts.append(self.buffer[:cut + 1])
                self.buffer = self.buffer[cut + 1:]
        return [part for part in (chunk.strip() for chunk in parts) if part]

    def flush(self):
        text, self.buffer = self.buffer.strip(), ""
        return [text] if text else []

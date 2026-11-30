"""从本机股票服务读取已经生成的预警。"""
from http.client import HTTPConnection, HTTPException
import json
import os
import re
from urllib.parse import quote, urlencode

GROUPS = ("关注池", "AI算力组")
MAX_RESPONSE = 4 * 1024 * 1024


def stock_intent(question):
    text = re.sub(r"[\s，,。！？!?]", "", question)
    text = re.sub(r"^(?:贾维斯|jarvis|javis)?(?:请|帮我|给我|看一下|看看|查一下|查查)*",
                  "", text, flags=re.I)
    if re.fullmatch(r"(?:最近(?:一个交易日|一次)?|最新(?:一轮)?|今天|今日)?(?:有哪(?:些|几)条?|有没有|有什么|列出|查看)?(?:股票|A股)?盘后预警(?:有哪(?:些|几)条?|是什么|有哪些股票)?", text, re.I):
        return "list", None
    match = re.fullmatch(r"第([一二三123])(?:只|条|个)(?:(?:为什么|为啥)(?:提醒|预警|被提醒|被预警)|(?:的)?(?:原因|详情))", text)
    if match:
        return "reason", "一二三123".index(match[1]) % 3
    match = re.fullmatch(r"(?:打开|查看)(?:第([一二三123])(?:只|条|个)(?:的)?)?(?:股票|预警)?详情(?:页)?", text)
    if match:
        return "open", "一二三123".index(match[1]) % 3 if match[1] else None
    return None


def spoken_stock_result(text):
    """代码留在文字结果里，念日期、数量和名称。"""
    text = re.sub(r"（[0-9]{6}\.(?:SH|SZ|BJ)）", "", text)
    return re.sub(r"(\d{4})-0?(\d{1,2})-0?(\d{1,2})", r"\1年\2月\3日", text).replace("；", "。").replace(";", "。")


def fetch_alerts(**params):
    connection = HTTPConnection("127.0.0.1", 8001, timeout=3)
    try:
        path = "/api/risk/alerts" + ("?" + urlencode(params) if params else "")
        connection.request("GET", path, headers={"Accept": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"HTTP {response.status}")
        body = response.read(MAX_RESPONSE + 1)
        if len(body) > MAX_RESPONSE:
            raise ValueError("响应超过大小限制")
        data = json.loads(body)
        if (not isinstance(data, dict) or data.get("source") not in {"pilot", "history"}
                or not isinstance(data.get("rows"), list) or not isinstance(data.get("groups"), dict)):
            raise ValueError("响应格式不符")
        return data
    finally:
        connection.close()


def alert_identity(row, day, source):
    code, group = row.get("ts_code"), row.get("group")
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}\.(?:SH|SZ|BJ)", code) or group not in GROUPS:
        raise ValueError("预警标识不符")
    return (code, day, group, source)


def stock_reply(command, previous, cancel):
    action, index = command
    if cancel.is_set():
        return "已取消查询。", previous
    if action != "list" and not previous:
        return "请先说「最近有哪些盘后预警」，我才能按刚才的名单找详情。", None
    try:
        if action == "list":
            data = fetch_alerts()
            day, source = data.get("day"), data["source"]
            if day is None:
                return "股票项目目前没有盘后预警记录。", None
            if not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                raise ValueError("判断日格式不符")
            rows = [row for group in GROUPS
                    for row in sorted((r for r in data["rows"] if r.get("group") == group and r.get("candidate")),
                                      key=lambda r: r.get("rank") or 0) if row.get("alert_flag")]
            focus = [alert_identity(row, day, source) for row in rows[:3]]
            label = "正式盘后记录" if source == "pilot" else "历史样例"
            message = f"{day} 的{label}，" + (f"共 {len(rows)} 条预警。" if rows else "当前可评估股票零预警。")
            if data.get("partial"):
                message += "部分行情缺失或计算窗口不足。"
            expected, scheduled = data.get("expected_date"), data.get("last_scheduled_day")
            if source == "pilot" and expected and day < expected and (not scheduled or expected <= scheduled):
                message += f"截至 {expected} 仍在等待更新。"
            if focus:
                message += "；".join(f"第 {n} 条，{row.get('name') or code}（{code}）"
                                    for n, (row, (code, *_)) in enumerate(zip(rows, focus), 1)) + "。"
            return message, (focus, 0) if focus else None

        choices, selected = previous
        index = selected if index is None else index
        if index >= len(choices):
            return "刚才展示的预警里没有这一项。", previous
        code, day, group, source = choices[index]
        data = fetch_alerts(code=code, day=day, group=group, source=source)
        rows = data["rows"]
        if (data.get("day") != day or data["source"] != source or len(rows) != 1
                or alert_identity(rows[0], day, source) != choices[index] or not rows[0].get("alert_flag")):
            return "这条预警的原记录无法核对，请重新查询名单。", previous
        row = rows[0]
        if action == "open":
            if cancel.is_set():
                return "已取消打开详情。", previous
            url = "http://127.0.0.1:3000/alerts/" + quote(code, safe="") + "?" + urlencode(
                {"source": source, "day": day, "group": group})
            os.startfile(url)
            return f"已把 {code} 在 {day} 的预警详情交给浏览器。", (choices, index)
        reason = row.get("signal_reason") or "记录里没有具体原因。"
        rank, summary = row.get("rank"), data["groups"].get(group)
        if rank and summary:
            reason = reason.rstrip("。 ") + "。"
            reason += f"{group}共有 {summary['candidates']} 只候选，它排第 {rank}，本次取前 {summary['quota']} 只。"
        label = "正式盘后记录" if source == "pilot" else "历史样例"
        return f"{day} 的{label}，{row.get('name') or code}（{code}）。{reason}", (choices, index)
    except (OSError, HTTPException):
        return "本机股票服务暂时无法连接，请确认股票项目的后端已启动。", None if action == "list" else previous
    except (ValueError, TypeError, AttributeError, KeyError):
        return "本机股票服务暂时未返回可核对的预警。", None if action == "list" else previous

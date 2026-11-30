"""手机配对码与设备令牌。令牌只以 SHA-256 存在 settings 表，电脑端可随时吊销。"""
import hashlib
import secrets
import time

PAIR_TTL = 120
MAX_FAILS = 5
PAIRING_KEY = "mobile_pairing"
TOKENS_KEY = "mobile_tokens"


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def new_pairing(store):
    code = "".join(secrets.choice("0123456789") for _ in range(6))
    store.set(PAIRING_KEY, {"hash": _digest(code), "expires": time.time() + PAIR_TTL, "fails": 0})
    return code, PAIR_TTL


def pending(store):
    record = store.get(PAIRING_KEY)
    if not record or record.get("fails", 0) >= MAX_FAILS:
        return None
    remaining = int(record.get("expires", 0) - time.time())
    return remaining if remaining > 0 else None


def redeem(store, code, label="手机"):
    record = store.get(PAIRING_KEY)
    if not record:
        raise ValueError("没有待用的配对码，请让电脑重新生成")
    if time.time() > record.get("expires", 0) or record.get("fails", 0) >= MAX_FAILS:
        store.set(PAIRING_KEY, None)
        raise ValueError("配对码已过期，请让电脑重新生成")
    if not secrets.compare_digest(_digest(code.strip()), record.get("hash", "")):
        fails = record.get("fails", 0) + 1
        store.set(PAIRING_KEY, None if fails >= MAX_FAILS else {**record, "fails": fails})
        raise ValueError("配对码不正确" if fails < MAX_FAILS else "错误次数过多，请让电脑重新生成")
    # 配对码单次有效：配对成功立即作废，避免被他人重放。
    store.set(PAIRING_KEY, None)
    token = secrets.token_urlsafe(32)
    device_id = secrets.token_hex(6)
    devices = store.get(TOKENS_KEY, {})
    devices[device_id] = {"hash": _digest(token), "label": (label or "手机").strip()[:40],
                          "created": time.time()}
    store.set(TOKENS_KEY, devices)
    return token, device_id


def verify(store, token):
    if not token:
        return None
    digest = _digest(token)
    for device_id, device in store.get(TOKENS_KEY, {}).items():
        if secrets.compare_digest(device.get("hash", ""), digest):
            return {"id": device_id, "label": device.get("label", ""), "created": device.get("created", 0)}
    return None


def devices(store):
    return [{"id": device_id, "label": device.get("label", ""), "created": device.get("created", 0)}
            for device_id, device in store.get(TOKENS_KEY, {}).items()]


def revoke(store, device_id):
    tokens = store.get(TOKENS_KEY, {})
    if device_id not in tokens:
        return False
    tokens.pop(device_id)
    store.set(TOKENS_KEY, tokens)
    return True

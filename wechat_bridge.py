#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
wechat_bridge.py — WeChat iLink bridge for AI agents (single file)

协议依据：腾讯官方 openclaw-weixin（iLink Bot API）。
子命令：
  login                 取登录二维码并保存（不阻塞），生成 login-qr.png
  wait-login            轮询扫码状态，confirmed 后原子保存 session.json
  serve                 notifyStart -> 长轮询收消息 -> inbox；扫描 outbox 发送回复
  send <mid> <text>     把一条回复放入 outbox/queue 并立即尝试发送一次
  status                输出脱敏状态 JSON

安全约定：bot_token / context_token 绝不全文打印或写日志，一律只留后 4 位掩码。
根目录可由环境变量 WECHAT_BRIDGE_HOME 覆盖（供测试）。
"""

import argparse
import base64
import json
import os
import random
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

# ---------------------------------------------------------------- constants

DEFAULT_BASE = "https://ilinkai.weixin.qq.com"
CHANNEL_VERSION = "2.4.8"
APP_ID = "bot"
BOT_TYPE = "3"

GET_UPDATES_TIMEOUT_S = 45          # 长轮询 HTTP 超时
SEND_TIMEOUT_S = 30
LOGIN_POLL_INTERVAL_S = 2
LOGIN_POLL_TIMEOUT_S = 300
OUTBOX_MAX_ATTEMPTS = 3
BACKOFF_START_S = 2
BACKOFF_MAX_S = 30
SESSION_PAUSED_SLEEP_S = 60        # ret == -14 时暂停
MAX_PROCESSED_IDS = 500
TOKEN_HISTORY_KEEP = 10


def client_version_str():
    """版本 2.4.8 按 0x00MMNNPP 编码为十进制字符串。"""
    parts = [int(p) for p in CHANNEL_VERSION.split(".")]
    while len(parts) < 3:
        parts.append(0)
    mm, nn, pp = parts[0], parts[1], parts[2]
    return str((mm << 16) | (nn << 8) | pp)


def base_info():
    return {"channel_version": CHANNEL_VERSION, "bot_agent": os.environ.get("WECHAT_BRIDGE_AGENT", "wechat-ilink-bridge")}


class BridgeError(Exception):
    """可预期的业务/网络错误：友好报错，不抛栈。"""


# ---------------------------------------------------------------- paths

def bridge_home():
    env = os.environ.get("WECHAT_BRIDGE_HOME", "").strip()
    if env:
        return Path(env).expanduser()
    return Path(__file__).resolve().parent


HOME = bridge_home()
STATE_DIR = HOME / "state"
INBOX_DIR = HOME / "inbox"
OUTBOX_DIR = HOME / "outbox"
QUEUE_DIR = OUTBOX_DIR / "queue"
SENT_DIR = OUTBOX_DIR / "sent"
FAILED_DIR = OUTBOX_DIR / "failed"
LOGS_DIR = HOME / "logs"

SESSION_FILE = STATE_DIR / "session.json"
LOGIN_FILE = STATE_DIR / "login.json"
CURSOR_FILE = STATE_DIR / "cursor.json"
HEALTH_FILE = STATE_DIR / "health.json"
TOKEN_HISTORY_FILE = STATE_DIR / "token_history.json"
LOG_FILE = LOGS_DIR / "bridge.log"
QR_PNG_FILE = HOME / "login-qr.png"
QR_URL_FILE = HOME / "login-url.txt"


def ensure_dirs():
    for d in (STATE_DIR, INBOX_DIR, QUEUE_DIR, SENT_DIR, FAILED_DIR, LOGS_DIR):
        d.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------- helpers

def mask(value):
    """只保留后 4 位，其余掩码。日志/输出中凡凭据一律走这里。"""
    if value is None:
        return None
    s = str(value)
    if len(s) <= 4:
        return "***"
    return "***" + s[-4:]


def now_ts():
    return time.time()


def atomic_write_json(path, obj, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    data = json.dumps(obj, ensure_ascii=False, indent=2)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def log(msg):
    """写 logs/bridge.log（带时间戳）并回显 stderr。调用方保证不含凭据全文。"""
    line = "%s %s" % (datetime.now().isoformat(timespec="seconds"), msg)
    try:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    print(line, file=sys.stderr, flush=True)


def write_health(last_error):
    try:
        atomic_write_json(HEALTH_FILE, {"ts": now_ts(), "last_error": last_error}, mode=0o644)
    except OSError:
        pass


# ---------------------------------------------------------------- HTTP

def _wechat_uin():
    n = random.SystemRandom().randint(0, 0xFFFFFFFF)
    return base64.b64encode(str(n).encode("utf-8")).decode("ascii")


def app_headers():
    return {
        "iLink-App-Id": APP_ID,
        "iLink-App-ClientVersion": client_version_str(),
    }


def json_post_headers(bot_token=None):
    h = {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "X-WECHAT-UIN": _wechat_uin(),
    }
    h.update(app_headers())
    if bot_token:
        h["Authorization"] = "Bearer " + bot_token
    return h


def http_request(base, path, method="GET", body_obj=None, headers=None, timeout=30):
    url = base.rstrip("/") + path
    data = None
    if body_obj is not None:
        data = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            detail = ""
        raise BridgeError("HTTP %s: %s" % (e.code, detail))
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise BridgeError("network error: %s" % (e,))
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        raise BridgeError("invalid JSON response: %s" % raw[:200])


def bot_post(session, path, body_obj, timeout=30):
    """鉴权 Bot POST：带 Bearer token，请求体合并 base_info。"""
    body = dict(body_obj or {})
    body["base_info"] = base_info()
    return http_request(
        session_base(session), path, method="POST", body_obj=body,
        headers=json_post_headers(bot_token=session.get("bot_token")), timeout=timeout,
    )


def session_base(session):
    return (session or {}).get("baseurl") or DEFAULT_BASE


# ---------------------------------------------------------------- state

def load_session():
    s = read_json(SESSION_FILE, default=None)
    if not s or not s.get("bot_token"):
        return None
    return s


def recent_local_tokens():
    """login 用 local_token_list：本地最近最多 10 个旧 token，没有就空。"""
    tokens = []
    hist = read_json(TOKEN_HISTORY_FILE, default=None)
    if isinstance(hist, list):
        tokens.extend([t for t in hist if isinstance(t, str) and t])
    s = read_json(SESSION_FILE, default=None)
    if s and s.get("bot_token") and s["bot_token"] not in tokens:
        tokens.append(s["bot_token"])
    return tokens[-TOKEN_HISTORY_KEEP:]


def remember_token(token):
    hist = read_json(TOKEN_HISTORY_FILE, default=None)
    if not isinstance(hist, list):
        hist = []
    if token and token not in hist:
        hist.append(token)
    atomic_write_json(TOKEN_HISTORY_FILE, hist[-TOKEN_HISTORY_KEEP:], mode=0o600)


def load_cursor():
    c = read_json(CURSOR_FILE, default=None)
    if not isinstance(c, dict):
        c = {}
    return {
        "get_updates_buf": c.get("get_updates_buf") or "",
        "processed_ids": list(c.get("processed_ids") or []),
        "latest_context": dict(c.get("latest_context") or {}),
    }


def save_cursor(cursor):
    cursor["processed_ids"] = cursor["processed_ids"][-MAX_PROCESSED_IDS:]
    atomic_write_json(CURSOR_FILE, cursor, mode=0o600)


# ---------------------------------------------------------------- login

def cmd_login(_args):
    ensure_dirs()
    base = DEFAULT_BASE
    resp = http_request(
        base, "/ilink/bot/get_bot_qrcode?bot_type=" + BOT_TYPE,
        method="POST", body_obj={"local_token_list": recent_local_tokens()},
        headers=json_post_headers(bot_token=None), timeout=30,
    )
    qrcode = resp.get("qrcode")
    img_url = resp.get("qrcode_img_content")
    if not qrcode or not img_url:
        raise BridgeError("get_bot_qrcode response missing qrcode/qrcode_img_content")
    atomic_write_json(LOGIN_FILE, {"qrcode": qrcode, "base": base, "saved_at": now_ts()})
    out = {"ok": True, "base": base, "login_state": str(LOGIN_FILE)}
    # 生成二维码 PNG：内容是 qrcode_img_content（展示二维码的 URL）
    try:
        import segno  # pure-python, 自带 PNG 输出；由 run.sh 优先使用的 .venv 提供
        qr = segno.make(img_url, error="m")
        qr.save(str(QR_PNG_FILE), scale=8, border=2)
        out["qr_png"] = str(QR_PNG_FILE)
    except Exception as e:
        QR_URL_FILE.write_text(img_url + "\n", encoding="utf-8")
        out["qr_png"] = None
        out["qr_url_file"] = str(QR_URL_FILE)
        out["note"] = "segno unavailable (%s); QR URL written to login-url.txt" % (e,)
    log("login: qrcode fetched (masked %s), base=%s" % (mask(qrcode), base))
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_wait_login(args):
    ensure_dirs()
    state = read_json(LOGIN_FILE, default=None)
    if not state or not state.get("qrcode"):
        raise BridgeError("no login in progress; run `login` first")
    qrcode = state["qrcode"]
    base = state.get("base") or DEFAULT_BASE
    deadline = time.time() + LOGIN_POLL_TIMEOUT_S
    last_status = None
    while time.time() < deadline:
        path = "/ilink/bot/get_qrcode_status?qrcode=" + urllib.parse.quote(str(qrcode), safe="")
        if args.verify_code:
            path += "&verify_code=" + urllib.parse.quote(str(args.verify_code), safe="")
        try:
            resp = http_request(base, path, method="GET", headers=app_headers(), timeout=30)
        except BridgeError as e:
            log("wait-login: poll error: %s" % (e,))
            time.sleep(LOGIN_POLL_INTERVAL_S)
            continue
        status = resp.get("status")
        if status != last_status:
            log("wait-login: status=%s" % (status,))
            last_status = status
        if status in ("wait", "scaned"):
            pass
        elif status == "scaned_but_redirect" or status == "binded_redirect":
            host = resp.get("redirect_host")
            if host:
                base = host if str(host).startswith("http") else "https://" + str(host)
                state["base"] = base
                atomic_write_json(LOGIN_FILE, state)
                log("wait-login: redirect to base=%s" % (base,))
            elif status == "binded_redirect" and resp.get("bot_token"):
                status = "confirmed"  # 落入下方 confirmed 处理
            if status != "confirmed":
                time.sleep(LOGIN_POLL_INTERVAL_S)
                continue
        elif status == "expired":
            print(json.dumps({"ok": False, "error": "qrcode expired; run `login` again"},
                             ensure_ascii=False))
            return 4
        elif status == "need_verifycode":
            print(json.dumps({"ok": False,
                              "error": "verification code required; rerun wait-login --verify-code <CODE>"},
                             ensure_ascii=False))
            return 3
        elif status == "verify_code_blocked":
            print(json.dumps({"ok": False, "error": "verify code blocked; run `login` again"},
                             ensure_ascii=False))
            return 4
        if status == "confirmed":
            bot_token = resp.get("bot_token")
            if not bot_token:
                raise BridgeError("confirmed but bot_token missing in response")
            baseurl = resp.get("baseurl") or base
            if not str(baseurl).startswith("http"):
                baseurl = "https://" + str(baseurl)
            session = {
                "bot_token": bot_token,
                "ilink_bot_id": resp.get("ilink_bot_id"),
                "ilink_user_id": resp.get("ilink_user_id"),
                "baseurl": baseurl,
                "saved_at": now_ts(),
            }
            atomic_write_json(SESSION_FILE, session, mode=0o600)
            remember_token(bot_token)
            log("wait-login: confirmed, bot_id=%s base=%s"
                % (mask(session["ilink_bot_id"]), baseurl))
            print(json.dumps({"ok": True, "logged_in": True,
                              "bot_id": mask(session["ilink_bot_id"]),
                              "baseurl": baseurl}, ensure_ascii=False))
            return 0
        time.sleep(LOGIN_POLL_INTERVAL_S)
    print(json.dumps({"ok": False, "error": "login polling timed out after %ds"
                      % LOGIN_POLL_TIMEOUT_S}, ensure_ascii=False))
    return 5


# ---------------------------------------------------------------- messaging

def send_text(session, to_user_id, context_token, text, client_id=None):
    """调 sendmessage；返回 (ok, error_str)。日志只出现 context_token 掩码。

    client_id 由调用方在同一条回复的多次重试间复用（幂等键），
    避免响应丢失时的重试造成重复送达。"""
    body = {
        "msg": {
            "from_user_id": "",
            "to_user_id": to_user_id,
            "client_id": client_id or ("muse-" + uuid.uuid4().hex),
            "message_type": 2,
            "message_state": 2,
            "context_token": context_token,
            "item_list": [{"type": 1, "text_item": {"text": text}}],
        }
    }
    try:
        resp = bot_post(session, "/ilink/bot/sendmessage", body, timeout=SEND_TIMEOUT_S)
    except BridgeError as e:
        return False, str(e)
    ret = resp.get("ret")
    errcode = resp.get("errcode")
    # 与官方插件一致：sendMessage 只在 ret/errcode 明确非零时判失败；
    # 响应缺少 ret（或空响应体）不触发失败检查，按成功处理。
    if ret in (0, None) and errcode in (0, None):
        log("sendmessage ok -> user=%s ctx=%s" % (mask(to_user_id), mask(context_token)))
        return True, None
    return False, "sendmessage ret=%s errcode=%s errmsg=%s" % (
        ret, errcode, resp.get("errmsg"))


def notify(session, start=True):
    path = "/ilink/bot/msg/notifystart" if start else "/ilink/bot/msg/notifystop"
    try:
        bot_post(session, path, {}, timeout=15)
        log("notify %s ok" % ("start" if start else "stop"))
    except BridgeError as e:
        log("notify %s failed (warning only): %s" % ("start" if start else "stop", e))


def _move(src, dst_dir):
    dst = dst_dir / src.name
    os.replace(src, dst)
    return dst


def process_outbox_once(session):
    """扫描 outbox/queue 发送一轮；返回统计。失败有限重试 3 次 + 退避。"""
    stats = {"sent": 0, "failed": 0, "deferred": 0}
    if not QUEUE_DIR.exists():
        return stats
    for qfile in sorted(QUEUE_DIR.glob("*.json")):
        item = read_json(qfile, default=None)
        if not isinstance(item, dict) or "message_id" not in item:
            _move(qfile, FAILED_DIR)
            stats["failed"] += 1
            continue
        nr = item.get("next_retry_at") or 0
        if nr and now_ts() < nr:
            stats["deferred"] += 1
            continue
        mid = str(item["message_id"])
        inbox_rec = read_json(INBOX_DIR / (mid + ".json"), default=None)
        ctx = inbox_rec.get("context_token") if inbox_rec else None
        if inbox_rec and not ctx:
            # 兜底：inbox 记录被改写丢了 context_token 时，
            # 用游标里该用户最新会话保存的令牌（handle_inbound 每条入站都会存）。
            cur = read_json(CURSOR_FILE, default=None) or {}
            latest = (cur.get("latest_context") or {}).get(
                str(inbox_rec.get("from_user_id"))) or {}
            if latest.get("context_token"):
                ctx = latest["context_token"]
                log("outbox: message %s using latest_context fallback ctx=%s"
                    % (mid, mask(ctx)))
        if not inbox_rec or not ctx:
            item["attempts"] = int(item.get("attempts") or 0) + 1
            item["last_error"] = "inbox record/context_token not found for message_id=%s" % mid
            atomic_write_json(qfile, item, mode=0o644)
            _move(qfile, FAILED_DIR)
            log("outbox: message %s -> failed (%s)" % (mid, item["last_error"]))
            stats["failed"] += 1
            continue
        if not item.get("client_id"):
            # 首次尝试前生成并落盘 client_id，之后每次重试复用同一个，
            # 让服务端有机会按 client_id 去重（发送响应被掐断时防重复送达）。
            item["client_id"] = "muse-" + uuid.uuid4().hex
            atomic_write_json(qfile, item, mode=0o644)
        ok, err = send_text(session, inbox_rec.get("from_user_id"),
                            ctx, item.get("text") or "",
                            client_id=item["client_id"])
        if ok:
            _move(qfile, SENT_DIR)
            inbox_rec["status"] = "sent"
            inbox_rec["sent_at"] = now_ts()
            atomic_write_json(INBOX_DIR / (mid + ".json"), inbox_rec)
            stats["sent"] += 1
        else:
            attempts = int(item.get("attempts") or 0) + 1
            item["attempts"] = attempts
            item["last_error"] = err
            if attempts >= OUTBOX_MAX_ATTEMPTS:
                atomic_write_json(qfile, item, mode=0o644)
                _move(qfile, FAILED_DIR)
                log("outbox: message %s -> failed after %d attempts: %s" % (mid, attempts, err))
                stats["failed"] += 1
            else:
                item["next_retry_at"] = now_ts() + min(BACKOFF_START_S * (2 ** attempts), BACKOFF_MAX_S)
                atomic_write_json(qfile, item, mode=0o644)
                log("outbox: message %s attempt %d failed, will retry: %s" % (mid, attempts, err))
                stats["deferred"] += 1
    return stats


def extract_text(msg):
    """返回 (kind, text)。type1 文本；type3 语音取转写 text；2/4/5 等为 unsupported。"""
    texts = []
    for item in msg.get("item_list") or []:
        t = item.get("type")
        if t == 1:
            txt = (item.get("text_item") or {}).get("text")
            if txt:
                texts.append(txt)
        elif t == 3:
            txt = (item.get("voice_item") or {}).get("text")
            if txt:
                texts.append(txt)
    if texts:
        return "text", "\n".join(texts)
    return "unsupported", ""


def handle_inbound(msg, session, cursor):
    mid = msg.get("message_id")
    if mid is None:
        return
    mid_key = mid
    if mid_key in cursor["processed_ids"]:
        return
    cursor["processed_ids"].append(mid_key)
    owner = session.get("ilink_user_id")
    # 只处理绑定用户本人发来、无 group_id、message_type==1 的私聊消息
    if msg.get("from_user_id") != owner or msg.get("group_id") or msg.get("message_type") != 1:
        log("inbound skipped: mid=%s from=%s (not owner dm)" % (mid, mask(msg.get("from_user_id"))))
        return
    kind, text = extract_text(msg)
    rec = {
        "message_id": mid,
        "from_user_id": msg.get("from_user_id"),
        "context_token": msg.get("context_token"),
        "text": text,
        "kind": kind,
        "create_time_ms": msg.get("create_time_ms"),
        "received_at": now_ts(),
        "status": "pending",
    }
    atomic_write_json(INBOX_DIR / (str(mid) + ".json"), rec)
    if msg.get("context_token"):
        cursor["latest_context"][str(msg.get("from_user_id"))] = {
            "context_token": msg.get("context_token"),
            "message_id": mid,
        }
    log("inbound saved: mid=%s kind=%s ctx=%s" % (mid, kind, mask(msg.get("context_token"))))


_stop = False


def _signal_handler(_signum, _frame):
    global _stop
    _stop = True


def cmd_serve(_args):
    ensure_dirs()
    session = load_session()
    if not session:
        raise BridgeError("not logged in; run `login` + `wait-login` first")
    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)
    cursor = load_cursor()
    last_error = None
    backoff = BACKOFF_START_S
    notify(session, start=True)
    log("serve: started, bot_id=%s base=%s"
        % (mask(session.get("ilink_bot_id")), session_base(session)))
    try:
        while not _stop:
            write_health(last_error)
            try:
                resp = bot_post(session, "/ilink/bot/getupdates",
                                {"get_updates_buf": cursor["get_updates_buf"] or ""},
                                timeout=GET_UPDATES_TIMEOUT_S)
                ret = resp.get("ret")
                errcode = resp.get("errcode")
                if ret == -14 or errcode == -14:
                    last_error = "account session paused (ret/errcode=-14)"
                    log("serve: %s; sleeping %ds" % (last_error, SESSION_PAUSED_SLEEP_S))
                    write_health(last_error)
                    _interruptible_sleep(SESSION_PAUSED_SLEEP_S)
                    continue
                if ret not in (0, None):
                    raise BridgeError("getupdates ret=%s errcode=%s errmsg=%s"
                                        % (ret, errcode, resp.get("errmsg")))
                new_buf = resp.get("get_updates_buf")
                if new_buf:
                    cursor["get_updates_buf"] = new_buf
                for msg in resp.get("msgs") or []:
                    try:
                        handle_inbound(msg, session, cursor)
                    except Exception as e:  # 单条消息异常不中断主循环
                        log("serve: inbound handling error: %s" % (e,))
                save_cursor(cursor)
                last_error = None
                backoff = BACKOFF_START_S
            except BridgeError as e:
                last_error = str(e)
                log("serve: getupdates error: %s; backoff %ds" % (last_error, backoff))
                write_health(last_error)
                _interruptible_sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX_S)
            try:
                process_outbox_once(session)
            except Exception as e:
                log("serve: outbox error: %s" % (e,))
            write_health(last_error)
            time.sleep(0.2)
    finally:
        write_health(last_error)
        notify(session, start=False)
        log("serve: stopped")
    return 0


def _interruptible_sleep(seconds):
    end = time.time() + seconds
    while not _stop and time.time() < end:
        time.sleep(min(0.5, max(0.0, end - time.time())))


# ---------------------------------------------------------------- send / status

def cmd_send(args):
    ensure_dirs()
    session = load_session()
    if not session:
        print("error: not logged in (no session). Run `login` and `wait-login` first.",
              file=sys.stderr)
        return 2
    mid = str(args.message_id)
    item = {"message_id": args.message_id, "text": args.text,
            "attempts": 0, "created_at": now_ts()}
    qfile = QUEUE_DIR / (mid + ".json")
    atomic_write_json(qfile, item, mode=0o644)
    stats = process_outbox_once(session)
    if (SENT_DIR / (mid + ".json")).exists():
        result = {"ok": True, "status": "sent", "message_id": args.message_id}
    elif (FAILED_DIR / (mid + ".json")).exists():
        failed = read_json(FAILED_DIR / (mid + ".json"), default={}) or {}
        result = {"ok": False, "status": "failed", "message_id": args.message_id,
                  "error": failed.get("last_error")}
    else:
        result = {"ok": True, "status": "queued", "message_id": args.message_id,
                  "note": "queued in outbox; serve will deliver/retry"}
    result["stats"] = stats
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


def cmd_status(_args):
    ensure_dirs()
    session = load_session()
    pending = 0
    if INBOX_DIR.exists():
        for f in INBOX_DIR.glob("*.json"):
            rec = read_json(f, default=None)
            if isinstance(rec, dict) and rec.get("status") == "pending":
                pending += 1
    queued = len(list(QUEUE_DIR.glob("*.json"))) if QUEUE_DIR.exists() else 0
    health = read_json(HEALTH_FILE, default=None)
    heartbeat_age = None
    last_error = None
    if isinstance(health, dict) and health.get("ts"):
        heartbeat_age = round(now_ts() - float(health["ts"]), 1)
        last_error = health.get("last_error")
    out = {
        "logged_in": bool(session),
        "bot_id": mask(session.get("ilink_bot_id")) if session else None,
        "owner": mask(session.get("ilink_user_id")) if session else None,
        "baseurl": session_base(session) if session else DEFAULT_BASE,
        "pending_inbox": pending,
        "queued_outbox": queued,
        "health": {"heartbeat_age_s": heartbeat_age, "last_error": last_error},
        "session_saved_at": session.get("saved_at") if session else None,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


# ---------------------------------------------------------------- main

def build_parser():
    p = argparse.ArgumentParser(prog="wechat_bridge", description="AI agent <-> WeChat iLink bridge")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login", help="fetch login QR code (non-blocking)")
    wl = sub.add_parser("wait-login", help="poll QR status until confirmed (<=300s)")
    wl.add_argument("--verify-code", default=None)
    sub.add_parser("serve", help="run receive/send loop")
    sd = sub.add_parser("send", help="queue a reply for an inbound message_id and try sending")
    sd.add_argument("message_id")
    sd.add_argument("text")
    sub.add_parser("status", help="print masked status JSON")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    handlers = {
        "login": cmd_login,
        "wait-login": cmd_wait_login,
        "serve": cmd_serve,
        "send": cmd_send,
        "status": cmd_status,
    }
    try:
        return handlers[args.cmd](args)
    except BridgeError as e:
        print("error: %s" % (e,), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())

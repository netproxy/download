#!/usr/bin/env python3
"""PushNova Ops · Callback Server.

Handles button callbacks from push notifications. Single-use signed capability
tokens: token = alert_id‖action‖params_hash‖expiry‖HMAC(server_secret).

Endpoints:
  POST /callback  {token, action, params} -> verify 5 checks -> execute -> JSON
  GET  /health    -> {"ok": true}

Only stdlib. No secrets are printed.
"""

import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _b64u_decode(s):
    s += "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s.encode()).decode("utf-8")


class Config:
    def __init__(self):
        self.port = int(os.environ.get("PN_OPS_CALLBACK_PORT", "19091"))
        self.tls = os.environ.get("PN_OPS_CALLBACK_TLS", "1") not in ("0", "no", "false")
        self.cert = os.environ.get("PN_OPS_CALLBACK_CERT", "")
        self.key = os.environ.get("PN_OPS_CALLBACK_KEY", "")
        self.secret_file = os.environ.get("PN_OPS_CALLBACK_SECRET_FILE", "")
        self.actions = [a.strip() for a in
                        os.environ.get("PN_OPS_CALLBACK_ACTIONS",
                                       "ping,collect_diag,report_status,restart_service,"
                                       "reload_service,clean_logs,disk_cleanup").split(",")
                        if a.strip()]
        self.state_dir = os.environ.get("PN_OPS_STATE_DIR", "/var/lib/pushnova-ops")
        self.audit_log = os.path.join(self.state_dir, "callback-audit.log")
        # 可重启的服务白名单（逗号分隔），默认空 = 全部拒绝
        self.services = [s.strip() for s in
                         os.environ.get("PN_OPS_CALLBACK_SERVICES", "").split(",")
                         if s.strip()]
        self._secret = None

    @property
    def secret(self):
        if self._secret is None:
            with open(self.secret_file, "r") as f:
                self._secret = f.readline().strip()
        return self._secret.encode()


CFG = Config()
# 已用 token 缓存 {sha256(token): expiry}，防重放
USED_TOKENS = {}


def audit(action, alert_id, src_ip, ok, detail):
    line = "%s action=%s alert=%s src=%s ok=%d detail=%s\n" % (
        time.strftime("%Y-%m-%d %H:%M:%S"), action, alert_id, src_ip, ok,
        detail.replace("\n", " ")[:500])
    try:
        os.makedirs(os.path.dirname(CFG.audit_log), exist_ok=True)
        with open(CFG.audit_log, "a") as f:
            f.write(line)
    except OSError:
        pass


def prune_used():
    now = time.time()
    for k in [k for k, exp in USED_TOKENS.items() if exp < now]:
        del USED_TOKENS[k]


def verify_token(token):
    """5 项验证，成功返回 (alert_id, action, params_hash, expiry)，失败返回 (None, reason)。"""
    try:
        parts = token.split(".")
        if len(parts) != 5:
            return None, "bad_format"
        b_alert, b_action, params_hash, expiry_s, sig = parts
        expiry = int(expiry_s)
        if time.time() > expiry:
            return None, "expired"
        body = "%s.%s.%s.%s" % (b_alert, b_action, params_hash, expiry_s)
        expect = base64.urlsafe_b64encode(
            hmac.new(CFG.secret, body.encode(), hashlib.sha256).digest()
        ).decode().rstrip("=")
        if not hmac.compare_digest(sig, expect):
            return None, "bad_signature"
        alert_id = _b64u_decode(b_alert)
        action = _b64u_decode(b_action)
        return (alert_id, action, params_hash, expiry), None
    except Exception:
        return None, "bad_token"


def run_cmd(args, timeout=60):
    """数组方式执行，不拼 shell。返回 (ok, output)。"""
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        out = (p.stdout + p.stderr).strip()[:2000]
        return p.returncode == 0, out
    except subprocess.TimeoutExpired:
        return False, "timeout"
    except Exception as e:
        return False, str(e)[:200]


# ---------------------------------------------------------------- 内置动作
def act_ping(params):
    return True, "pong"


def act_collect_diag(params):
    ok1, df = run_cmd(["df", "-h", "/"])
    ok2, up = run_cmd(["uptime"])
    ok3, mem = run_cmd(["free", "-h"])
    return True, "disk:\n%s\nuptime: %s\nmem:\n%s" % (df, up, mem)


def act_report_status(params):
    ok1, load = run_cmd(["cat", "/proc/loadavg"])
    ok2, mem = run_cmd(["free", "-h"])
    ok3, df = run_cmd(["df", "-h", "/"])
    return True, "load: %s\n%s\n%s" % (load.strip(), mem, df)


def act_restart_service(params):
    svc = str(params.get("service", "")).strip()
    if not svc or svc not in CFG.services:
        return False, "service not allowed: %s" % svc
    # 只允许字母数字 ._-@，防注入（虽用数组执行，仍做白名单式校验）
    if not all(c.isalnum() or c in ".-_@" for c in svc):
        return False, "bad service name"
    return run_cmd(["systemctl", "restart", svc], timeout=90)


def act_reload_service(params):
    svc = str(params.get("service", "")).strip()
    if not svc or svc not in CFG.services:
        return False, "service not allowed: %s" % svc
    if not all(c.isalnum() or c in ".-_@" for c in svc):
        return False, "bad service name"
    return run_cmd(["systemctl", "reload", svc], timeout=90)


def act_clean_logs(params):
    try:
        days = int(params.get("days", 7))
    except (TypeError, ValueError):
        return False, "bad days param"
    days = max(1, min(days, 90))
    logdir = str(params.get("dir", "/var/log")).strip()
    # 只允许 /var/log 下
    if not logdir.startswith("/var/log"):
        return False, "dir not allowed"
    return run_cmd(["find", logdir, "-type", "f", "-mtime", "+%d" % days,
                    "-delete"], timeout=120)


def act_disk_cleanup(params):
    outs = []
    ok, out = run_cmd(["apt-get", "clean"], timeout=120)
    outs.append("apt clean: %s" % ("ok" if ok else out[:100]))
    ok, out = run_cmd(["journalctl", "--vacuum-time=7d"], timeout=120)
    outs.append("journal vacuum: %s" % ("ok" if ok else out[:100]))
    return True, "\n".join(outs)


ACTIONS = {
    "ping": act_ping,
    "collect_diag": act_collect_diag,
    "report_status": act_report_status,
    "restart_service": act_restart_service,
    "reload_service": act_reload_service,
    "clean_logs": act_clean_logs,
    "disk_cleanup": act_disk_cleanup,
}


class Handler(BaseHTTPRequestHandler):
    server_version = "PushNovaOps-Callback/1.0"

    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/") in ("", "/health"):
            self._json(200, {"ok": True})
        else:
            self._json(404, {"ok": False, "error": "not_found"})

    def do_POST(self):
        if self.path.rstrip("/") != "/callback":
            self._json(404, {"ok": False, "error": "not_found"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            self._json(400, {"ok": False, "error": "bad_json"})
            return

        token = str(data.get("token", ""))
        action = str(data.get("action", ""))
        params = data.get("params", {}) or {}
        src = self.client_address[0]

        # 1-2: 解析验签 + 有效期
        parsed, reason = verify_token(token)
        if not parsed:
            audit(action, "-", src, 0, "reject:" + reason)
            self._json(403, {"ok": False, "error": reason,
                             "message": "令牌无效或已过期"})
            return
        alert_id, tok_action, params_hash, expiry = parsed

        # token 必须与声明的 action 一致（防拿 A 按钮的 token 调 B）
        if tok_action != action:
            audit(action, alert_id, src, 0, "reject:action_mismatch")
            self._json(403, {"ok": False, "error": "action_mismatch"})
            return

        # params 指纹一致性
        canon = json.dumps(params, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False)
        ph = hashlib.sha256(canon.encode()).hexdigest()
        if not hmac.compare_digest(ph, params_hash):
            audit(action, alert_id, src, 0, "reject:params_tampered")
            self._json(403, {"ok": False, "error": "params_tampered"})
            return

        # 3: 防重放（单次有效）
        prune_used()
        th = hashlib.sha256(token.encode()).hexdigest()
        if th in USED_TOKENS:
            audit(action, alert_id, src, 0, "reject:replayed")
            self._json(403, {"ok": False, "error": "replayed",
                             "message": "该操作已执行过"})
            return

        # 4: 白名单
        if action not in CFG.actions or action not in ACTIONS:
            audit(action, alert_id, src, 0, "reject:not_allowed")
            self._json(403, {"ok": False, "error": "not_allowed"})
            return

        # 执行
        USED_TOKENS[th] = expiry  # 先标记，防并发重放
        try:
            ok, out = ACTIONS[action](params)
        except Exception as e:
            ok, out = False, str(e)[:200]
        audit(action, alert_id, src, 1 if ok else 0, out[:200])
        self._json(200, {"ok": ok,
                         "message": ("✅ " if ok else "❌ ") + out[:500]})


def main():
    if not CFG.secret_file or not os.path.isfile(CFG.secret_file):
        sys.stderr.write("callback secret not found: %s\n" % CFG.secret_file)
        sys.exit(1)
    srv = ThreadingHTTPServer(("0.0.0.0", CFG.port), Handler)
    if CFG.tls:
        import ssl
        if not (CFG.cert and CFG.key and os.path.isfile(CFG.cert)):
            sys.stderr.write("TLS enabled but cert not found\n")
            sys.exit(1)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(CFG.cert, CFG.key)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    sys.stderr.write("callback server on :%d tls=%d actions=%s\n" %
                     (CFG.port, CFG.tls, ",".join(CFG.actions)))
    srv.serve_forever()


if __name__ == "__main__":
    main()

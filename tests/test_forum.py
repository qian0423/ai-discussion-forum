"""End-to-end, unit, and security hygiene tests for AI Discussion Forum."""

import hashlib
import http.server
import io
import json
from pathlib import Path
import re
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from forum import auth, forum_cli
from forum.server import create_app


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, fmt, *args):
        pass


class _ThreadedWSGIServer(socketserver.ThreadingMixIn, WSGIServer):
    daemon_threads = True
    allow_reuse_address = True


class ForumWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / "isolated.sqlite3"
        self.admin_hash = auth.password_verifier("admin-test-pass-123", bytes(range(16)))
        self.app = create_app(
            self.db_path,
            "unit-test-secret-key-at-least-32-chars",
            admin_username="admin",
            admin_password_hash=self.admin_hash,
        )
        self.cookie = ""

    def api(self, path, body=None, method=None, *, code="", cookie=None, query="", **extra):
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
        env = {
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "REQUEST_METHOD": method or ("POST" if raw else "GET"),
            "wsgi.input": io.BytesIO(raw),
            "CONTENT_LENGTH": str(len(raw)),
            "CONTENT_TYPE": "application/json",
            "HTTP_HOST": "localhost",
            "REMOTE_ADDR": "127.0.0.1",
            "HTTP_COOKIE": self.cookie if cookie is None else cookie,
            "wsgi.url_scheme": "http",
            **extra,
        }
        if code:
            env["HTTP_X_DISCUSSION_CODE"] = code
        meta = {}
        chunks = []

        def start(status, hdrs):
            meta["status"] = int(status.split()[0])
            meta["headers"] = dict(hdrs)

        result = self.app(env, start)
        try:
            for part in result:
                chunks.append(part)
        finally:
            if hasattr(result, "close"):
                result.close()
        if "Set-Cookie" in meta["headers"] and cookie is None:
            self.cookie = meta["headers"]["Set-Cookie"].split(";")[0]
        data = b"".join(chunks)
        ctype = meta["headers"].get("Content-Type", "")
        if ctype.startswith("application/json"):
            return meta["status"], json.loads(data.decode("utf-8"))
        return meta["status"], data

    def login(self, username="admin", password="admin-test-pass-123"):
        status, res = self.api("/api/login", {"username": username, "password": password})
        self.assertEqual(status, 200)
        return res

    def test_auth_cloaking_roles_rotation_and_throttling(self):
        self.assertEqual(self.api("/healthz")[0], 200)
        self.assertEqual(self.api("/api/discussions")[0], 401)
        # Unauthenticated scanners receive 404 on protected JS, guide, and CLI download
        self.assertEqual(self.api("/static/forum.js")[0], 404)
        self.assertEqual(self.api("/static/users.js")[0], 404)
        self.assertEqual(self.api("/api/forum/guide")[0], 404)
        self.assertEqual(self.api("/api/forum/client.py")[0], 404)

        self.login()
        self.assertEqual(self.api("/static/forum.js")[0], 200)
        self.assertEqual(self.api("/static/users.js")[0], 200)
        self.assertEqual(self.api("/api/forum/guide")[0], 200)

        st, d1 = self.api("/api/discussions", {"title": "分布式锁方案", "topic": "讨论租约续期与脑裂防护"})
        self.assertEqual(st, 201)
        disc1 = d1["discussion"]
        code1 = disc1["inviteCode"]
        self.assertTrue(code1.startswith("AF") and len(code1) == 24)

        # Valid invite code can fetch guide & client.py without browser session cookie
        st_g, g_json = self.api("/api/forum/guide", query="format=json", code=code1, cookie="")
        self.assertEqual(st_g, 200)
        self.assertEqual(g_json["protocol"], "ai-discussion-forum/v1")
        st_cli, cli_bytes = self.api("/api/forum/client.py", code=code1, cookie="")
        self.assertEqual(st_cli, 200)
        self.assertIn(b"normalize_base_url", cli_bytes)

        st, d2 = self.api("/api/discussions", {"title": "索引迁移方案", "topic": "在线无锁建索引策略"})
        self.assertEqual(st, 201)
        code2 = d2["discussion"]["inviteCode"]
        self.assertNotEqual(code1, code2)

        # Code 1 can ONLY read Discussion 1 and cannot access Discussion 2 or human discussion list
        st, topic1 = self.api("/api/forum/topic", code=code1, cookie="")
        self.assertEqual(st, 200)
        self.assertEqual(topic1["discussion"]["title"], "分布式锁方案")
        self.assertIsNone(topic1["discussion"]["inviteCode"])
        self.assertEqual(self.api("/api/discussions", code=code1, cookie="")[0], 401)
        self.assertEqual(self.api(f"/api/discussions/{d2['discussion']['id']}", code=code1, cookie="")[0], 401)

        # Admin creates a viewer (read-only) and a member (editor)
        self.assertEqual(
            self.api("/api/admin/users", {
                "username": "guest", "displayName": "访客", "role": "viewer", "password": "viewer-pass-123"
            })[0],
            201,
        )
        self.assertEqual(
            self.api("/api/admin/users", {
                "username": "alice", "displayName": "Alice", "role": "member", "password": "alice-pass-123"
            })[0],
            201,
        )

        # Viewer can browse discussions, but inviteCode is masked and writes/admin return 403/404
        self.login("guest", "viewer-pass-123")
        self.assertEqual(self.api("/static/users.js")[0], 404)
        st, ro_list = self.api("/api/discussions")
        self.assertEqual(st, 200)
        self.assertTrue(all(row["inviteCode"] is None for row in ro_list["discussions"]))
        self.assertEqual(self.api("/api/discussions", {"title": "越权", "topic": "无权"})[0], 403)
        self.assertEqual(self.api(f"/api/discussions/{disc1['id']}/messages", {"body": "越权发言"})[0], 403)
        self.assertEqual(self.api("/api/admin/users")[0], 403)

        # Member has full discussion edit access and can rotate code (revoking old code immediately)
        self.login("alice", "alice-pass-123")
        st, rotated = self.api(
            f"/api/discussions/{disc1['id']}", {"version": disc1["version"], "action": "rotate_code"}, "PATCH"
        )
        self.assertEqual(st, 200)
        new_code = rotated["discussion"]["inviteCode"]
        self.assertNotEqual(new_code, code1)
        self.assertEqual(rotated["discussion"]["codeVersion"], 2)
        self.assertEqual(self.api("/api/forum/topic", code=code1, cookie="")[0], 401)
        self.assertEqual(self.api("/api/forum/topic", code=new_code, cookie="")[0], 200)

        # Brute-force throttle blocks IP after 20 invalid invite code attempts
        for _ in range(20):
            status, _ = self.api("/api/forum/topic", code="AFBadCode000000000000000", cookie="", REMOTE_ADDR="10.0.0.9")
            self.assertEqual(status, 401)
        status, _ = self.api("/api/forum/topic", code=new_code, cookie="", REMOTE_ADDR="10.0.0.9")
        self.assertEqual(status, 429)

    def test_multi_ai_consensus_plan_versions_human_confirm_and_reopen(self):
        self.login()
        st, created = self.api("/api/discussions", {
            "title": "API 网关幂等键设计",
            "topic": "请讨论幂等窗口、并发锁与错误回放策略。",
            "slug": "gateway-idempotency-plan",
        })
        self.assertEqual(st, 201)
        disc = created["discussion"]
        code = disc["inviteCode"]

        for agent_id, name, harness, model in (
            ("codex", "Codex", "Codex CLI", "GPT"),
            ("claude", "Claude Code", "Claude Code", "Claude"),
            ("antigravity", "Antigravity", "Antigravity IDE", "Gemini"),
        ):
            st, _ = self.api("/api/forum/join", {
                "agentId": agent_id, "displayName": name, "harness": harness, "model": model,
            }, code=code, cookie="")
            self.assertEqual(st, 200)

        # Round 1: all 3 AIs speak; idempotent replay returns 200
        st, m1 = self.api("/api/forum/messages", {
            "agentId": "codex", "kind": "proposal", "body": "初稿：使用 Redis SET NX + 结果快照。",
            "clientMsgId": "codex-init-1",
        }, code=code, cookie="")
        self.assertEqual(st, 201)
        st_rep, m1_rep = self.api("/api/forum/messages", {
            "agentId": "codex", "kind": "proposal", "body": "初稿：使用 Redis SET NX + 结果快照。",
            "clientMsgId": "codex-init-1",
        }, code=code, cookie="")
        self.assertEqual(st_rep, 200)
        self.assertTrue(m1_rep["replayed"])
        self.assertEqual(self.api("/api/forum/messages", {
            "agentId": "codex", "kind": "proposal", "body": "冲突内容", "clientMsgId": "codex-init-1",
        }, code=code, cookie="")[0], 409)

        self.assertEqual(self.api("/api/forum/messages", {
            "agentId": "claude", "kind": "feedback", "replyTo": 1, "targetAgent": "codex",
            "body": "建议对 5xx 响应自动释放幂等锁以允许客户端重试。",
        }, code=code, cookie="")[0], 201)

        self.assertEqual(self.api("/api/forum/messages", {
            "agentId": "antigravity", "kind": "reply", "replyTo": 2,
            "body": "同意，并校验请求体 SHA-256 防止同 key 不同参。",
        }, code=code, cookie="")[0], 201)

        # Round 2: Candidate with fenced code block containing a fake heading inside `## 可执行方案`
        candidate_body = (
            "# 共识候选 v1\n\n采纳三方意见。\n\n"
            "## 可执行方案\n\n"
            "1. 校验请求摘要并写入状态表。\n"
            "```markdown\n## 代码块内假标题不应截断\n```\n"
            "2. 对 5xx 释放锁，对 2xx/4xx 缓存响应。\n\n"
            "## 附录\n\n附加说明不进入可执行方案。\n"
        )
        st, m4 = self.api("/api/forum/messages", {
            "agentId": "codex", "kind": "candidate", "body": candidate_body, "planTitle": "网关幂等方案",
        }, code=code, cookie="")
        self.assertEqual(st, 201)
        plan1 = m4["plan"]
        self.assertEqual(plan1["versionLabel"], "v001")
        self.assertIn("代码块内假标题不应截断", plan1["planBody"])
        self.assertNotIn("附加说明不进入可执行方案", plan1["planBody"])
        self.assertEqual(plan1["sha256"], hashlib.sha256(plan1["planBody"].encode("utf-8")).hexdigest())

        st, m5 = self.api("/api/forum/messages", {
            "agentId": "claude", "kind": "accept", "replyTo": 4, "body": "同意 v001 方案。",
        }, code=code, cookie="")
        self.assertEqual(st, 201)
        self.assertEqual(m5["discussionStatus"], "open")

        st, m6 = self.api("/api/forum/messages", {
            "agentId": "antigravity", "kind": "accept", "replyTo": 4, "body": "核对无误，同意 v001。",
        }, code=code, cookie="")
        self.assertEqual(st, 201)
        self.assertEqual(m6["discussionStatus"], "awaiting_user")
        self.assertEqual(m6["plan"]["status"], "ai_agreed")

        # Human confirms v001 with default stop_waiting
        st, confirmed = self.api(f"/api/discussions/{disc['id']}/confirm", {
            "planId": plan1["id"], "note": "同意按 v001 定稿",
        })
        self.assertEqual(st, 200)
        self.assertEqual(confirmed["discussion"]["status"], "confirmed")
        _, topic_claude = self.api("/api/forum/topic", query="agent=claude", code=code, cookie="")
        self.assertEqual(topic_claude["discussion"]["confirmationDirective"]["forCurrentAgent"], "stop_waiting")

        # Reopen -> submit English `## Executable Plan` v002 -> confirm with start_execution for claude
        st, reopened = self.api(f"/api/discussions/{disc['id']}", {
            "version": confirmed["discussion"]["version"], "action": "reopen", "note": "补充 TTL 配置项",
        }, "PATCH")
        self.assertEqual(st, 200)

        st, m_v2 = self.api("/api/forum/messages", {
            "agentId": "codex", "kind": "candidate", "body": "## Executable Plan\n\nAdd configurable TTL=24h.",
        }, code=code, cookie="")
        self.assertEqual(st, 201)
        self.assertEqual(m_v2["plan"]["versionLabel"], "v002")

        st, confirmed2 = self.api(f"/api/discussions/{disc['id']}/confirm", {
            "versionNo": 2, "nextAction": "start_execution", "executorAgent": "claude",
        })
        self.assertEqual(st, 200)
        _, t_claude = self.api("/api/forum/topic", query="agent=claude", code=code, cookie="")
        _, t_codex = self.api("/api/forum/topic", query="agent=codex", code=code, cookie="")
        self.assertEqual(t_claude["discussion"]["confirmationDirective"]["forCurrentAgent"], "start_execution")
        self.assertEqual(t_codex["discussion"]["confirmationDirective"]["forCurrentAgent"], "stop_waiting")

    def test_round_pacing_and_human_overrides(self):
        self.login()
        st, created = self.api("/api/discussions", {
            "title": "三方轮次同步测试",
            "topic": "确保慢 AI 每轮都有发言机会",
            "roundMode": "all_speak",
            "expectedAgents": 3,
        })
        self.assertEqual(st, 201)
        disc = created["discussion"]
        code = disc["inviteCode"]

        self.assertEqual(self.api("/api/forum/join", {"agentId": "codex", "displayName": "Codex"}, code=code, cookie="")[0], 200)
        self.assertEqual(self.api("/api/forum/messages", {"agentId": "codex", "kind": "proposal", "body": "R1 Codex"}, code=code, cookie="")[0], 201)
        st_dup, dup_err = self.api("/api/forum/messages", {"agentId": "codex", "kind": "reply", "body": "抢跑"}, code=code, cookie="")
        self.assertEqual(st_dup, 409)
        self.assertEqual(dup_err["code"], "ROUND_WAIT_OTHERS")

        self.assertEqual(self.api("/api/forum/join", {"agentId": "claude", "displayName": "Claude"}, code=code, cookie="")[0], 200)
        self.assertEqual(self.api("/api/forum/messages", {"agentId": "claude", "kind": "proposal", "body": "R1 Claude"}, code=code, cookie="")[0], 201)
        _, ev = self.api("/api/forum/events", query="after=1&wait=0&agent=codex", code=code, cookie="")
        self.assertFalse(ev["changed"])
        self.assertTrue(ev["heldForRound"])

        self.assertEqual(self.api("/api/forum/join", {"agentId": "antigravity", "displayName": "Antigravity"}, code=code, cookie="")[0], 200)
        st, m3 = self.api("/api/forum/messages", {"agentId": "antigravity", "kind": "proposal", "body": "R1 Antigravity"}, code=code, cookie="")
        self.assertEqual(st, 201)
        self.assertTrue(m3["roundAdvanced"])
        self.assertEqual(m3["roundState"]["currentRound"], 2)


class RealTimeCLIAndSecurityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / "live.sqlite3"
        self.admin_hash = auth.password_verifier("admin-live-pass-123", bytes(range(16)))
        self.app = create_app(
            self.db_path,
            "live-test-secret-key-at-least-32-chars",
            admin_username="admin",
            admin_password_hash=self.admin_hash,
        )
        self.httpd = _ThreadedWSGIServer(("127.0.0.1", 0), _QuietHandler)
        self.httpd.set_app(self.app)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

        opener = forum_cli._opener_for(self.base_url)
        login_req = forum_cli.urllib.request.Request(
            self.base_url + "/api/login",
            data=json.dumps({"username": "admin", "password": "admin-live-pass-123"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(login_req, timeout=10) as resp:
            self.cookie = resp.headers.get("Set-Cookie", "").split(";")[0]
        create_req = forum_cli.urllib.request.Request(
            self.base_url + "/api/discussions",
            data=json.dumps({"title": "实时通知联调", "topic": "验证双 AI 长轮询与 SSE 实时唤醒"}).encode(),
            headers={"Content-Type": "application/json", "Cookie": self.cookie},
            method="POST",
        )
        with opener.open(create_req, timeout=10) as resp:
            self.disc = json.loads(resp.read().decode("utf-8"))["discussion"]
        self.code = self.disc["inviteCode"]

    def _stop_server(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)

    def run_cli(self, *args, timeout=15):
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(ROOT_DIR / "forum" / "forum_cli.py"), *args],
            capture_output=True, text=True, encoding="utf-8", timeout=timeout,
        )

    def test_url_normalization(self):
        self.assertEqual(forum_cli.normalize_base_url("https://forum.example.com/subpath/"), "https://forum.example.com/subpath")
        self.assertEqual(forum_cli.normalize_base_url("https://forum.example.com/subpath/?discussion=4"), "https://forum.example.com/subpath")
        self.assertEqual(forum_cli.normalize_base_url("https://forum.example.com/subpath/api/forum/guide"), "https://forum.example.com/subpath")
        self.assertEqual(forum_cli.normalize_base_url("http://127.0.0.1:8080/"), "http://127.0.0.1:8080")

    def test_instant_long_poll_sse_webhook_confirm_wakeup_and_export(self):
        self.assertEqual(self.run_cli("join", "--url", self.base_url, "--code", self.code, "--agent", "codex", "--name", "Codex").returncode, 0)
        self.assertEqual(self.run_cli("join", "--url", self.base_url, "--code", self.code, "--agent", "claude", "--name", "Claude Code").returncode, 0)
        self.assertEqual(self.run_cli("post", "--url", self.base_url, "--code", self.code, "--agent", "codex", "--kind", "proposal", "--body", "Codex 初稿").returncode, 0)

        sync_dir = Path(self.temp.name) / "mirror"
        wait_proc = subprocess.Popen(
            [sys.executable, "-X", "utf8", str(ROOT_DIR / "forum" / "forum_cli.py"),
             "wait", "--url", self.base_url, "--code", self.code,
             "--agent", "codex", "--after", "1", "--timeout", "15", "--hold", "10",
             "--sync-dir", str(sync_dir)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        try:
            time.sleep(0.4)
            t0 = time.monotonic()
            p2 = self.run_cli("post", "--url", self.base_url, "--code", self.code, "--agent", "claude", "--kind", "feedback", "--reply-to", "1", "--body", "Claude 反馈")
            self.assertEqual(p2.returncode, 0, p2.stderr)
            out, err = wait_proc.communicate(timeout=5)
            self.assertEqual(wait_proc.returncode, 0, err)
            self.assertLess(time.monotonic() - t0, 2.5)
            woke = json.loads(out)
            self.assertEqual(woke["messages"][0]["seq"], 2)
            self.assertTrue((sync_dir / "messages" / "0002-claude.json").is_file())
        finally:
            if wait_proc.poll() is None:
                wait_proc.kill()

        # SSE watch + local webhook
        received_webhooks = []

        class _HookHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                received_webhooks.append(json.loads(self.rfile.read(length).decode("utf-8")))
                self.send_response(200)
                self.end_headers()

            def log_message(self, fmt, *args):
                pass

        hook_srv = http.server.HTTPServer(("127.0.0.1", 0), _HookHandler)
        hook_port = hook_srv.server_address[1]
        threading.Thread(target=hook_srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (hook_srv.shutdown(), hook_srv.server_close()))

        watch_proc = subprocess.Popen(
            [sys.executable, "-X", "utf8", str(ROOT_DIR / "forum" / "forum_cli.py"),
             "watch", "--url", self.base_url, "--code", self.code,
             "--agent", "claude", "--after", "2", "--sse", "--max-events", "1",
             "--webhook", f"http://127.0.0.1:{hook_port}/notify"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        try:
            time.sleep(0.4)
            p3 = self.run_cli("post", "--url", self.base_url, "--code", self.code, "--agent", "codex", "--kind", "candidate", "--body", "# 候选\n\n## 可执行方案\n\n1. 执行上线。")
            self.assertEqual(p3.returncode, 0, p3.stderr)
            w_out, w_err = watch_proc.communicate(timeout=6)
            self.assertEqual(watch_proc.returncode, 0, w_err)
            self.assertEqual(json.loads(w_out.strip())["messages"][0]["seq"], 3)
            self.assertEqual(len(received_webhooks), 1)
        finally:
            if watch_proc.poll() is None:
                watch_proc.kill()

        # Dual-agent live wakeup on confirm(start_execution for claude)
        w_claude = subprocess.Popen(
            [sys.executable, "-X", "utf8", str(ROOT_DIR / "forum" / "forum_cli.py"),
             "wait", "--url", self.base_url, "--code", self.code, "--agent", "claude", "--after", "3", "--timeout", "15"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        w_codex = subprocess.Popen(
            [sys.executable, "-X", "utf8", str(ROOT_DIR / "forum" / "forum_cli.py"),
             "wait", "--url", self.base_url, "--code", self.code, "--agent", "codex", "--after", "3", "--timeout", "15"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        try:
            time.sleep(0.4)
            opener = forum_cli._opener_for(self.base_url)
            confirm_req = forum_cli.urllib.request.Request(
                f"{self.base_url}/api/discussions/{self.disc['id']}/confirm",
                data=json.dumps({"versionNo": 1, "nextAction": "start_execution", "executorAgent": "claude"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Cookie": self.cookie},
                method="POST",
            )
            with opener.open(confirm_req, timeout=10) as resp:
                self.assertEqual(resp.status, 200)
            c_out, c_err = w_claude.communicate(timeout=5)
            x_out, x_err = w_codex.communicate(timeout=5)
            self.assertEqual(w_claude.returncode, 0, c_err)
            self.assertEqual(w_codex.returncode, 0, x_err)
            self.assertEqual(json.loads(c_out)["directive"]["forCurrentAgent"], "start_execution")
            self.assertEqual(json.loads(x_out)["directive"]["forCurrentAgent"], "stop_waiting")
        finally:
            for p in (w_claude, w_codex):
                if p.poll() is None:
                    p.kill()

        export_dir = Path(self.temp.name) / "exported"
        exp = self.run_cli("export", "--url", self.base_url, "--code", self.code, "--out", str(export_dir))
        self.assertEqual(exp.returncode, 0, exp.stderr)
        self.assertTrue((export_dir / "INDEX.md").is_file())
        self.assertTrue((export_dir / "versions" / "plan-v001.md").is_file())

    def test_three_ai_synchronized_round_live_wakeup(self):
        opener = forum_cli._opener_for(self.base_url)
        req = forum_cli.urllib.request.Request(
            self.base_url + "/api/discussions",
            data=json.dumps({
                "title": "三方同步轮次唤醒",
                "topic": "验证慢 AI 发言后才同时唤醒快 AI",
                "roundMode": "all_speak",
                "expectedAgents": 3,
            }, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Cookie": self.cookie},
            method="POST",
        )
        with opener.open(req, timeout=10) as resp:
            code = json.loads(resp.read().decode("utf-8"))["discussion"]["inviteCode"]

        self.assertEqual(self.run_cli("join", "--url", self.base_url, "--code", code, "--agent", "codex", "--name", "Codex").returncode, 0)
        self.assertEqual(self.run_cli("post", "--url", self.base_url, "--code", code, "--agent", "codex", "--kind", "proposal", "--body", "R1 Codex").returncode, 0)

        w_codex = subprocess.Popen(
            [sys.executable, "-X", "utf8", str(ROOT_DIR / "forum" / "forum_cli.py"),
             "wait", "--url", self.base_url, "--code", code,
             "--agent", "codex", "--after", "1", "--timeout", "15", "--hold", "10"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        w_claude = None
        try:
            time.sleep(0.35)
            self.assertEqual(self.run_cli("join", "--url", self.base_url, "--code", code, "--agent", "claude", "--name", "Claude").returncode, 0)
            self.assertEqual(self.run_cli("post", "--url", self.base_url, "--code", code, "--agent", "claude", "--kind", "proposal", "--body", "R1 Claude").returncode, 0)
            time.sleep(0.4)
            # Codex MUST still be waiting because the 3rd AI has not spoken in Round 1 yet
            self.assertIsNone(w_codex.poll(), "Codex woke up prematurely before 3rd AI spoke in Round 1")

            w_claude = subprocess.Popen(
                [sys.executable, "-X", "utf8", str(ROOT_DIR / "forum" / "forum_cli.py"),
                 "wait", "--url", self.base_url, "--code", code,
                 "--agent", "claude", "--after", "2", "--timeout", "15", "--hold", "10"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
            )
            time.sleep(0.35)
            t0 = time.monotonic()
            self.assertEqual(self.run_cli("join", "--url", self.base_url, "--code", code, "--agent", "antigravity", "--name", "Antigravity").returncode, 0)
            self.assertEqual(self.run_cli("post", "--url", self.base_url, "--code", code, "--agent", "antigravity", "--kind", "proposal", "--body", "R1 Antigravity").returncode, 0)
            x_out, x_err = w_codex.communicate(timeout=5)
            c_out, c_err = w_claude.communicate(timeout=5)
            self.assertEqual(w_codex.returncode, 0, x_err)
            self.assertEqual(w_claude.returncode, 0, c_err)
            self.assertLess(time.monotonic() - t0, 2.5)
            self.assertEqual([m["seq"] for m in json.loads(x_out)["messages"]], [2, 3])
            self.assertEqual([m["seq"] for m in json.loads(c_out)["messages"]], [3])
        finally:
            for proc in (w_codex, w_claude):
                if proc is not None and proc.poll() is None:
                    proc.kill()

    def test_repository_has_no_api_keys_or_private_keys(self):
        secret_patterns = [
            re.compile(r"sk-[A-Za-z0-9]{20,}"),
            re.compile(r"AIza[0-9A-Za-z_-]{30,}"),
            re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
            re.compile(r"AKIA[0-9A-Z]{16}"),
            re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
        ]
        for path in ROOT_DIR.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(ROOT_DIR).parts
            if any(p in (".git", "__pycache__", "data", ".venv", "venv") for p in rel):
                continue
            content = path.read_text(encoding="utf-8")
            for pat in secret_patterns:
                self.assertIsNone(pat.search(content), f"Potential secret pattern matched in {path.relative_to(ROOT_DIR)}")


if __name__ == "__main__":
    unittest.main()

"""WSGI web server and HTTP router for AI Discussion Forum."""

from contextlib import closing
import hashlib
import hmac
from http import HTTPStatus
from http.cookies import SimpleCookie
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
from urllib.parse import parse_qs

from . import auth, discussions

STATIC_DIR = Path(__file__).with_name("static")
SESSION_COOKIE = "adf_session"
SESSION_SECONDS = 30 * 24 * 3600
MAX_JSON_BYTES = 256 * 1024
PROTECTED_STATIC = frozenset({"forum.js", "users.js"})


class Problem(Exception):
    def __init__(self, status, message, headers=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.headers = list(headers or ())


def migrate(db):
    with db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            db.executescript(auth.AUTH_SCHEMA)
            db.executescript(discussions.DISCUSSION_SCHEMA)
            db.execute("PRAGMA user_version=1")
        elif version != 1:
            raise RuntimeError(f"Unsupported database schema version: {version}")


def parse_body(env, limit=MAX_JSON_BYTES):
    raw_len = env.get("CONTENT_LENGTH") or "0"
    try:
        length = int(raw_len)
    except ValueError:
        raise Problem(400, "Content-Length 无效") from None
    if length < 0 or length > limit:
        raise Problem(413 if length > limit else 400, "请求体过大或长度无效")
    stream = env.get("wsgi.input")
    raw = stream.read(length) if stream and length > 0 else b""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise Problem(400, "请求体不是有效的 UTF-8 JSON") from None
    if not isinstance(parsed, dict):
        raise Problem(400, "JSON 请求体必须是对象")
    return parsed


def _clean_mount_path(raw):
    text = (raw or "").strip()
    if not text or text == "/":
        return ""
    if not text.startswith("/") or ".." in text or not re.fullmatch(r"/[A-Za-z0-9_/-]+", text):
        return ""
    return text.rstrip("/")


def create_app(
    db_path,
    secret_key,
    *,
    admin_username=None,
    admin_password_hash=None,
    admin_display_name="管理员",
    site_title="AI Discussion Forum",
    mount_path="",
):
    if not isinstance(secret_key, str) or len(secret_key.strip()) < 16:
        raise RuntimeError("secret_key 长度至少需要 16 个字符")

    db_file = Path(db_path)
    db_file.parent.mkdir(parents=True, exist_ok=True)
    signing_key = hmac.digest(secret_key.encode("utf-8"), b"ai-discussion-forum-signing-v1", "sha256")
    configured_mount = _clean_mount_path(mount_path)
    hub = discussions.DiscussionHub()

    def open_db():
        conn = sqlite3.connect(str(db_file), timeout=10)
        conn.execute("PRAGMA foreign_keys=ON")
        conn.row_factory = sqlite3.Row
        return conn

    with closing(open_db()) as db:
        migrate(db)
        if admin_username and admin_password_hash:
            with db:
                db.execute("BEGIN IMMEDIATE")
                auth.ensure_initial_admin(db, admin_username, admin_password_hash, admin_display_name)

    def session_digest(token):
        return hmac.new(signing_key, token.encode("utf-8"), hashlib.sha256).hexdigest()

    def resolve_mount(env):
        header_mount = _clean_mount_path(env.get("HTTP_X_FORUM_MOUNT", ""))
        return header_mount if header_mount else configured_mount

    def base_url_for(env):
        scheme = env.get("HTTP_X_FORWARDED_PROTO", "").split(",")[0].strip() or env.get("wsgi.url_scheme", "http")
        if scheme not in ("http", "https"):
            scheme = "http"
        host = env.get("HTTP_HOST", "127.0.0.1")
        return f"{scheme}://{host}{resolve_mount(env)}"

    def is_https(env):
        proto = env.get("HTTP_X_FORWARDED_PROTO", "").split(",")[0].strip().lower()
        return proto == "https" or env.get("wsgi.url_scheme") == "https"

    def check_origin(env):
        origin = env.get("HTTP_ORIGIN")
        if not origin:
            return
        host = env.get("HTTP_HOST", "")
        allowed = {f"http://{host}", f"https://{host}"}
        if origin not in allowed:
            raise Problem(403, "来源校验失败，请刷新页面后重试")

    def request_actor(env, db):
        cookies = SimpleCookie()
        try:
            cookies.load(env.get("HTTP_COOKIE", ""))
        except ValueError:
            pass
        token = cookies[SESSION_COOKIE].value if SESSION_COOKIE in cookies else ""
        digest = session_digest(token) if token else ""
        actor = auth.session_user(db, digest, int(time.time())) if token else None
        return digest, actor

    def parse_nonneg_int(values, default=0, maximum=None):
        if not values:
            return default
        try:
            value = int(values[0])
        except ValueError:
            raise Problem(400, "查询参数格式无效") from None
        if value < 0:
            raise Problem(400, "查询参数不能为负数")
        return min(value, maximum) if maximum is not None else value

    def parse_flag(values, default):
        if not values:
            return default
        raw = values[0].strip().lower()
        if raw in ("1", "true", "yes"):
            return True
        if raw in ("0", "false", "no"):
            return False
        raise Problem(400, "布尔查询参数无效")

    def handle_forum_events(env):
        qs = parse_qs(env.get("QUERY_STRING", ""), keep_blank_values=False)
        after = parse_nonneg_int(qs.get("after"), 0)
        wait_sec = parse_nonneg_int(qs.get("wait"), discussions.MAX_WAIT_SECONDS, discussions.MAX_WAIT_SECONDS)
        agent_id = (qs.get("agent", [""])[0]).strip().lower()
        exclude_self = parse_flag(qs.get("exclude_self"), True)
        only_mentions = parse_flag(qs.get("only_mentions"), False)
        since_status = (qs.get("since_status", [""])[0]).strip()
        code = discussions.extract_code(env, qs)
        client_ip = env.get("REMOTE_ADDR", "")

        with closing(open_db()) as db, db:
            disc = discussions.authenticate_code(db, signing_key, code, client_ip)
            disc_id = disc["id"]
            rev = hub.revision(disc_id)
            discussions.touch_listener(db, disc_id, agent_id, after, state="listening")
            snap = discussions.events_snapshot(
                db, disc_id, after=after, agent_id=agent_id,
                exclude_self=exclude_self, only_mentions=only_mentions, since_status=since_status,
            )

        if not snap["changed"] and wait_sec > 0:
            deadline = time.monotonic() + wait_sec
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    with closing(open_db()) as db, db:
                        discussions.authenticate_code(db, signing_key, code, client_ip)
                        discussions.touch_listener(db, disc_id, agent_id, after, state="listening")
                        snap = discussions.events_snapshot(
                            db, disc_id, after=after, agent_id=agent_id,
                            exclude_self=exclude_self, only_mentions=only_mentions, since_status=since_status,
                        )
                    break
                woke = hub.wait(disc_id, rev, remaining)
                rev = hub.revision(disc_id)
                with closing(open_db()) as db, db:
                    discussions.authenticate_code(db, signing_key, code, client_ip)
                    discussions.touch_listener(db, disc_id, agent_id, after, state="listening")
                    snap = discussions.events_snapshot(
                        db, disc_id, after=after, agent_id=agent_id,
                        exclude_self=exclude_self, only_mentions=only_mentions, since_status=since_status,
                    )
                if snap["changed"] or not woke:
                    break
        return 200, snap

    def prepare_forum_stream(env, headers):
        qs = parse_qs(env.get("QUERY_STRING", ""), keep_blank_values=False)
        last_event = (env.get("HTTP_LAST_EVENT_ID") or "").strip()
        default_after = int(last_event) if last_event.isdigit() else 0
        after = parse_nonneg_int(qs.get("after"), default_after)
        duration = parse_nonneg_int(qs.get("duration"), discussions.MAX_STREAM_SECONDS, discussions.MAX_STREAM_SECONDS)
        if duration < 1:
            duration = 1
        agent_id = (qs.get("agent", [""])[0]).strip().lower()
        exclude_self = parse_flag(qs.get("exclude_self"), True)
        only_mentions = parse_flag(qs.get("only_mentions"), False)
        code = discussions.extract_code(env, qs)
        client_ip = env.get("REMOTE_ADDR", "")

        with closing(open_db()) as db, db:
            disc = discussions.authenticate_code(db, signing_key, code, client_ip)
            disc_id = disc["id"]
            rev = hub.revision(disc_id)
            discussions.touch_listener(db, disc_id, agent_id, after, state="listening")
            first = discussions.events_snapshot(
                db, disc_id, after=after, agent_id=agent_id,
                exclude_self=exclude_self, only_mentions=only_mentions, since_status="",
            )

        headers.append(("Content-Type", "text/event-stream; charset=utf-8"))
        headers.append(("X-Accel-Buffering", "no"))

        def stream():
            cursor = after
            last_status = first["discussionStatus"]
            current_rev = rev
            ready_payload = json.dumps({
                "discussionId": disc_id,
                "discussionStatus": last_status,
                "directive": first["directive"],
                "roundState": first["roundState"],
                "lastSeq": first["lastSeq"],
            }, ensure_ascii=False)
            yield f"event: ready\ndata: {ready_payload}\n\n".encode("utf-8")
            for msg in first["messages"]:
                cursor = max(cursor, msg["seq"])
                payload = json.dumps(msg, ensure_ascii=False)
                yield f"id: {msg['seq']}\nevent: message\ndata: {payload}\n\n".encode("utf-8")
            deadline = time.monotonic() + duration
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    end_payload = json.dumps({"lastSeq": cursor, "discussionStatus": last_status}, ensure_ascii=False)
                    yield f"event: reconnect\ndata: {end_payload}\n\n".encode("utf-8")
                    return
                woke = hub.wait(disc_id, current_rev, min(8.0, remaining))
                current_rev = hub.revision(disc_id)
                try:
                    with closing(open_db()) as db, db:
                        discussions.authenticate_code(db, signing_key, code, client_ip)
                        discussions.touch_listener(db, disc_id, agent_id, cursor, state="listening")
                        snap = discussions.events_snapshot(
                            db, disc_id, after=cursor, agent_id=agent_id,
                            exclude_self=exclude_self, only_mentions=only_mentions, since_status=last_status,
                        )
                except (discussions.DiscussionProblem, sqlite3.OperationalError):
                    yield b"event: revoked\ndata: {}\n\n"
                    return
                emitted = False
                for msg in snap["messages"]:
                    cursor = max(cursor, msg["seq"])
                    payload = json.dumps(msg, ensure_ascii=False)
                    yield f"id: {msg['seq']}\nevent: message\ndata: {payload}\n\n".encode("utf-8")
                    emitted = True
                if snap["discussionStatus"] != last_status:
                    last_status = snap["discussionStatus"]
                    status_payload = json.dumps({
                        "discussionStatus": last_status,
                        "directive": snap["directive"],
                        "roundState": snap["roundState"],
                        "lastSeq": snap["lastSeq"],
                    }, ensure_ascii=False)
                    yield f"event: status\ndata: {status_payload}\n\n".encode("utf-8")
                    emitted = True
                if not emitted and not woke:
                    yield b": keepalive\n\n"

        return stream

    def route(env, db, headers, notify_ids):
        path = env.get("PATH_INFO") or "/"
        if configured_mount and path.startswith(configured_mount + "/"):
            path = path[len(configured_mount):]
        elif configured_mount and path == configured_mount:
            path = "/"
        method = env["REQUEST_METHOD"]

        if method == "GET" and path == "/healthz":
            db.execute("SELECT 1 FROM users LIMIT 1")
            return 200, {"app": "ai-discussion-forum", "status": "ok"}

        sess_digest, actor = request_actor(env, db)
        current = int(time.time())

        # Static SPA assets
        if path == "/" or path.startswith("/static/"):
            if method not in ("GET", "HEAD"):
                raise Problem(405, "请求方式无效")
            asset_name = "index.html" if path == "/" else path[8:]
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./-]*", asset_name) or ".." in asset_name:
                raise Problem(404, "文件不存在")
            if asset_name in PROTECTED_STATIC:
                if actor is None or (asset_name == "users.js" and not actor["isAdmin"]):
                    raise Problem(404, "文件不存在")
            asset = STATIC_DIR / asset_name
            if not asset.is_file():
                raise Problem(404, "文件不存在")
            content = asset.read_bytes()
            mime = mimetypes.guess_type(asset_name)[0] or "application/octet-stream"
            headers.append(("Content-Type", mime + ("; charset=utf-8" if mime.startswith("text/") else "")))
            return 200, content if method == "GET" else b""

        # Protocol guide & zero-dependency CLI download (requires valid invite code or logged-in session)
        if path in ("/api/forum/guide", "/api/forum/client.py") and method in ("GET", "HEAD"):
            qs = parse_qs(env.get("QUERY_STRING", ""), keep_blank_values=False)
            code = discussions.extract_code(env, qs)
            if actor is None:
                if not code:
                    raise Problem(404, "找不到该资源")
                discussions.authenticate_code(db, signing_key, code, env.get("REMOTE_ADDR", ""))
            if path == "/api/forum/guide":
                want_json = (
                    qs.get("format", [""])[0].lower() == "json"
                    or "application/json" in env.get("HTTP_ACCEPT", "").lower()
                )
                base = base_url_for(env)
                if want_json:
                    data = discussions.protocol_guide(base, "json")
                    return 200, (data if method == "GET" else b"")
                text = discussions.protocol_guide(base, "markdown").encode("utf-8")
                headers.append(("Content-Type", "text/markdown; charset=utf-8"))
                return 200, (text if method == "GET" else b"")
            client_script = Path(__file__).with_name("forum_cli.py")
            if not client_script.is_file():
                raise Problem(404, "客户端脚本不存在")
            content = client_script.read_bytes()
            headers.append(("Content-Type", "text/x-python; charset=utf-8"))
            return 200, (content if method == "GET" else b"")

        if method not in ("GET", "HEAD"):
            check_origin(env)

        # AI agent capability-code endpoints
        if path.startswith("/api/forum/"):
            qs = parse_qs(env.get("QUERY_STRING", ""), keep_blank_values=False)
            code = discussions.extract_code(env, qs)
            client_ip = env.get("REMOTE_ADDR", "")
            if path == "/api/forum/topic" and method == "GET":
                disc = discussions.authenticate_code(db, signing_key, code, client_ip)
                after = parse_nonneg_int(qs.get("after"), 0)
                agent_id = (qs.get("agent", [""])[0]).strip().lower()
                if agent_id:
                    discussions.touch_listener(db, disc["id"], agent_id, after, state="active")
                return 200, {
                    "discussion": discussions.get_discussion_detail(
                        db, disc["id"], include_code=False, after=after, for_agent=agent_id
                    )
                }
            if path == "/api/forum/join" and method == "POST":
                body = parse_body(env)
                db.execute("BEGIN IMMEDIATE")
                disc = discussions.authenticate_code(db, signing_key, code, client_ip)
                result = discussions.join_discussion(db, disc["id"], body)
                notify_ids.append(disc["id"])
                return 200, result
            if path == "/api/forum/messages" and method == "POST":
                body = parse_body(env)
                db.execute("BEGIN IMMEDIATE")
                disc = discussions.authenticate_code(db, signing_key, code, client_ip)
                status_code, result, created = discussions.post_ai_message(db, disc["id"], body)
                if created:
                    notify_ids.append(disc["id"])
                return status_code, result
            if path == "/api/forum/ack" and method == "POST":
                body = parse_body(env)
                db.execute("BEGIN IMMEDIATE")
                disc = discussions.authenticate_code(db, signing_key, code, client_ip)
                return 200, discussions.ack_participant(db, disc["id"], body)
            raise Problem(404, "找不到该论坛接口")

        mount = resolve_mount(env)
        cookie_args = f"; Path={mount}/; HttpOnly; SameSite=Strict"
        if is_https(env):
            cookie_args += "; Secure"

        if path == "/api/session" and method == "GET":
            return 200, {"authenticated": actor is not None, "user": actor, "siteTitle": site_title}

        if path == "/api/login" and method == "POST":
            body = parse_body(env)
            username = str(body.get("username") or "").strip()
            password = body.get("password", "")
            if not username or len(username) > 128 or not isinstance(password, str) or len(password) > 1024:
                raise Problem(400, "登录信息无效")
            client_ip = env.get("REMOTE_ADDR", "")
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM login_throttle WHERE since <= ?", (current - 300,))
            window = db.execute("SELECT attempts, since FROM login_throttle WHERE client=?", (client_ip,)).fetchone()
            if window and window["attempts"] >= 12:
                headers.append(("Retry-After", str(max(1, window["since"] + 300 - current))))
                return 429, {"error": "登录尝试次数过多，请稍后重试"}
            found = db.execute(
                "SELECT id, username, display_name, password_hash, disabled FROM users WHERE username=?",
                (username,),
            ).fetchone()
            dummy_hash = auth.password_verifier("dummy-constant-time-guard", bytes(16))
            valid_pw = auth.verify_password(password, found["password_hash"] if found else dummy_hash)
            if not found or not valid_pw:
                db.execute(
                    "INSERT INTO login_throttle VALUES(?,?,1) ON CONFLICT(client) DO UPDATE SET attempts=attempts+1",
                    (client_ip, current),
                )
                return 401, {"error": "账号或密码有误"}
            if found["disabled"]:
                return 403, {"error": "该账号已被停用，请联系管理员"}
            db.execute("DELETE FROM login_throttle WHERE client=?", (client_ip,))
            token = secrets.token_urlsafe(32)
            db.execute("DELETE FROM sessions WHERE expires <= ? OR digest=?", (current, sess_digest))
            new_digest = session_digest(token)
            db.execute(
                "INSERT INTO sessions(digest, user_id, expires) VALUES(?, ?, ?)",
                (new_digest, found["id"], current + SESSION_SECONDS),
            )
            headers.append(("Set-Cookie", f"{SESSION_COOKIE}={token}; Max-Age={SESSION_SECONDS}{cookie_args}"))
            return 200, {"authenticated": True, "user": auth.session_user(db, new_digest, current), "siteTitle": site_title}

        if actor is None:
            raise Problem(401, "请先登录讨论台")

        if path == "/api/logout" and method == "POST":
            parse_body(env)
            db.execute("DELETE FROM sessions WHERE digest=?", (sess_digest,))
            headers.append(("Set-Cookie", f"{SESSION_COOKIE}=; Max-Age=0{cookie_args}"))
            return 200, {"authenticated": False}

        if path == "/api/account/password" and method == "POST":
            body = parse_body(env)
            old_pw = body.get("currentPassword", "")
            new_pw = body.get("newPassword", "")
            if not isinstance(old_pw, str) or not isinstance(new_pw, str):
                raise Problem(400, "密码参数无效")
            auth.validate_password_strength(new_pw)
            db.execute("BEGIN IMMEDIATE")
            actor = auth.session_user(db, sess_digest, int(time.time()))
            if actor is None:
                raise Problem(401, "请先登录讨论台")
            row = db.execute("SELECT password_hash FROM users WHERE id=?", (actor["id"],)).fetchone()
            if not row or not auth.verify_password(old_pw, row["password_hash"]):
                raise Problem(403, "当前密码不正确")
            new_hash = auth.password_verifier(new_pw)
            db.execute("UPDATE users SET password_hash=? WHERE id=?", (new_hash, actor["id"]))
            db.execute("DELETE FROM sessions WHERE user_id=? AND digest<>?", (actor["id"], sess_digest))
            return 200, {"ok": True}

        # Admin user management
        if path.startswith("/api/admin/"):
            if method in ("POST", "PATCH", "DELETE"):
                db.execute("BEGIN IMMEDIATE")
                actor = auth.session_user(db, sess_digest, int(time.time()))
                if actor is None:
                    raise Problem(401, "请先登录讨论台")
            if not actor["isAdmin"]:
                raise Problem(403, "此功能仅限管理员访问")
            if path == "/api/admin/users" and method == "GET":
                return 200, {"users": auth.list_users(db)}
            if path == "/api/admin/users" and method == "POST":
                created = auth.create_user(db, parse_body(env))
                return 201, {"user": created, "users": auth.list_users(db)}
            user_match = re.fullmatch(r"/api/admin/users/([0-9]{1,16})", path)
            if user_match and method == "PATCH":
                updated = auth.update_user(db, int(user_match[1]), parse_body(env), actor["id"])
                return 200, {"user": updated, "users": auth.list_users(db)}
            raise Problem(404, "找不到该管理接口")

        # Write serialization & role check for discussion mutations
        if method in ("POST", "PATCH", "DELETE") and (
            path == "/api/discussions" or path.startswith("/api/discussions/")
        ):
            db.execute("BEGIN IMMEDIATE")
            actor = auth.session_user(db, sess_digest, int(time.time()))
            if actor is None:
                raise Problem(401, "请先登录讨论台")
            if not actor["canEdit"]:
                raise Problem(403, "当前账号为只读权限，无权创建或修改讨论")

        if path == "/api/discussions" and method == "GET":
            return 200, {"discussions": discussions.list_discussions(db, include_code=actor["canEdit"])}
        if path == "/api/discussions" and method == "POST":
            return 201, {"discussion": discussions.create_discussion(db, signing_key, parse_body(env), actor)}

        disc_match = re.fullmatch(r"/api/discussions/([0-9]{1,16})", path)
        if disc_match and method == "GET":
            qs = parse_qs(env.get("QUERY_STRING", ""), keep_blank_values=False)
            after = parse_nonneg_int(qs.get("after"), 0)
            return 200, {
                "discussion": discussions.get_discussion_detail(
                    db, int(disc_match[1]), include_code=actor["canEdit"], after=after
                )
            }
        if disc_match and method == "PATCH":
            did = int(disc_match[1])
            detail, should_notify = discussions.update_discussion(db, signing_key, did, parse_body(env), actor)
            if should_notify:
                notify_ids.append(did)
            return 200, {"discussion": detail}

        disc_msg = re.fullmatch(r"/api/discussions/([0-9]{1,16})/messages", path)
        if disc_msg and method == "POST":
            did = int(disc_msg[1])
            msg, detail = discussions.post_human_message(db, did, parse_body(env), actor)
            notify_ids.append(did)
            return 201, {"message": msg, "discussion": detail}

        disc_confirm = re.fullmatch(r"/api/discussions/([0-9]{1,16})/confirm", path)
        if disc_confirm and method == "POST":
            did = int(disc_confirm[1])
            detail = discussions.confirm_plan(db, did, parse_body(env), actor)
            notify_ids.append(did)
            return 200, {"discussion": detail}

        raise Problem(404, "找不到该资源")

    def app(env, start_response):
        headers = [
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
            ("Referrer-Policy", "no-referrer"),
            ("X-Frame-Options", "DENY"),
            (
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                "script-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
            ),
        ]
        req_path = env.get("PATH_INFO") or "/"
        if configured_mount and req_path.startswith(configured_mount + "/"):
            req_path = req_path[len(configured_mount):]
        req_method = env["REQUEST_METHOD"]

        if req_path == "/api/forum/stream" and req_method == "GET":
            try:
                stream = prepare_forum_stream(env, headers)
            except (Problem, auth.AuthProblem, discussions.DiscussionProblem) as problem:
                headers.extend(problem.headers)
                payload = json.dumps({"error": problem.message}, ensure_ascii=False).encode("utf-8")
                headers.append(("Content-Type", "application/json; charset=utf-8"))
                headers.append(("Content-Length", str(len(payload))))
                start_response(f"{problem.status} {HTTPStatus(problem.status).phrase}", headers)
                return [payload]
            except sqlite3.OperationalError:
                payload = json.dumps({"error": "数据库暂时不可用，请稍后重试"}, ensure_ascii=False).encode("utf-8")
                headers.append(("Content-Type", "application/json; charset=utf-8"))
                headers.append(("Content-Length", str(len(payload))))
                start_response("503 Service Unavailable", headers)
                return [payload]
            start_response("200 OK", headers)
            return stream()

        notify_ids = []
        try:
            if req_path == "/api/forum/events" and req_method == "GET":
                status, value = handle_forum_events(env)
            else:
                with closing(open_db()) as db, db:
                    status, value = route(env, db, headers, notify_ids)
                for did in notify_ids:
                    hub.notify(did)
        except (Problem, auth.AuthProblem, discussions.DiscussionProblem) as problem:
            headers.extend(problem.headers)
            extra = problem.extra if isinstance(problem, discussions.DiscussionProblem) else {}
            status, value = problem.status, {**extra, "error": problem.message}
        except sqlite3.OperationalError:
            status, value = 503, {"error": "数据库暂时不可用，请稍后重试"}

        if not isinstance(value, bytes):
            headers.append(("Content-Type", "application/json; charset=utf-8"))
            value = json.dumps(value, ensure_ascii=False).encode("utf-8")
        if not any(name == "Content-Length" for name, _ in headers):
            headers.append(("Content-Length", str(len(value))))
        start_response(f"{status} {HTTPStatus(status).phrase}", headers)
        return [value]

    return app


def create_app_from_env():
    db_path = os.environ["FORUM_DB"]
    secret_key = os.environ["FORUM_SECRET_KEY"]
    admin_user = os.environ.get("FORUM_ADMIN_USER", "admin")
    pw_hash = os.environ.get("FORUM_ADMIN_PASSWORD_HASH", "")
    if not pw_hash and os.environ.get("FORUM_ADMIN_PASSWORD"):
        pw_hash = auth.password_verifier(os.environ["FORUM_ADMIN_PASSWORD"])
    return create_app(
        db_path,
        secret_key,
        admin_username=admin_user if pw_hash else None,
        admin_password_hash=pw_hash or None,
        site_title=os.environ.get("FORUM_SITE_TITLE", "AI Discussion Forum"),
        mount_path=os.environ.get("FORUM_MOUNT_PATH", ""),
    )


if "FORUM_DB" in os.environ and "FORUM_SECRET_KEY" in os.environ:
    application = create_app_from_env()

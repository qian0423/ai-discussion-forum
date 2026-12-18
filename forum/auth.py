"""Authentication, scrypt password hashing, session management, and team role administration."""

from datetime import datetime, timezone
import hashlib
import hmac
import re
import secrets
import unicodedata

HASH_FORMAT = re.compile(r"scrypt\$16384\$8\$1\$([0-9a-f]{32})\$[0-9a-f]{64}")
USERNAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
ROLES = ("admin", "member", "viewer")

AUTH_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'member' CHECK(role IN ('admin','member','viewer')),
    disabled INTEGER NOT NULL DEFAULT 0 CHECK(disabled IN (0,1)),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    digest TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_by_expiry ON sessions(expires);

CREATE TABLE IF NOT EXISTS login_throttle (
    client TEXT PRIMARY KEY,
    since INTEGER NOT NULL,
    attempts INTEGER NOT NULL
);
"""


class AuthProblem(Exception):
    def __init__(self, status, message, headers=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.headers = list(headers or ())


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def same_secret(a, b):
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def password_verifier(password, salt=None):
    if salt is None:
        salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${salt.hex()}${digest.hex()}"


def verify_password(password, stored_hash):
    if not isinstance(password, str) or not isinstance(stored_hash, str):
        return False
    if not HASH_FORMAT.fullmatch(stored_hash):
        return False
    salt = bytes.fromhex(stored_hash.split("$")[4])
    return same_secret(password_verifier(password, salt), stored_hash)


def validate_password_strength(password):
    if not isinstance(password, str) or len(password) < 8 or len(password) > 256:
        raise AuthProblem(400, "密码长度需在 8 到 256 个字符之间")
    return password


def clean_label(value, field_name="名称", max_len=120):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > max_len:
        raise AuthProblem(400, f"{field_name}无效或过长")
    if any(unicodedata.category(ch).startswith("C") for ch in value):
        raise AuthProblem(400, f"{field_name}包含非法控制字符")
    return value.strip()


def clean_username(value):
    text = clean_label(value, "用户名", 64)
    if not USERNAME_RE.fullmatch(text):
        raise AuthProblem(400, "用户名需以字母或数字开头，仅可包含字母、数字、下划线、点或连字符（1-64 位）")
    return text


def serialize_user(row):
    if not row:
        return None
    role = row["role"]
    return {
        "id": row["id"],
        "username": row["username"],
        "displayName": row["display_name"],
        "role": role,
        "canEdit": role in ("admin", "member"),
        "isAdmin": role == "admin",
        "disabled": bool(row["disabled"]),
        "createdAt": row["created_at"],
    }


def session_user(db, session_digest, now_epoch):
    row = db.execute(
        "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id "
        "WHERE s.digest = ? AND s.expires > ? AND u.disabled = 0",
        (session_digest, now_epoch),
    ).fetchone()
    return serialize_user(row)


def ensure_initial_admin(db, username, password_hash, display_name="管理员"):
    """Ensure at least one active admin exists when initializing the database."""
    uname = clean_username(username)
    dname = clean_label(display_name, "显示名称", 80)
    if not HASH_FORMAT.fullmatch(password_hash or ""):
        raise ValueError("Invalid scrypt password hash format")
    existing = db.execute("SELECT id, role FROM users WHERE username = ?", (uname,)).fetchone()
    if existing:
        db.execute(
            "UPDATE users SET password_hash = ?, display_name = ?, role = 'admin', disabled = 0 WHERE id = ?",
            (password_hash, dname, existing["id"]),
        )
        return existing["id"]
    has_any_admin = db.execute("SELECT 1 FROM users WHERE role = 'admin' AND disabled = 0 LIMIT 1").fetchone()
    if has_any_admin:
        return None
    return db.execute(
        "INSERT INTO users(username, display_name, password_hash, role, disabled, created_at) "
        "VALUES(?, ?, ?, 'admin', 0, ?)",
        (uname, dname, password_hash, utc_now()),
    ).lastrowid


def list_users(db):
    rows = db.execute("SELECT * FROM users ORDER BY id ASC").fetchall()
    return [serialize_user(r) for r in rows]


def create_user(db, body):
    username = clean_username(body.get("username", ""))
    display_name = clean_label(body.get("displayName") or username, "显示名称", 80)
    role = str(body.get("role") or "member").strip().lower()
    if role not in ROLES:
        raise AuthProblem(400, "角色无效，可选：admin / member / viewer")
    password = validate_password_strength(body.get("password", ""))
    if db.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
        raise AuthProblem(409, "该用户名已存在")
    pw_hash = password_verifier(password)
    uid = db.execute(
        "INSERT INTO users(username, display_name, password_hash, role, disabled, created_at) "
        "VALUES(?, ?, ?, ?, 0, ?)",
        (username, display_name, pw_hash, role, utc_now()),
    ).lastrowid
    row = db.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    return serialize_user(row)


def update_user(db, target_id, body, actor_id):
    current = db.execute("SELECT * FROM users WHERE id = ?", (target_id,)).fetchone()
    if not current:
        raise AuthProblem(404, "找不到该用户")

    fields = {}
    if "displayName" in body:
        fields["display_name"] = clean_label(body.get("displayName"), "显示名称", 80)
    if "role" in body:
        new_role = str(body.get("role") or "").strip().lower()
        if new_role not in ROLES:
            raise AuthProblem(400, "角色无效，可选：admin / member / viewer")
        if target_id == actor_id and new_role != "admin":
            raise AuthProblem(400, "不能取消当前登录管理员自身的管理员权限")
        fields["role"] = new_role
    if "disabled" in body:
        disabled = bool(body.get("disabled"))
        if target_id == actor_id and disabled:
            raise AuthProblem(400, "不能停用当前登录的管理员账号")
        fields["disabled"] = 1 if disabled else 0
    if "password" in body and body.get("password"):
        pw = validate_password_strength(body.get("password"))
        fields["password_hash"] = password_verifier(pw)

    if not fields:
        raise AuthProblem(400, "缺少有效的修改字段")

    # Prevent removing or disabling the last active admin
    next_role = fields.get("role", current["role"])
    next_disabled = fields.get("disabled", current["disabled"])
    if current["role"] == "admin" and (next_role != "admin" or next_disabled):
        other_admin = db.execute(
            "SELECT 1 FROM users WHERE role = 'admin' AND disabled = 0 AND id <> ? LIMIT 1",
            (target_id,),
        ).fetchone()
        if not other_admin:
            raise AuthProblem(400, "系统至少需要保留一位启用中的管理员")

    updates = ", ".join(f"{k} = ?" for k in fields)
    db.execute(f"UPDATE users SET {updates} WHERE id = ?", (*fields.values(), target_id))
    if fields.get("disabled") or "password_hash" in fields:
        db.execute("DELETE FROM sessions WHERE user_id = ?", (target_id,))
    row = db.execute("SELECT * FROM users WHERE id = ?", (target_id,)).fetchone()
    return serialize_user(row)

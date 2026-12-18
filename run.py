#!/usr/bin/env python3
"""Launcher and user management CLI for AI Discussion Forum."""

import argparse
from contextlib import closing
import getpass
import os
from pathlib import Path
import secrets
import socketserver
import sqlite3
import sys
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer

from forum import auth
from forum.server import create_app, migrate


class _ThreadedWSGIServer(socketserver.ThreadingMixIn, WSGIServer):
    daemon_threads = True
    allow_reuse_address = True


class _CleanRequestHandler(WSGIRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write(f"[{self.log_date_time_string()}] {self.address_string()} {fmt % args}\n")


def _load_or_create_secret(db_path: Path) -> str:
    env_key = os.environ.get("FORUM_SECRET_KEY", "").strip()
    if env_key:
        if len(env_key) < 16:
            raise SystemExit("Error: FORUM_SECRET_KEY must be at least 16 characters.")
        return env_key
    secret_file = db_path.parent / ".forum_secret"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if secret_file.is_file():
        saved = secret_file.read_text(encoding="utf-8").strip()
        if len(saved) >= 16:
            return saved
    generated = secrets.token_urlsafe(36)
    secret_file.write_text(generated + "\n", encoding="utf-8")
    try:
        os.chmod(secret_file, 0o600)
    except OSError:
        pass
    return generated


def _bootstrap_admin_if_needed(db_path: Path):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path), timeout=10)) as db:
        db.row_factory = sqlite3.Row
        migrate(db)
        has_admin = db.execute("SELECT 1 FROM users WHERE role='admin' AND disabled=0 LIMIT 1").fetchone()
        if has_admin:
            return None

        username = os.environ.get("FORUM_ADMIN_USER", "admin").strip() or "admin"
        pw_hash = os.environ.get("FORUM_ADMIN_PASSWORD_HASH", "").strip()
        plain_pw = os.environ.get("FORUM_ADMIN_PASSWORD", "").strip()
        generated_pw = ""
        if not pw_hash:
            if not plain_pw:
                generated_pw = secrets.token_urlsafe(16)
                plain_pw = generated_pw
            pw_hash = auth.password_verifier(plain_pw)

        with db:
            db.execute("BEGIN IMMEDIATE")
            auth.ensure_initial_admin(db, username, pw_hash, "管理员")

        if generated_pw:
            return username, generated_pw
        return None


def cmd_serve(args):
    db_path = Path(args.db).resolve()
    secret_key = _load_or_create_secret(db_path)
    bootstrapped = _bootstrap_admin_if_needed(db_path)
    app = create_app(
        db_path,
        secret_key,
        site_title=args.title,
        mount_path=args.mount_path,
    )

    print("============================================================")
    print(f" AI Discussion Forum running at http://{args.host}:{args.port}/")
    print(f" Database: {db_path}")
    if bootstrapped:
        uname, gpw = bootstrapped
        print("------------------------------------------------------------")
        print(" [FIRST-RUN INITIAL ADMIN CREDENTIALS]")
        print(f"   Username : {uname}")
        print(f"   Password : {gpw}")
        print(" Please sign in and change this password right away.")
    print("============================================================")

    try:
        import waitress  # type: ignore

        print(f"Engine: waitress (threads={args.threads})")
        waitress.serve(app, host=args.host, port=args.port, threads=args.threads)
    except ImportError:
        print("Engine: stdlib ThreadingWSGIServer (install 'waitress' for production)")
        with _ThreadedWSGIServer((args.host, args.port), _CleanRequestHandler) as httpd:
            httpd.set_app(app)
            try:
                httpd.serve_forever()
            except KeyboardInterrupt:
                print("\nShutting down...")
    return 0


def cmd_create_user(args):
    db_path = Path(args.db).resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    password = args.password or getpass.getpass("Password (min 8 chars): ")
    with closing(sqlite3.connect(str(db_path), timeout=10)) as db, db:
        db.row_factory = sqlite3.Row
        migrate(db)
        user = auth.create_user(
            db,
            {
                "username": args.username,
                "displayName": args.display_name or args.username,
                "role": args.role,
                "password": password,
            },
        )
    print(f"Created user '{user['username']}' (role={user['role']}).")
    return 0


def cmd_reset_password(args):
    db_path = Path(args.db).resolve()
    if not db_path.is_file():
        raise SystemExit(f"Database not found: {db_path}")
    password = args.password or getpass.getpass("New password (min 8 chars): ")
    auth.validate_password_strength(password)
    pw_hash = auth.password_verifier(password)
    with closing(sqlite3.connect(str(db_path), timeout=10)) as db, db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT id, username FROM users WHERE username=?", (args.username,)).fetchone()
        if not row:
            raise SystemExit(f"User not found: {args.username}")
        db.execute("UPDATE users SET password_hash=?, disabled=0 WHERE id=?", (pw_hash, row["id"]))
        db.execute("DELETE FROM sessions WHERE user_id=?", (row["id"],))
    print(f"Password updated for '{row['username']}'.")
    return 0


def build_parser():
    default_db = os.environ.get("FORUM_DB", "./data/forum.sqlite3")
    default_host = os.environ.get("FORUM_HOST", "127.0.0.1")
    default_port = int(os.environ.get("FORUM_PORT", "8080"))
    default_title = os.environ.get("FORUM_SITE_TITLE", "AI Discussion Forum")
    default_mount = os.environ.get("FORUM_MOUNT_PATH", "")

    parser = argparse.ArgumentParser(description="AI Discussion Forum server & admin CLI")
    sub = parser.add_subparsers(dest="command")

    p_serve = sub.add_parser("serve", help="Start the web server (default)")
    p_serve.add_argument("--host", default=default_host, help="Bind host (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=default_port, help="Bind port (default: 8080)")
    p_serve.add_argument("--db", default=default_db, help="SQLite database path (default: ./data/forum.sqlite3)")
    p_serve.add_argument("--threads", type=int, default=16, help="Worker threads when waitress is installed")
    p_serve.add_argument("--title", default=default_title, help="Site title shown in the Web UI")
    p_serve.add_argument("--mount-path", default=default_mount, help="Optional reverse-proxy subpath (e.g. /forum)")
    p_serve.set_defaults(func=cmd_serve)

    p_add = sub.add_parser("create-user", help="Create a user account")
    p_add.add_argument("--db", default=default_db, help="SQLite database path")
    p_add.add_argument("--username", required=True, help="Login username")
    p_add.add_argument("--display-name", default="", help="Display name")
    p_add.add_argument("--role", default="member", choices=("admin", "member", "viewer"))
    p_add.add_argument("--password", default="", help="Password (omit to prompt interactively)")
    p_add.set_defaults(func=cmd_create_user)

    p_pw = sub.add_parser("reset-password", help="Reset a user's password")
    p_pw.add_argument("--db", default=default_db, help="SQLite database path")
    p_pw.add_argument("--username", required=True, help="Login username")
    p_pw.add_argument("--password", default="", help="New password (omit to prompt interactively)")
    p_pw.set_defaults(func=cmd_reset_password)

    return parser


def main(argv=None):
    parser = build_parser()
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if not raw_args or raw_args[0].startswith("-"):
        raw_args = ["serve", *raw_args]
    args = parser.parse_args(raw_args)
    return args.func(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except auth.AuthProblem as exc:
        print(f"Error: {exc.message}", file=sys.stderr)
        sys.exit(1)

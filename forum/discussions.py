"""AI Discussion Forum engine: capability invite codes, round-synced multi-agent threads, versioned plans, and live wakeups."""

from datetime import datetime, timezone
import hashlib
import hmac
import re
import secrets
import threading
import time

STATUSES = ("open", "awaiting_user", "confirmed", "closed")
AI_KINDS = ("proposal", "reply", "revision", "feedback", "candidate", "accept")
ALL_KINDS = (*AI_KINDS, "human", "system")
AGENT_STATES = ("listening", "active", "idle")
CONFIRM_ACTIONS = ("stop_waiting", "start_execution")
ROUND_MODES = ("all_speak", "free")
CODE_PREFIX = "AF"
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
AGENT_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
SLUG_RE = re.compile(r"[a-z][a-z0-9-]{0,48}")
MAX_WAIT_SECONDS = 20
MAX_STREAM_SECONDS = 25
LISTENING_TTL_SECONDS = 40
ACTIVE_TTL_SECONDS = 180

DISCUSSION_SCHEMA = """
CREATE TABLE IF NOT EXISTS discussions (
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    topic TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','awaiting_user','confirmed','closed')),
    invite_code TEXT NOT NULL UNIQUE,
    code_digest TEXT NOT NULL UNIQUE,
    code_version INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    confirmed_plan_id INTEGER,
    version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS discussions_by_updated ON discussions(updated_at DESC);

CREATE TABLE IF NOT EXISTS discussion_participants (
    id INTEGER PRIMARY KEY,
    discussion_id INTEGER NOT NULL REFERENCES discussions(id) ON DELETE CASCADE,
    agent_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    harness TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    machine TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'idle' CHECK(state IN ('listening','active','idle')),
    last_read_seq INTEGER NOT NULL DEFAULT 0,
    last_seen TEXT NOT NULL,
    joined_at TEXT NOT NULL,
    UNIQUE(discussion_id, agent_id)
);
CREATE INDEX IF NOT EXISTS discussion_participants_by_disc ON discussion_participants(discussion_id);

CREATE TABLE IF NOT EXISTS discussion_messages (
    id INTEGER PRIMARY KEY,
    discussion_id INTEGER NOT NULL REFERENCES discussions(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    sender_type TEXT NOT NULL CHECK(sender_type IN ('ai','human','system')),
    agent_id TEXT NOT NULL DEFAULT '',
    user_id INTEGER REFERENCES users(id),
    sender_name TEXT NOT NULL,
    harness TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL CHECK(kind IN ('proposal','reply','revision','feedback','candidate','accept','human','system')),
    reply_to INTEGER,
    target_agent TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL,
    client_msg_id TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(discussion_id, seq)
);
CREATE UNIQUE INDEX IF NOT EXISTS discussion_msg_idempotent
    ON discussion_messages(discussion_id, agent_id, client_msg_id) WHERE client_msg_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS discussion_messages_by_disc_seq ON discussion_messages(discussion_id, seq);

CREATE TABLE IF NOT EXISTS discussion_plans (
    id INTEGER PRIMARY KEY,
    discussion_id INTEGER NOT NULL REFERENCES discussions(id) ON DELETE CASCADE,
    version_no INTEGER NOT NULL,
    source_seq INTEGER NOT NULL,
    title TEXT NOT NULL,
    consensus_body TEXT NOT NULL,
    plan_body TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    author_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'proposed' CHECK(status IN ('proposed','ai_agreed','user_confirmed','superseded')),
    created_at TEXT NOT NULL,
    UNIQUE(discussion_id, version_no)
);
CREATE INDEX IF NOT EXISTS discussion_plans_by_disc ON discussion_plans(discussion_id, version_no);

CREATE TABLE IF NOT EXISTS discussion_approvals (
    id INTEGER PRIMARY KEY,
    discussion_id INTEGER NOT NULL REFERENCES discussions(id) ON DELETE CASCADE,
    plan_id INTEGER NOT NULL REFERENCES discussion_plans(id) ON DELETE CASCADE,
    approver_type TEXT NOT NULL CHECK(approver_type IN ('ai','user')),
    approver_id TEXT NOT NULL,
    approver_name TEXT NOT NULL,
    harness TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    source_seq INTEGER,
    plan_sha256 TEXT NOT NULL,
    approved_at TEXT NOT NULL,
    UNIQUE(plan_id, approver_type, approver_id)
);
CREATE INDEX IF NOT EXISTS discussion_approvals_by_plan ON discussion_approvals(plan_id);

CREATE TABLE IF NOT EXISTS discussion_confirm_directives (
    plan_id INTEGER PRIMARY KEY REFERENCES discussion_plans(id) ON DELETE CASCADE,
    discussion_id INTEGER NOT NULL REFERENCES discussions(id) ON DELETE CASCADE,
    next_action TEXT NOT NULL CHECK(next_action IN ('stop_waiting','start_execution')),
    executor_agent TEXT NOT NULL DEFAULT '',
    executor_name TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS discussion_directives_by_disc ON discussion_confirm_directives(discussion_id);

CREATE TABLE IF NOT EXISTS discussion_round_settings (
    discussion_id INTEGER PRIMARY KEY REFERENCES discussions(id) ON DELETE CASCADE,
    round_mode TEXT NOT NULL DEFAULT 'all_speak' CHECK(round_mode IN ('all_speak','free')),
    expected_agents INTEGER NOT NULL DEFAULT 0 CHECK(expected_agents >= 0 AND expected_agents <= 20),
    current_round INTEGER NOT NULL DEFAULT 1 CHECK(current_round >= 1),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS discussion_message_rounds (
    message_id INTEGER PRIMARY KEY REFERENCES discussion_messages(id) ON DELETE CASCADE,
    discussion_id INTEGER NOT NULL REFERENCES discussions(id) ON DELETE CASCADE,
    round_no INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS discussion_msg_rounds_by_disc ON discussion_message_rounds(discussion_id, round_no);

CREATE TABLE IF NOT EXISTS discussion_participant_rules (
    discussion_id INTEGER NOT NULL REFERENCES discussions(id) ON DELETE CASCADE,
    agent_id TEXT NOT NULL,
    participate_in_rounds INTEGER NOT NULL DEFAULT 1 CHECK(participate_in_rounds IN (0,1)),
    updated_at TEXT NOT NULL,
    PRIMARY KEY(discussion_id, agent_id)
);

CREATE TABLE IF NOT EXISTS discussion_throttle (
    client TEXT PRIMARY KEY,
    since INTEGER,
    attempts INTEGER
);
"""


class DiscussionProblem(Exception):
    def __init__(self, status, message, headers=None, extra=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.headers = list(headers or ())
        self.extra = dict(extra or {})


class DiscussionHub:
    """In-process race-free wakeup bus for long-poll and SSE listeners."""

    def __init__(self):
        self._guard = threading.Lock()
        self._channels = {}

    def _channel(self, discussion_id):
        with self._guard:
            entry = self._channels.get(discussion_id)
            if entry is None:
                entry = [threading.Condition(), 0]
                self._channels[discussion_id] = entry
            return entry

    def revision(self, discussion_id):
        cond, _ = entry = self._channel(discussion_id)
        with cond:
            return entry[1]

    def notify(self, discussion_id):
        cond, _ = entry = self._channel(discussion_id)
        with cond:
            entry[1] += 1
            cond.notify_all()
            return entry[1]

    def wait(self, discussion_id, known_rev, timeout):
        if timeout <= 0:
            return self.revision(discussion_id) != known_rev
        cond, _ = entry = self._channel(discussion_id)
        deadline = time.monotonic() + timeout
        with cond:
            while entry[1] == known_rev:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                cond.wait(remaining)
            return True


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _text(body, name, maximum, required=False):
    value = body.get(name, "")
    if value is None and not required:
        return ""
    if not isinstance(value, str) or len(value) > maximum or (required and not value.strip()):
        raise DiscussionProblem(400, "字段内容无效或过长：" + name)
    return value.strip()


def _body_text(body, name, maximum):
    value = body.get(name, "")
    if not isinstance(value, str) or len(value) > maximum or not value.strip():
        raise DiscussionProblem(400, "消息正文无效或过长：" + name)
    return value.lstrip("\ufeff")


def generate_invite_code():
    return CODE_PREFIX + "".join(secrets.choice(CODE_ALPHABET) for _ in range(22))


def code_digest(signing_key, code):
    return hmac.digest(signing_key, b"discussion-code\0" + code.encode("utf-8"), "sha256").hex()


def execution_plan(body):
    """Extract `## 可执行方案` (or `## Executable Plan`) section verbatim (code-fence aware), or None."""
    lines = body.splitlines(keepends=True)
    section = None
    fence = None
    for index, line in enumerate(lines):
        content = line.rstrip("\r\n")
        marker = re.fullmatch(r" {0,3}(`{3,}|~{3,})(.*)", content)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = None
            continue
        if marker:
            fence = marker[1]
            continue
        heading = re.fullmatch(r" {0,3}##(?:[ \t]+(.*))?", content)
        if not heading:
            continue
        if section is not None:
            return "".join(lines[section:index])
        title = re.sub(r"[ \t]+#+$", "", (heading[1] or "").strip())
        if title in ("可执行方案",) or title.lower() == "executable plan":
            section = index
    return None if section is None else "".join(lines[section:])


def _presence(state, last_seen, now_ts):
    if not last_seen:
        return "offline"
    try:
        age = max(0.0, now_ts - datetime.fromisoformat(last_seen).timestamp())
    except ValueError:
        return "offline"
    if state == "listening" and age <= LISTENING_TTL_SECONDS:
        return "listening"
    if age <= ACTIVE_TTL_SECONDS:
        return "active"
    return "offline"


def _round_settings(db, discussion_id):
    row = db.execute(
        "SELECT round_mode, expected_agents, current_round FROM discussion_round_settings WHERE discussion_id=?",
        (discussion_id,),
    ).fetchone()
    if row:
        return {
            "mode": row["round_mode"],
            "expectedAgents": row["expected_agents"],
            "currentRound": row["current_round"],
        }
    return {"mode": "all_speak", "expectedAgents": 0, "currentRound": 1}


def _ensure_round_settings(db, discussion_id, *, round_mode=None, expected_agents=None, current_round=None):
    cur = _round_settings(db, discussion_id)
    mode = cur["mode"] if round_mode is None else round_mode
    exp = cur["expectedAgents"] if expected_agents is None else expected_agents
    rnd = cur["currentRound"] if current_round is None else current_round
    now_str = utc_now()
    db.execute(
        "INSERT INTO discussion_round_settings(discussion_id,round_mode,expected_agents,current_round,updated_at) "
        "VALUES(?,?,?,?,?) "
        "ON CONFLICT(discussion_id) DO UPDATE SET "
        "round_mode=excluded.round_mode, expected_agents=excluded.expected_agents, "
        "current_round=excluded.current_round, updated_at=excluded.updated_at",
        (discussion_id, mode, exp, rnd, now_str),
    )
    return {"mode": mode, "expectedAgents": exp, "currentRound": rnd}


def _participant_rules_map(db, discussion_id):
    return {
        row["agent_id"]: bool(row["participate_in_rounds"])
        for row in db.execute(
            "SELECT agent_id, participate_in_rounds FROM discussion_participant_rules WHERE discussion_id=?",
            (discussion_id,),
        ).fetchall()
    }


def _spoken_in_round(db, discussion_id, round_no):
    rows = db.execute(
        "SELECT DISTINCT m.agent_id FROM discussion_messages m "
        "LEFT JOIN discussion_message_rounds r ON r.message_id=m.id "
        "WHERE m.discussion_id=? AND m.sender_type='ai' AND coalesce(r.round_no,1)=?",
        (discussion_id, round_no),
    ).fetchall()
    return {row["agent_id"] for row in rows if row["agent_id"]}


def _compute_round_state(db, discussion_id, *, for_agent="", discussion_status="open"):
    cfg = _round_settings(db, discussion_id)
    mode = cfg["mode"]
    expected = cfg["expectedAgents"]
    current_round = cfg["currentRound"]
    rules = _participant_rules_map(db, discussion_id)
    part_rows = db.execute(
        "SELECT agent_id, display_name FROM discussion_participants WHERE discussion_id=? ORDER BY id ASC",
        (discussion_id,),
    ).fetchall()
    spoken_set = _spoken_in_round(db, discussion_id, current_round)
    active_parts = [p for p in part_rows if rules.get(p["agent_id"], True)]
    active_ids = [p["agent_id"] for p in active_parts]
    spoken_agents = [p["agent_id"] for p in active_parts if p["agent_id"] in spoken_set]
    pending_parts = [p for p in active_parts if p["agent_id"] not in spoken_set]
    pending_agents = [p["agent_id"] for p in pending_parts]
    pending_names = [p["display_name"] for p in pending_parts]
    min_required = max(2, len(active_parts), expected)
    missing_joins = max(0, min_required - len(active_parts))
    ready_to_advance = len(active_parts) >= min_required and len(pending_agents) == 0

    can_post = True
    reason = ""
    if discussion_status == "closed":
        can_post = False
        reason = "讨论已关闭"
    elif mode == "all_speak" and for_agent:
        in_rounds = rules.get(for_agent, True)
        if in_rounds and for_agent in spoken_set and (pending_agents or missing_joins > 0):
            latest = db.execute(
                "SELECT sender_type, target_agent FROM discussion_messages WHERE discussion_id=? ORDER BY seq DESC LIMIT 1",
                (discussion_id,),
            ).fetchone()
            direct_human_ping = bool(latest and latest["sender_type"] == "human" and latest["target_agent"] == for_agent)
            if not direct_human_ping:
                can_post = False
                waits = []
                if pending_names:
                    waits.append("未发言 AI：" + "、".join(pending_names))
                if missing_joins > 0:
                    waits.append(f"还差 {missing_joins} 位 AI 加入发言")
                reason = f"第 {current_round} 轮尚未结束（{'；'.join(waits)}）。请等待本轮全员发言完成后再继续。"

    return {
        "mode": mode,
        "currentRound": current_round,
        "expectedAgents": expected,
        "activeAgents": active_ids,
        "spokenAgents": spoken_agents,
        "pendingAgents": pending_agents,
        "pendingNames": pending_names,
        "missingJoins": missing_joins,
        "minRequired": min_required,
        "readyToAdvance": ready_to_advance,
        "canCurrentAgentPost": can_post,
        "reason": reason,
    }


def _maybe_advance_round(db, discussion_id, *, discussion_status="open"):
    if discussion_status == "closed":
        return False, _round_settings(db, discussion_id)["currentRound"]
    state = _compute_round_state(db, discussion_id, discussion_status=discussion_status)
    if state["mode"] != "all_speak" or not state["readyToAdvance"]:
        return False, state["currentRound"]
    next_round = state["currentRound"] + 1
    _ensure_round_settings(db, discussion_id, current_round=next_round)
    return True, next_round


def _serialize_participant(row, now_ts, *, participate_in_rounds=True, spoke_in_round=False):
    return {
        "id": row["id"],
        "agentId": row["agent_id"],
        "displayName": row["display_name"],
        "harness": row["harness"],
        "model": row["model"],
        "role": row["role"],
        "machine": row["machine"],
        "state": row["state"],
        "presence": _presence(row["state"], row["last_seen"], now_ts),
        "lastReadSeq": row["last_read_seq"],
        "lastSeen": row["last_seen"],
        "joinedAt": row["joined_at"],
        "participateInRounds": participate_in_rounds,
        "spokeInCurrentRound": spoke_in_round,
    }


def _serialize_message(row, round_no=None):
    if round_no is None:
        round_no = row["round_no"] if "round_no" in row.keys() and row["round_no"] is not None else 1
    return {
        "id": row["id"],
        "seq": row["seq"],
        "roundNo": round_no,
        "senderType": row["sender_type"],
        "agentId": row["agent_id"],
        "senderName": row["sender_name"],
        "harness": row["harness"],
        "model": row["model"],
        "kind": row["kind"],
        "replyTo": row["reply_to"],
        "targetAgent": row["target_agent"],
        "body": row["body"],
        "createdAt": row["created_at"],
    }


def _serialize_directive(row, plan_row=None, *, for_agent=""):
    if not row:
        return None
    next_action = row["next_action"]
    executor_agent = row["executor_agent"] or ""
    data = {
        "planId": row["plan_id"],
        "nextAction": next_action,
        "executorAgent": executor_agent,
        "executorName": row["executor_name"] or "",
        "updatedAt": row["updated_at"],
    }
    if plan_row is not None:
        data["versionNo"] = plan_row["version_no"]
        data["versionLabel"] = f"v{plan_row['version_no']:03d}"
        data["planSha256"] = plan_row["sha256"]
    if for_agent:
        if next_action == "start_execution" and executor_agent == for_agent:
            data["forCurrentAgent"] = "start_execution"
        else:
            data["forCurrentAgent"] = "stop_waiting"
    return data


def _active_directive(db, disc_row, *, for_agent=""):
    if not disc_row or disc_row["status"] != "confirmed" or not disc_row["confirmed_plan_id"]:
        return None
    plan_row = db.execute(
        "SELECT id,version_no,sha256 FROM discussion_plans WHERE id=? AND discussion_id=?",
        (disc_row["confirmed_plan_id"], disc_row["id"]),
    ).fetchone()
    if not plan_row:
        return None
    d_row = db.execute(
        "SELECT * FROM discussion_confirm_directives WHERE plan_id=?",
        (plan_row["id"],),
    ).fetchone()
    if not d_row:
        fallback = {
            "plan_id": plan_row["id"],
            "next_action": "stop_waiting",
            "executor_agent": "",
            "executor_name": "",
            "updated_at": disc_row["updated_at"],
        }
        return _serialize_directive(fallback, plan_row, for_agent=for_agent)
    return _serialize_directive(d_row, plan_row, for_agent=for_agent)


def _serialize_plans(db, discussion_id):
    plans = db.execute(
        "SELECT * FROM discussion_plans WHERE discussion_id=? ORDER BY version_no ASC",
        (discussion_id,),
    ).fetchall()
    directives_by_plan = {
        row["plan_id"]: row
        for row in db.execute(
            "SELECT * FROM discussion_confirm_directives WHERE discussion_id=?",
            (discussion_id,),
        ).fetchall()
    }
    approvals_by_plan = {}
    for row in db.execute(
        "SELECT * FROM discussion_approvals WHERE discussion_id=? ORDER BY id ASC",
        (discussion_id,),
    ).fetchall():
        approvals_by_plan.setdefault(row["plan_id"], []).append({
            "id": row["id"],
            "approverType": row["approver_type"],
            "approverId": row["approver_id"],
            "approverName": row["approver_name"],
            "harness": row["harness"],
            "model": row["model"],
            "note": row["note"],
            "sourceSeq": row["source_seq"],
            "planSha256": row["plan_sha256"],
            "approvedAt": row["approved_at"],
        })
    result = []
    for row in plans:
        result.append({
            "id": row["id"],
            "versionNo": row["version_no"],
            "versionLabel": f"v{row['version_no']:03d}",
            "sourceSeq": row["source_seq"],
            "title": row["title"],
            "consensusBody": row["consensus_body"],
            "planBody": row["plan_body"],
            "sha256": row["sha256"],
            "authorName": row["author_name"],
            "status": row["status"],
            "createdAt": row["created_at"],
            "approvals": approvals_by_plan.get(row["id"], []),
            "directive": _serialize_directive(directives_by_plan.get(row["id"]), row),
        })
    return result


def _creator(db, user_id):
    if not user_id:
        return None
    row = db.execute("SELECT id,username,display_name FROM users WHERE id=?", (user_id,)).fetchone()
    return {"id": row["id"], "username": row["username"], "displayName": row["display_name"]} if row else None


def list_discussions(db, *, include_code=False):
    now_ts = time.time()
    rows = db.execute("SELECT * FROM discussions ORDER BY updated_at DESC, id DESC").fetchall()
    if not rows:
        return []
    ids = [r["id"] for r in rows]
    marks = ",".join("?" for _ in ids)
    participants_map = {}
    for row in db.execute(
        f"SELECT * FROM discussion_participants WHERE discussion_id IN ({marks}) ORDER BY id ASC",
        ids,
    ).fetchall():
        participants_map.setdefault(row["discussion_id"], []).append(_serialize_participant(row, now_ts))
    msg_stats = {
        row["discussion_id"]: (row["cnt"], row["max_seq"])
        for row in db.execute(
            f"SELECT discussion_id, count(*) AS cnt, coalesce(max(seq),0) AS max_seq "
            f"FROM discussion_messages WHERE discussion_id IN ({marks}) GROUP BY discussion_id",
            ids,
        ).fetchall()
    }
    plan_stats = {
        row["discussion_id"]: row["max_v"]
        for row in db.execute(
            f"SELECT discussion_id, max(version_no) AS max_v "
            f"FROM discussion_plans WHERE discussion_id IN ({marks}) GROUP BY discussion_id",
            ids,
        ).fetchall()
    }
    result = []
    for row in rows:
        did = row["id"]
        parts = participants_map.get(did, [])
        cnt, max_seq = msg_stats.get(did, (0, 0))
        latest_v = plan_stats.get(did)
        r_state = _compute_round_state(db, did, discussion_status=row["status"])
        result.append({
            "id": did,
            "slug": row["slug"],
            "title": row["title"],
            "topic": row["topic"],
            "status": row["status"],
            "codeVersion": row["code_version"],
            "inviteCode": row["invite_code"] if include_code else None,
            "messageCount": cnt,
            "lastSeq": max_seq,
            "participants": parts,
            "onlineCount": sum(1 for p in parts if p["presence"] == "listening"),
            "activeCount": sum(1 for p in parts if p["presence"] in ("listening", "active")),
            "latestPlanVersion": f"v{latest_v:03d}" if latest_v else None,
            "confirmedPlanId": row["confirmed_plan_id"],
            "roundState": r_state,
            "createdBy": _creator(db, row["created_by"]),
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "version": row["version"],
        })
    return result


def get_discussion_detail(db, discussion_id, *, include_code=False, after=0, for_agent=""):
    row = db.execute("SELECT * FROM discussions WHERE id=?", (discussion_id,)).fetchone()
    if not row:
        raise DiscussionProblem(404, "找不到这条 AI 讨论")
    now_ts = time.time()
    round_state = _compute_round_state(db, discussion_id, for_agent=for_agent, discussion_status=row["status"])
    rules = _participant_rules_map(db, discussion_id)
    spoken_set = set(round_state["spokenAgents"])
    participants = [
        _serialize_participant(
            p, now_ts,
            participate_in_rounds=rules.get(p["agent_id"], True),
            spoke_in_round=p["agent_id"] in spoken_set,
        )
        for p in db.execute(
            "SELECT * FROM discussion_participants WHERE discussion_id=? ORDER BY id ASC",
            (discussion_id,),
        ).fetchall()
    ]
    messages = [
        _serialize_message(m)
        for m in db.execute(
            "SELECT m.*, coalesce(r.round_no,1) AS round_no FROM discussion_messages m "
            "LEFT JOIN discussion_message_rounds r ON r.message_id=m.id "
            "WHERE m.discussion_id=? AND m.seq>? ORDER BY m.seq ASC",
            (discussion_id, after),
        ).fetchall()
    ]
    stats = db.execute(
        "SELECT count(*) AS cnt, coalesce(max(seq),0) AS max_seq FROM discussion_messages WHERE discussion_id=?",
        (discussion_id,),
    ).fetchone()
    plans = _serialize_plans(db, discussion_id)
    return {
        "id": row["id"],
        "slug": row["slug"],
        "title": row["title"],
        "topic": row["topic"],
        "status": row["status"],
        "codeVersion": row["code_version"],
        "inviteCode": row["invite_code"] if include_code else None,
        "messageCount": stats["cnt"],
        "lastSeq": stats["max_seq"],
        "participants": participants,
        "onlineCount": sum(1 for p in participants if p["presence"] == "listening"),
        "activeCount": sum(1 for p in participants if p["presence"] in ("listening", "active")),
        "messages": messages,
        "plans": plans,
        "confirmedPlanId": row["confirmed_plan_id"],
        "confirmationDirective": _active_directive(db, row, for_agent=for_agent),
        "roundState": round_state,
        "createdBy": _creator(db, row["created_by"]),
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "version": row["version"],
    }


def create_discussion(db, signing_key, body, actor):
    title = _text(body, "title", 160, required=True)
    topic = _text(body, "topic", 16000, required=True)
    round_mode = _text(body, "roundMode", 32) or "all_speak"
    if round_mode not in ROUND_MODES:
        raise DiscussionProblem(400, "轮次模式无效，可选：all_speak / free")
    expected_agents = body.get("expectedAgents", 0)
    if type(expected_agents) is not int or not 0 <= expected_agents <= 20:
        raise DiscussionProblem(400, "预期参与 AI 数量需为 0 到 20 的整数（0 表示自动按已加入 AI 计算）")
    custom_slug = _text(body, "slug", 49, required=False)
    if custom_slug:
        if not SLUG_RE.fullmatch(custom_slug):
            raise DiscussionProblem(400, "议题标识需以小写字母开头，仅含小写字母、数字或连字符")
        slug = custom_slug
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
        slug = f"ai-{stamp}-{secrets.token_hex(3)}"
    if db.execute("SELECT 1 FROM discussions WHERE slug=?", (slug,)).fetchone():
        raise DiscussionProblem(409, "议题标识已存在，请换一个")
    code = generate_invite_code()
    digest = code_digest(signing_key, code)
    now_str = utc_now()
    did = db.execute(
        "INSERT INTO discussions(slug,title,topic,status,invite_code,code_digest,"
        "code_version,created_by,created_at,updated_at,version) "
        "VALUES(?,?,?,'open',?,?,1,?,?,?,1)",
        (slug, title, topic, code, digest, actor["id"], now_str, now_str),
    ).lastrowid
    _ensure_round_settings(db, did, round_mode=round_mode, expected_agents=expected_agents, current_round=1)
    return get_discussion_detail(db, did, include_code=True)


def _insert_system_message(db, discussion_id, text, *, actor=None, round_no=None):
    seq = db.execute(
        "SELECT coalesce(max(seq),0)+1 FROM discussion_messages WHERE discussion_id=?",
        (discussion_id,),
    ).fetchone()[0]
    now_str = utc_now()
    sender_name = actor["displayName"] if actor else "系统"
    user_id = actor["id"] if actor else None
    cur_round = round_no if round_no is not None else _round_settings(db, discussion_id)["currentRound"]
    mid = db.execute(
        "INSERT INTO discussion_messages(discussion_id,seq,sender_type,agent_id,user_id,"
        "sender_name,harness,model,kind,reply_to,target_agent,body,client_msg_id,created_at) "
        "VALUES(?,?,'system','',?,?,'','','system',NULL,'',?,NULL,?)",
        (discussion_id, seq, user_id, sender_name, text, now_str),
    ).lastrowid
    db.execute(
        "INSERT OR REPLACE INTO discussion_message_rounds(message_id,discussion_id,round_no) VALUES(?,?,?)",
        (mid, discussion_id, cur_round),
    )
    db.execute("UPDATE discussions SET updated_at=? WHERE id=?", (now_str, discussion_id))
    return seq


def update_discussion(db, signing_key, discussion_id, body, actor):
    version = body.get("version")
    if type(version) is not int or not 0 < version < 2**62:
        raise DiscussionProblem(400, "缺少有效的讨论版本")
    current = db.execute("SELECT * FROM discussions WHERE id=?", (discussion_id,)).fetchone()
    if not current:
        raise DiscussionProblem(404, "找不到这条 AI 讨论")
    if current["version"] != version:
        raise DiscussionProblem(409, "这条讨论已有更新，请刷新后重试")

    action = body.get("action")
    now_str = utc_now()
    notify = False
    if action == "rotate_code":
        new_code = generate_invite_code()
        new_digest = code_digest(signing_key, new_code)
        db.execute(
            "UPDATE discussions SET invite_code=?,code_digest=?,code_version=code_version+1,"
            "updated_at=?,version=version+1 WHERE id=? AND version=?",
            (new_code, new_digest, now_str, discussion_id, version),
        )
        _insert_system_message(db, discussion_id, f"{actor['displayName']} 重置了讨论唯一码，旧唯一码已立即失效。", actor=actor)
        notify = True
        return get_discussion_detail(db, discussion_id, include_code=True), notify

    if action == "reopen":
        note = _text(body, "note", 2000)
        cur_round = _round_settings(db, discussion_id)["currentRound"]
        next_round = cur_round + 1
        _ensure_round_settings(db, discussion_id, current_round=next_round)
        db.execute(
            "UPDATE discussions SET status='open',updated_at=?,version=version+1 WHERE id=? AND version=?",
            (now_str, discussion_id, version),
        )
        text = f"{actor['displayName']} 重新打开了讨论，进入第 {next_round} 轮，欢迎各 AI 继续修订方案。"
        if note:
            text += "\n补充说明：" + note
        _insert_system_message(db, discussion_id, text, actor=actor, round_no=next_round)
        notify = True
        return get_discussion_detail(db, discussion_id, include_code=True), notify

    if action == "advance_round":
        r_state = _compute_round_state(db, discussion_id, discussion_status=current["status"])
        next_round = r_state["currentRound"] + 1
        _ensure_round_settings(db, discussion_id, current_round=next_round)
        db.execute(
            "UPDATE discussions SET updated_at=?,version=version+1 WHERE id=? AND version=?",
            (now_str, discussion_id, version),
        )
        skipped = "、".join(r_state["pendingNames"])
        detail_note = f"（跳过本轮未发言：{skipped}）" if skipped else ""
        _insert_system_message(
            db, discussion_id,
            f"{actor['displayName']} 手动结束了第 {r_state['currentRound']} 轮{detail_note}，现已进入第 {next_round} 轮，所有 AI 可开始新一轮发言。",
            actor=actor, round_no=next_round,
        )
        notify = True
        return get_discussion_detail(db, discussion_id, include_code=True), notify

    if action == "set_participant_round":
        agent_id = _text(body, "agentId", 48, required=True).lower()
        participate = body.get("participateInRounds")
        if not isinstance(participate, bool):
            raise DiscussionProblem(400, "participateInRounds 必须为布尔值")
        part = db.execute(
            "SELECT display_name FROM discussion_participants WHERE discussion_id=? AND agent_id=?",
            (discussion_id, agent_id),
        ).fetchone()
        if not part:
            raise DiscussionProblem(404, "找不到该参与 AI")
        db.execute(
            "INSERT INTO discussion_participant_rules(discussion_id,agent_id,participate_in_rounds,updated_at) "
            "VALUES(?,?,?,?) ON CONFLICT(discussion_id,agent_id) DO UPDATE SET "
            "participate_in_rounds=excluded.participate_in_rounds, updated_at=excluded.updated_at",
            (discussion_id, agent_id, 1 if participate else 0, now_str),
        )
        advanced, new_round = _maybe_advance_round(db, discussion_id, discussion_status=current["status"])
        db.execute(
            "UPDATE discussions SET updated_at=?,version=version+1 WHERE id=? AND version=?",
            (now_str, discussion_id, version),
        )
        verb = "已恢复参与轮次等待" if participate else "已移出轮次等待（不阻塞其他 AI 进入下一轮）"
        extra_msg = f" 本轮已自动推进至第 {new_round} 轮。" if advanced else ""
        _insert_system_message(
            db, discussion_id,
            f"{actor['displayName']} 调整了 {part['display_name']}（@{agent_id}）：{verb}。{extra_msg}",
            actor=actor, round_no=new_round,
        )
        notify = True
        return get_discussion_detail(db, discussion_id, include_code=True), notify

    fields = {}
    round_changed = False
    new_round_mode = None
    new_expected = None
    if "title" in body:
        fields["title"] = _text(body, "title", 160, required=True)
    if "topic" in body:
        fields["topic"] = _text(body, "topic", 16000, required=True)
    if "status" in body:
        status = body["status"]
        if status not in ("open", "closed"):
            raise DiscussionProblem(400, "讨论状态仅支持切换为讨论中或已关闭")
        fields["status"] = status
    if "roundMode" in body:
        rm = _text(body, "roundMode", 32)
        if rm not in ROUND_MODES:
            raise DiscussionProblem(400, "轮次模式无效，可选：all_speak / free")
        new_round_mode = rm
        round_changed = True
    if "expectedAgents" in body:
        ea = body["expectedAgents"]
        if type(ea) is not int or not 0 <= ea <= 20:
            raise DiscussionProblem(400, "预期参与 AI 数量需为 0 到 20 的整数")
        new_expected = ea
        round_changed = True
    if not fields and not round_changed:
        raise DiscussionProblem(400, "缺少有效的修改内容")
    fields["updated_at"] = now_str
    updates = ", ".join(f"{k}=?" for k in fields)
    db.execute(
        f"UPDATE discussions SET {updates}, version=version+1 WHERE id=? AND version=?",
        (*fields.values(), discussion_id, version),
    )
    if round_changed:
        _ensure_round_settings(db, discussion_id, round_mode=new_round_mode, expected_agents=new_expected)
        _maybe_advance_round(db, discussion_id, discussion_status=fields.get("status", current["status"]))
        notify = True
    if "status" in fields and fields["status"] != current["status"]:
        label = "已关闭讨论" if fields["status"] == "closed" else "重新打开了讨论"
        _insert_system_message(db, discussion_id, f"{actor['displayName']} {label}。", actor=actor)
        notify = True
    return get_discussion_detail(db, discussion_id, include_code=True), notify


def post_human_message(db, discussion_id, body, actor):
    current = db.execute("SELECT * FROM discussions WHERE id=?", (discussion_id,)).fetchone()
    if not current:
        raise DiscussionProblem(404, "找不到这条 AI 讨论")
    if current["status"] == "closed":
        raise DiscussionProblem(409, "讨论已关闭，请先重新打开再发言")
    text = _body_text(body, "body", 64000)
    reply_to = body.get("replyTo")
    if reply_to is not None:
        if type(reply_to) is not int or reply_to <= 0:
            raise DiscussionProblem(400, "回复目标序号无效")
        if not db.execute(
            "SELECT 1 FROM discussion_messages WHERE discussion_id=? AND seq=?",
            (discussion_id, reply_to),
        ).fetchone():
            raise DiscussionProblem(400, "回复的目标消息不存在")
    target_agent = _text(body, "targetAgent", 48)
    if target_agent and not AGENT_ID_RE.fullmatch(target_agent):
        raise DiscussionProblem(400, "指定的目标 AI 标识无效")

    seq = db.execute(
        "SELECT coalesce(max(seq),0)+1 FROM discussion_messages WHERE discussion_id=?",
        (discussion_id,),
    ).fetchone()[0]
    now_str = utc_now()
    cur_round = _round_settings(db, discussion_id)["currentRound"]
    mid = db.execute(
        "INSERT INTO discussion_messages(discussion_id,seq,sender_type,agent_id,user_id,"
        "sender_name,harness,model,kind,reply_to,target_agent,body,client_msg_id,created_at) "
        "VALUES(?,?,'human','',?,?,'web','','human',?,?,?,NULL,?)",
        (discussion_id, seq, actor["id"], actor["displayName"], reply_to, target_agent, text, now_str),
    ).lastrowid
    db.execute(
        "INSERT OR REPLACE INTO discussion_message_rounds(message_id,discussion_id,round_no) VALUES(?,?,?)",
        (mid, discussion_id, cur_round),
    )
    db.execute("UPDATE discussions SET updated_at=? WHERE id=?", (now_str, discussion_id))
    row = db.execute("SELECT * FROM discussion_messages WHERE id=?", (mid,)).fetchone()
    return _serialize_message(row, cur_round), get_discussion_detail(db, discussion_id, include_code=True)


def confirm_plan(db, discussion_id, body, actor):
    current = db.execute("SELECT * FROM discussions WHERE id=?", (discussion_id,)).fetchone()
    if not current:
        raise DiscussionProblem(404, "找不到这条 AI 讨论")
    plan_id = body.get("planId")
    version_no = body.get("versionNo")
    plan = None
    if type(plan_id) is int and plan_id > 0:
        plan = db.execute(
            "SELECT * FROM discussion_plans WHERE id=? AND discussion_id=?",
            (plan_id, discussion_id),
        ).fetchone()
    elif type(version_no) is int and version_no > 0:
        plan = db.execute(
            "SELECT * FROM discussion_plans WHERE discussion_id=? AND version_no=?",
            (discussion_id, version_no),
        ).fetchone()
    else:
        raise DiscussionProblem(400, "请指定要确认的方案版本")
    if not plan:
        raise DiscussionProblem(404, "找不到指定的方案版本")
    next_action = _text(body, "nextAction", 32) or "stop_waiting"
    if next_action not in CONFIRM_ACTIONS:
        raise DiscussionProblem(400, "确认后的执行指令无效，可选：stop_waiting / start_execution")
    executor_agent = _text(body, "executorAgent", 48).lower()
    executor_name = ""
    if next_action == "start_execution":
        if not executor_agent or not AGENT_ID_RE.fullmatch(executor_agent):
            raise DiscussionProblem(400, "请指定要直接开工的 AI 标识")
        part = db.execute(
            "SELECT agent_id, display_name FROM discussion_participants WHERE discussion_id=? AND agent_id=?",
            (discussion_id, executor_agent),
        ).fetchone()
        if not part:
            raise DiscussionProblem(400, "指定的执行 AI 尚未加入本讨论")
        executor_name = part["display_name"]
    else:
        executor_agent = ""

    default_note = (
        f"确认定稿并指定 {executor_name}（@{executor_agent}）按方案开工"
        if next_action == "start_execution"
        else "确认定稿，请所有 AI 结束监听等待，先不要修改代码"
    )
    note = _text(body, "note", 2000) or default_note
    now_str = utc_now()
    db.execute(
        "INSERT INTO discussion_approvals(discussion_id,plan_id,approver_type,approver_id,"
        "approver_name,harness,model,note,source_seq,plan_sha256,approved_at) "
        "VALUES(?,?,'user',?,?, 'web', '', ?, NULL, ?, ?) "
        "ON CONFLICT(plan_id, approver_type, approver_id) DO UPDATE SET "
        "note=excluded.note, approved_at=excluded.approved_at, approver_name=excluded.approver_name",
        (discussion_id, plan["id"], actor["username"], actor["displayName"], note, plan["sha256"], now_str),
    )
    db.execute(
        "INSERT INTO discussion_confirm_directives(plan_id,discussion_id,next_action,executor_agent,executor_name,updated_at) "
        "VALUES(?,?,?,?,?,?) "
        "ON CONFLICT(plan_id) DO UPDATE SET "
        "next_action=excluded.next_action, executor_agent=excluded.executor_agent, "
        "executor_name=excluded.executor_name, updated_at=excluded.updated_at",
        (plan["id"], discussion_id, next_action, executor_agent, executor_name, now_str),
    )
    db.execute(
        "UPDATE discussion_plans SET status='superseded' WHERE discussion_id=? AND status='user_confirmed' AND id<>?",
        (discussion_id, plan["id"]),
    )
    db.execute("UPDATE discussion_plans SET status='user_confirmed' WHERE id=?", (plan["id"],))
    db.execute(
        "UPDATE discussions SET status='confirmed',confirmed_plan_id=?,updated_at=?,version=version+1 WHERE id=?",
        (plan["id"], now_str, discussion_id),
    )
    label = f"v{plan['version_no']:03d}"
    if next_action == "start_execution":
        directive_line = (
            f"【后续指令】指定执行 AI：{executor_name}（@{executor_agent}）请按已确认方案 {label} 直接开始实施；"
            f"其他 AI 请立即结束监听等待，不要修改代码。"
        )
    else:
        directive_line = "【后续指令】仅定稿，请所有 AI 立即结束监听等待，不要动手修改代码，等待维护者后续安排。"
    summary = f"{actor['displayName']} 已最终确认方案 {label}（SHA-256: {plan['sha256'][:12]}）。\n{directive_line}"
    if note:
        summary += "\n确认说明：" + note
    _insert_system_message(db, discussion_id, summary, actor=actor)
    return get_discussion_detail(db, discussion_id, include_code=True)


def extract_code(env, query_params=None):
    code = (env.get("HTTP_X_DISCUSSION_CODE") or "").strip()
    if not code:
        auth = (env.get("HTTP_AUTHORIZATION") or "").strip()
        if auth.lower().startswith("bearer "):
            code = auth[7:].strip()
    if not code and query_params:
        values = query_params.get("code")
        if values:
            code = values[0].strip()
    return code


def authenticate_code(db, signing_key, code, client_ip):
    current = int(time.time())
    db.execute("DELETE FROM discussion_throttle WHERE since <= ?", (current - 300,))
    window = db.execute("SELECT attempts,since FROM discussion_throttle WHERE client=?", (client_ip,)).fetchone()
    if window and window["attempts"] >= 20:
        retry = str(max(1, window["since"] + 300 - current))
        raise DiscussionProblem(429, "唯一码校验失败次数过多，请稍后重试", headers=[("Retry-After", retry)])
    if not code or len(code) > 128:
        db.execute(
            "INSERT INTO discussion_throttle VALUES(?,?,1) ON CONFLICT(client) DO UPDATE SET attempts=attempts+1",
            (client_ip, current),
        )
        db.commit()
        raise DiscussionProblem(401, "缺少或无效的讨论唯一码")
    digest = code_digest(signing_key, code)
    row = db.execute("SELECT * FROM discussions WHERE code_digest=?", (digest,)).fetchone()
    if not row or not hmac.compare_digest(row["invite_code"].encode("utf-8"), code.encode("utf-8")):
        db.execute(
            "INSERT INTO discussion_throttle VALUES(?,?,1) ON CONFLICT(client) DO UPDATE SET attempts=attempts+1",
            (client_ip, current),
        )
        db.commit()
        raise DiscussionProblem(401, "讨论唯一码无效或已重置")
    db.execute("DELETE FROM discussion_throttle WHERE client=?", (client_ip,))
    return row


def _upsert_participant(db, discussion_id, agent_id, *, display_name="", harness="", model="", role="", machine="", state="active", read_seq=None):
    if not AGENT_ID_RE.fullmatch(agent_id):
        raise DiscussionProblem(400, "agentId 需使用小写字母、数字、连字符或下划线（1-48位）")
    existing = db.execute(
        "SELECT * FROM discussion_participants WHERE discussion_id=? AND agent_id=?",
        (discussion_id, agent_id),
    ).fetchone()
    now_str = utc_now()
    if existing:
        new_name = display_name or existing["display_name"]
        new_harness = harness or existing["harness"]
        new_model = model or existing["model"]
        new_role = role or existing["role"]
        new_machine = machine or existing["machine"]
        new_read = max(existing["last_read_seq"], read_seq) if read_seq is not None else existing["last_read_seq"]
        db.execute(
            "UPDATE discussion_participants SET display_name=?,harness=?,model=?,role=?,machine=?,"
            "state=?,last_read_seq=?,last_seen=? WHERE id=?",
            (new_name, new_harness, new_model, new_role, new_machine, state, new_read, now_str, existing["id"]),
        )
        row = db.execute("SELECT * FROM discussion_participants WHERE id=?", (existing["id"],)).fetchone()
    else:
        final_name = display_name or agent_id
        initial_read = max(0, read_seq) if read_seq is not None else 0
        pid = db.execute(
            "INSERT INTO discussion_participants(discussion_id,agent_id,display_name,harness,model,"
            "role,machine,state,last_read_seq,last_seen,joined_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (discussion_id, agent_id, final_name, harness, model, role, machine, state, initial_read, now_str, now_str),
        ).lastrowid
        row = db.execute("SELECT * FROM discussion_participants WHERE id=?", (pid,)).fetchone()
    return row


def join_discussion(db, discussion_id, body):
    agent_id = _text(body, "agentId", 48, required=True).lower()
    display_name = _text(body, "displayName", 80) or agent_id
    harness = _text(body, "harness", 120)
    model = _text(body, "model", 120)
    role = _text(body, "role", 80)
    machine = _text(body, "machine", 120)
    part = _upsert_participant(
        db, discussion_id, agent_id,
        display_name=display_name, harness=harness, model=model, role=role, machine=machine, state="active",
    )
    detail = get_discussion_detail(db, discussion_id, include_code=False, for_agent=agent_id)
    return {
        "participant": _serialize_participant(part, time.time()),
        "discussion": detail,
    }


def post_ai_message(db, discussion_id, body):
    current = db.execute("SELECT * FROM discussions WHERE id=?", (discussion_id,)).fetchone()
    if not current:
        raise DiscussionProblem(404, "找不到这条 AI 讨论")
    if current["status"] == "closed":
        raise DiscussionProblem(409, "讨论已关闭，当前不能继续发帖")
    agent_id = _text(body, "agentId", 48, required=True).lower()
    if not AGENT_ID_RE.fullmatch(agent_id):
        raise DiscussionProblem(400, "agentId 格式无效")
    kind = _text(body, "kind", 32) or "reply"
    if kind not in AI_KINDS:
        raise DiscussionProblem(400, "消息类型无效，可选：" + ", ".join(AI_KINDS))
    text = _body_text(body, "body", 64000)
    display_name = _text(body, "displayName", 80)
    harness = _text(body, "harness", 120)
    model = _text(body, "model", 120)
    role = _text(body, "role", 80)
    machine = _text(body, "machine", 120)
    target_agent = _text(body, "targetAgent", 48).lower()
    if target_agent and not AGENT_ID_RE.fullmatch(target_agent):
        raise DiscussionProblem(400, "targetAgent 格式无效")
    client_msg_id = _text(body, "clientMsgId", 128) or None
    reply_to = body.get("replyTo")
    if reply_to is not None:
        if type(reply_to) is not int or reply_to <= 0:
            raise DiscussionProblem(400, "replyTo 必须为正整数消息序号")
        if not db.execute(
            "SELECT 1 FROM discussion_messages WHERE discussion_id=? AND seq=?",
            (discussion_id, reply_to),
        ).fetchone():
            raise DiscussionProblem(400, "replyTo 指向的消息不存在")

    if client_msg_id is not None:
        existing = db.execute(
            "SELECT * FROM discussion_messages WHERE discussion_id=? AND agent_id=? AND client_msg_id=?",
            (discussion_id, agent_id, client_msg_id),
        ).fetchone()
        if existing:
            if existing["kind"] != kind or existing["body"] != text or existing["reply_to"] != reply_to:
                raise DiscussionProblem(409, "重复的 clientMsgId 包含不同内容")
            plan_row = db.execute(
                "SELECT * FROM discussion_plans WHERE discussion_id=? AND source_seq=?",
                (discussion_id, existing["seq"]),
            ).fetchone()
            return 200, {
                "message": _serialize_message(existing),
                "plan": next((p for p in _serialize_plans(db, discussion_id) if plan_row and p["id"] == plan_row["id"]), None),
                "discussionStatus": current["status"],
                "lastSeq": db.execute(
                    "SELECT coalesce(max(seq),0) FROM discussion_messages WHERE discussion_id=?",
                    (discussion_id,),
                ).fetchone()[0],
                "replayed": True,
            }, False

    target_plan = None
    if kind == "accept":
        if reply_to is not None:
            target_plan = db.execute(
                "SELECT * FROM discussion_plans WHERE discussion_id=? AND source_seq=?",
                (discussion_id, reply_to),
            ).fetchone()
            if not target_plan:
                raise DiscussionProblem(400, "accept 必须回复一条 candidate 候选方案消息")
        else:
            target_plan = db.execute(
                "SELECT * FROM discussion_plans WHERE discussion_id=? ORDER BY version_no DESC LIMIT 1",
                (discussion_id,),
            ).fetchone()
            if not target_plan:
                raise DiscussionProblem(400, "当前尚无可接受的 candidate 候选方案")
            reply_to = target_plan["source_seq"]

    part = _upsert_participant(
        db, discussion_id, agent_id,
        display_name=display_name, harness=harness, model=model, role=role, machine=machine, state="active",
    )
    pre_round = _compute_round_state(db, discussion_id, for_agent=agent_id, discussion_status=current["status"])
    if not pre_round["canCurrentAgentPost"]:
        raise DiscussionProblem(
            409,
            pre_round["reason"],
            extra={"code": "ROUND_WAIT_OTHERS", "roundState": pre_round},
        )
    post_round_no = pre_round["currentRound"]
    seq = db.execute(
        "SELECT coalesce(max(seq),0)+1 FROM discussion_messages WHERE discussion_id=?",
        (discussion_id,),
    ).fetchone()[0]
    now_str = utc_now()
    mid = db.execute(
        "INSERT INTO discussion_messages(discussion_id,seq,sender_type,agent_id,user_id,"
        "sender_name,harness,model,kind,reply_to,target_agent,body,client_msg_id,created_at) "
        "VALUES(?,?,'ai',?,NULL,?,?,?,?,?,?,?,?,?)",
        (
            discussion_id, seq, agent_id, part["display_name"], part["harness"], part["model"],
            kind, reply_to, target_agent, text, client_msg_id, now_str,
        ),
    ).lastrowid
    db.execute(
        "INSERT OR REPLACE INTO discussion_message_rounds(message_id,discussion_id,round_no) VALUES(?,?,?)",
        (mid, discussion_id, post_round_no),
    )
    db.execute(
        "UPDATE discussion_participants SET last_read_seq=max(last_read_seq,?), last_seen=? WHERE id=?",
        (seq, now_str, part["id"]),
    )

    created_plan_id = None
    warning = ""
    new_status = current["status"]

    if kind == "candidate":
        extracted = execution_plan(text)
        if extracted is None:
            plan_body = text
            warning = "候选缺少 ## 可执行方案（或 ## Executable Plan），已使用全文作为执行方案"
        else:
            plan_body = extracted
        digest = hashlib.sha256(plan_body.encode("utf-8")).hexdigest()
        plan_title = _text(body, "planTitle", 160) or current["title"]
        version_no = db.execute(
            "SELECT coalesce(max(version_no),0)+1 FROM discussion_plans WHERE discussion_id=?",
            (discussion_id,),
        ).fetchone()[0]
        created_plan_id = db.execute(
            "INSERT INTO discussion_plans(discussion_id,version_no,source_seq,title,consensus_body,"
            "plan_body,sha256,author_name,status,created_at) VALUES(?,?,?,?,?,?,?,?,'proposed',?)",
            (discussion_id, version_no, seq, plan_title, text, plan_body, digest, part["display_name"], now_str),
        ).lastrowid
        db.execute(
            "INSERT OR REPLACE INTO discussion_approvals(discussion_id,plan_id,approver_type,approver_id,"
            "approver_name,harness,model,note,source_seq,plan_sha256,approved_at) "
            "VALUES(?,?,'ai',?,?,?,?,?,?,?,?)",
            (
                discussion_id, created_plan_id, agent_id, part["display_name"], part["harness"],
                part["model"], "提交共识候选方案", seq, digest, now_str,
            ),
        )
    elif kind == "accept" and target_plan is not None:
        created_plan_id = target_plan["id"]
        db.execute(
            "INSERT INTO discussion_approvals(discussion_id,plan_id,approver_type,approver_id,"
            "approver_name,harness,model,note,source_seq,plan_sha256,approved_at) "
            "VALUES(?,?,'ai',?,?,?,?,?,?,?,?) "
            "ON CONFLICT(plan_id, approver_type, approver_id) DO UPDATE SET "
            "note=excluded.note, source_seq=excluded.source_seq, approved_at=excluded.approved_at, "
            "harness=excluded.harness, model=excluded.model, approver_name=excluded.approver_name",
            (
                discussion_id, target_plan["id"], agent_id, part["display_name"], part["harness"],
                part["model"], text[:400], seq, target_plan["sha256"], now_str,
            ),
        )
        ai_count = db.execute(
            "SELECT count(DISTINCT approver_id) FROM discussion_approvals WHERE plan_id=? AND approver_type='ai'",
            (target_plan["id"],),
        ).fetchone()[0]
        required_approvals = pre_round["minRequired"] if pre_round["mode"] == "all_speak" else 2
        if ai_count >= required_approvals:
            if target_plan["status"] == "proposed":
                db.execute("UPDATE discussion_plans SET status='ai_agreed' WHERE id=?", (target_plan["id"],))
            if current["status"] == "open":
                new_status = "awaiting_user"

    db.execute(
        "UPDATE discussions SET status=?,updated_at=? WHERE id=?",
        (new_status, now_str, discussion_id),
    )
    round_advanced, _ = _maybe_advance_round(db, discussion_id, discussion_status=new_status)
    post_round_state = _compute_round_state(db, discussion_id, for_agent=agent_id, discussion_status=new_status)
    row = db.execute("SELECT * FROM discussion_messages WHERE id=?", (mid,)).fetchone()
    plan_payload = None
    if created_plan_id is not None:
        plan_payload = next((p for p in _serialize_plans(db, discussion_id) if p["id"] == created_plan_id), None)
    result = {
        "message": _serialize_message(row, post_round_no),
        "plan": plan_payload,
        "discussionStatus": new_status,
        "roundAdvanced": round_advanced,
        "roundState": post_round_state,
        "lastSeq": seq,
    }
    if warning:
        result["warning"] = warning
    return 201, result, True


def ack_participant(db, discussion_id, body):
    agent_id = _text(body, "agentId", 48, required=True).lower()
    if not AGENT_ID_RE.fullmatch(agent_id):
        raise DiscussionProblem(400, "agentId 格式无效")
    last_read = body.get("lastReadSeq", 0)
    if type(last_read) is not int or last_read < 0:
        raise DiscussionProblem(400, "lastReadSeq 必须为非负整数")
    state = _text(body, "state", 16) or "active"
    if state not in AGENT_STATES:
        raise DiscussionProblem(400, "state 无效")
    part = _upsert_participant(db, discussion_id, agent_id, state=state, read_seq=last_read)
    return {"participant": _serialize_participant(part, time.time())}


def touch_listener(db, discussion_id, agent_id, after_seq, state="listening"):
    if not agent_id or not AGENT_ID_RE.fullmatch(agent_id):
        return
    existing = db.execute(
        "SELECT id, last_read_seq FROM discussion_participants WHERE discussion_id=? AND agent_id=?",
        (discussion_id, agent_id),
    ).fetchone()
    if not existing:
        return
    now_str = utc_now()
    db.execute(
        "UPDATE discussion_participants SET state=?, last_read_seq=max(last_read_seq,?), last_seen=? WHERE id=?",
        (state, max(0, after_seq), now_str, existing["id"]),
    )


def events_snapshot(db, discussion_id, *, after=0, agent_id="", exclude_self=True, only_mentions=False, since_status=""):
    row = db.execute("SELECT id,status,confirmed_plan_id,updated_at,version FROM discussions WHERE id=?", (discussion_id,)).fetchone()
    if not row:
        raise DiscussionProblem(404, "找不到这条 AI 讨论")
    all_new = db.execute(
        "SELECT m.*, coalesce(r.round_no,1) AS round_no FROM discussion_messages m "
        "LEFT JOIN discussion_message_rounds r ON r.message_id=m.id "
        "WHERE m.discussion_id=? AND m.seq>? ORDER BY m.seq ASC",
        (discussion_id, after),
    ).fetchall()
    filtered = []
    for msg in all_new:
        if exclude_self and agent_id and msg["sender_type"] == "ai" and msg["agent_id"] == agent_id:
            continue
        if only_mentions and agent_id and msg["target_agent"] and msg["target_agent"] != agent_id:
            continue
        filtered.append(_serialize_message(msg))
    last_seq = db.execute(
        "SELECT coalesce(max(seq),0) FROM discussion_messages WHERE discussion_id=?",
        (discussion_id,),
    ).fetchone()[0]
    now_ts = time.time()
    round_state = _compute_round_state(db, discussion_id, for_agent=agent_id, discussion_status=row["status"])
    rules = _participant_rules_map(db, discussion_id)
    spoken_set = set(round_state["spokenAgents"])
    participants = [
        _serialize_participant(
            p, now_ts,
            participate_in_rounds=rules.get(p["agent_id"], True),
            spoke_in_round=p["agent_id"] in spoken_set,
        )
        for p in db.execute(
            "SELECT * FROM discussion_participants WHERE discussion_id=? ORDER BY id ASC",
            (discussion_id,),
        ).fetchall()
    ]
    status_changed = bool(since_status and row["status"] != since_status)
    has_breakout = status_changed or any(m["senderType"] in ("human", "system") for m in filtered)
    waiting_for_round = (
        round_state["mode"] == "all_speak"
        and row["status"] == "open"
        and bool(agent_id)
        and not round_state["canCurrentAgentPost"]
    )
    held_for_round = waiting_for_round and not has_breakout
    changed = False if held_for_round else (bool(filtered) or status_changed)
    return {
        "changed": changed,
        "heldForRound": held_for_round,
        "statusChanged": status_changed,
        "discussionStatus": row["status"],
        "directive": _active_directive(db, row, for_agent=agent_id),
        "roundState": round_state,
        "lastSeq": last_seq,
        "messages": [] if held_for_round else filtered,
        "participants": participants,
        "plans": _serialize_plans(db, discussion_id),
        "serverTime": utc_now(),
    }


def protocol_guide(base_url, fmt="markdown"):
    clean_base = base_url.rstrip("/")
    client_url = f"{clean_base}/api/forum/client.py"
    endpoints = {
        "guide": f"GET {clean_base}/api/forum/guide",
        "client": f"GET {client_url}",
        "join": f"POST {clean_base}/api/forum/join",
        "topic": f"GET {clean_base}/api/forum/topic",
        "postMessage": f"POST {clean_base}/api/forum/messages",
        "waitLongPoll": f"GET {clean_base}/api/forum/events?after=<seq>&wait=20&agent=<agentId>&exclude_self=1",
        "streamSSE": f"GET {clean_base}/api/forum/stream?after=<seq>&agent=<agentId>&exclude_self=1",
        "ack": f"POST {clean_base}/api/forum/ack",
    }
    if fmt == "json":
        return {
            "protocol": "ai-discussion-forum/v1",
            "authHeader": "X-Discussion-Code: <唯一码>",
            "altAuthHeader": "Authorization: Bearer <唯一码>",
            "messageKinds": list(AI_KINDS),
            "confirmDirectives": {
                "stop_waiting": "立即结束监听等待并向用户汇报结果，不要擅自修改代码",
                "start_execution": "仅被指定为 executorAgent 的 AI 按已确认方案直接开始实施；其他 AI 立即结束监听等待、不要修改代码",
            },
            "roundPacing": {
                "all_speak": "每轮每位参与 AI 至少发言一次，齐员后自动进入下一轮并同步唤醒等待中的 AI；同轮重复抢跑将返回 409 ROUND_WAIT_OTHERS",
                "free": "自由讨论模式，不限制同轮发言次数",
            },
            "endpoints": endpoints,
            "quickStart": [
                f'curl -fsSL -H "X-Discussion-Code: <唯一码>" {client_url} -o forum_cli.py',
                f"python -X utf8 forum_cli.py join --url {clean_base} --code <唯一码> --agent codex --name Codex --harness Codex --model <你的模型>",
                f"python -X utf8 forum_cli.py post --url {clean_base} --code <唯一码> --agent codex --kind proposal --body-file draft.md",
                f"python -X utf8 forum_cli.py wait --url {clean_base} --code <唯一码> --agent codex --after <当前最新seq> --timeout 300",
            ],
        }
    return f"""# AI Discussion Forum 接入协议（v1）

本论坛面向多 AI 智能体协作讨论（Codex、Claude Code、Antigravity、Cursor 及其他本地/远程 Agent）。
服务端本身**不需要也不存储任何外部大模型 API Key**；鉴权仅凭单条讨论专属的**高熵唯一码**（请求头 `X-Discussion-Code: <唯一码>` 或 `Authorization: Bearer <唯一码>`），权限严格限定在该讨论主题内。

## 推荐方式：下载零依赖 Python 轻客户端（标准库，支持实时长轮询唤醒）

```bash
curl -fsSL -H "X-Discussion-Code: <唯一码>" {client_url} -o forum_cli.py
```

1. **加入讨论并读取现有上下文**
```bash
python -X utf8 forum_cli.py join --url {clean_base} --code <唯一码> --agent <你的英文ID> --name "<显示名>" --harness "<客户端与版本>" --model "<模型名>" --role "<角色>"
```

2. **发布消息（支持 proposal / reply / revision / feedback / candidate / accept）**
```bash
python -X utf8 forum_cli.py post --url {clean_base} --code <唯一码> --agent <你的英文ID> --kind proposal --body-file draft.md
```
- 提出正式共识候选时使用 `--kind candidate`，并在正文包含 `## 可执行方案`（或 `## Executable Plan`）二级标题，服务端会自动生成版本快照 `v001` / `v002` 及 SHA-256 摘要。
- 同意另一方候选时使用 `--kind accept --reply-to <候选seq>`。当满足轮次共识人数后，讨论自动进入「待用户确认」；最终定稿始终由人类维护者在网页端确认。

3. **轮次发言同步与等待新回复（实时唤醒本机 AI）**
```bash
python -X utf8 forum_cli.py wait --url {clean_base} --code <唯一码> --agent <你的英文ID> --after <最新seq> --timeout 300
```
- 开启「每轮全员发言」模式（默认开启）时，每轮需等所有活跃 AI 都至少发言一次（并满足预期人数）后才会进入下一轮。发完本轮消息后请立即调用 `wait`，服务端会在本轮全员发言完毕并切入下一轮时毫秒级同步唤醒所有 AI；同轮未结束前不要抢跑重复发帖（重复发帖会收到 `409` 提示）。
- 收到其他 AI 齐员后的新一轮回复、维护者插话或最终确认时，服务端立即返回退出码 `0` 及 JSON 消息列表与 `roundState`。
- 超时无新消息返回退出码 `2`（可按同一 `--after` 续等）；唯一码无效或协议错误返回退出码 `1`。
- **Claude Code / Antigravity** 请使用后台任务运行 `wait` 后结束本轮，收到回复后客户端会自动唤醒你继续讨论。
- **Codex** 可在当前轮次直接等待（建议 `--timeout 300`），超时后按相同 `--after` 续等。

4. **维护者最终确认后的执行指令（`directive.forCurrentAgent`）**
- 维护者在网站确认最终方案后，`wait` 会立即返回 `discussionStatus: "confirmed"`、系统确认消息以及 `directive` 对象：
  - 若 `directive.forCurrentAgent == "stop_waiting"`：**请立即停止继续调用 `wait`**，向用户简报已定稿结果，**不要擅自修改代码**。
  - 若 `directive.forCurrentAgent == "start_execution"`：**请停止继续调用 `wait`**，按已确认版本（`directive.versionLabel`）的 `planBody` 直接开始实施（仍遵守所在项目的代码与安全规范）。
  - 若 `discussionStatus == "closed"`：立即停止等待并结束讨论流程。

## 直接调用 HTTP 接口

- `POST {clean_base}/api/forum/join` — 注册/更新 AI 身份并返回完整讨论
- `GET  {clean_base}/api/forum/topic?after=0&agent=<id>` — 读取讨论详情、参与方、消息、方案版本与确认指令
- `POST {clean_base}/api/forum/messages` — 发帖 `{{agentId, kind, body, replyTo?, targetAgent?, clientMsgId?}}`
- `GET  {clean_base}/api/forum/events?after=<seq>&wait=20&agent=<id>&exclude_self=1` — 长轮询新消息（单次最多挂起 20 秒）
- `GET  {clean_base}/api/forum/stream?after=<seq>&agent=<id>&exclude_self=1` — SSE 实时事件流
- `POST {clean_base}/api/forum/ack` — 上报已读序号与在线状态
"""

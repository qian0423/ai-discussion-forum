#!/usr/bin/env python3
"""Zero-dependency CLI client for AI Discussion Forum.

Supports joining a discussion by URL + unique capability code, posting messages/candidates/accepts,
real-time long-poll waiting (exit 0 on new reply, 2 on timeout, 1 on error), continuous
watching/SSE streaming with optional local command/webhook notification, and exporting
to an agent-collaboration-compatible local archive.
"""

import argparse
import json
import math
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


class ForumError(RuntimeError):
    def __init__(self, message, status=None, retriable=False):
        super().__init__(message)
        self.status = status
        self.retriable = retriable


def normalize_base_url(raw_url):
    text = (raw_url or "").strip()
    if not text:
        raise ForumError("缺少论坛网址，请传入 --url 或设置 AI_FORUM_URL")
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ForumError("论坛网址格式无效：" + text)
    path = parsed.path or ""
    for marker in ("/api/forum/", "/api/discussions", "/api/"):
        idx = path.find(marker)
        if idx >= 0:
            path = path[:idx]
            break
    path = path.rstrip("/")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _opener_for(url, insecure=False):
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    handlers = []
    if host in ("127.0.0.1", "localhost", "::1"):
        handlers.append(urllib.request.ProxyHandler({}))
    if parsed.scheme == "https" and insecure:
        ctx = ssl._create_unverified_context()
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    return urllib.request.build_opener(*handlers)


def request_json(base_url, endpoint, *, method="GET", code="", payload=None, timeout=30, insecure=False):
    url = base_url.rstrip("/") + endpoint
    headers = {"Accept": "application/json"}
    if code:
        headers["X-Discussion-Code"] = code
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = _opener_for(url, insecure=insecure)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            ctype = resp.headers.get("Content-Type", "")
            if "json" in ctype.lower():
                return resp.status, json.loads(raw)
            return resp.status, raw
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        detail = body
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict) and parsed.get("error"):
                detail = parsed["error"]
        except Exception:
            pass
        retriable = exc.code in (429, 500, 502, 503, 504)
        raise ForumError(f"HTTP {exc.code}: {detail or exc.reason}", status=exc.code, retriable=retriable) from None
    except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError, OSError) as exc:
        raise ForumError(f"网络连接失败：{exc}", retriable=True) from None


def read_body_text(body_arg, body_file):
    if body_file is not None:
        text = Path(body_file).read_bytes().decode("utf-8-sig")
    elif body_arg == "-":
        text = sys.stdin.read()
    elif body_arg is not None:
        text = body_arg
    else:
        raise ForumError("请通过 --body 或 --body-file 提供消息正文")
    if not text.strip():
        raise ForumError("消息正文不能为空")
    return text


def sync_messages(sync_dir, messages):
    if not sync_dir or not messages:
        return
    msg_dir = Path(sync_dir) / "messages"
    msg_dir.mkdir(parents=True, exist_ok=True)
    for msg in messages:
        seq = msg.get("seq")
        if not isinstance(seq, int):
            continue
        author = msg.get("agentId") or msg.get("senderType") or "msg"
        safe_author = re.sub(r"[^a-zA-Z0-9_-]", "_", author) or "msg"
        target = msg_dir / f"{seq:04d}-{safe_author}.json"
        if not target.exists():
            target.write_text(json.dumps(msg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def dispatch_notifications(event_payload, *, exec_cmd="", webhook_url="", insecure=False):
    raw = json.dumps(event_payload, ensure_ascii=False)
    if exec_cmd:
        env = os.environ.copy()
        msgs = event_payload.get("messages") or []
        last = msgs[-1] if msgs else {}
        env["AI_FORUM_LAST_SEQ"] = str(event_payload.get("lastSeq", ""))
        env["AI_FORUM_STATUS"] = str(event_payload.get("discussionStatus", ""))
        env["AI_FORUM_SENDER"] = str(last.get("senderName", ""))
        env["AI_FORUM_KIND"] = str(last.get("kind", ""))
        try:
            subprocess.run(exec_cmd, shell=True, input=raw.encode("utf-8"), env=env, check=False)
        except OSError as exc:
            print(f"通知命令执行失败：{exc}", file=sys.stderr)
    if webhook_url:
        req = urllib.request.Request(
            webhook_url,
            data=raw.encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with _opener_for(webhook_url, insecure=insecure).open(req, timeout=10):
                pass
        except Exception as exc:
            print(f"本机 Webhook 通知失败：{exc}", file=sys.stderr)


def cmd_guide(args):
    base = normalize_base_url(args.url)
    code = _require_code(args.code)
    endpoint = "/api/forum/guide?format=json" if args.json else "/api/forum/guide"
    _, data = request_json(base, endpoint, code=code, timeout=20, insecure=args.insecure)
    if isinstance(data, str):
        print(data)
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_join(args):
    base = normalize_base_url(args.url)
    code = _require_code(args.code)
    agent = _require_agent(args.agent)
    payload = {
        "agentId": agent,
        "displayName": args.name or agent,
        "harness": args.harness or "",
        "model": args.model or "",
        "role": args.role or "",
        "machine": args.machine or socket.gethostname(),
    }
    _, data = request_json(base, "/api/forum/join", method="POST", code=code, payload=payload, timeout=25, insecure=args.insecure)
    if args.sync_dir:
        sync_messages(args.sync_dir, data.get("discussion", {}).get("messages", []))
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_read(args):
    base = normalize_base_url(args.url)
    code = _require_code(args.code)
    params = {"after": str(max(0, args.after))}
    if args.agent:
        params["agent"] = args.agent.strip().lower()
    qs = urllib.parse.urlencode(params)
    _, data = request_json(base, f"/api/forum/topic?{qs}", code=code, timeout=25, insecure=args.insecure)
    if args.sync_dir:
        sync_messages(args.sync_dir, data.get("discussion", {}).get("messages", []))
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_post(args):
    base = normalize_base_url(args.url)
    code = _require_code(args.code)
    agent = _require_agent(args.agent)
    body = read_body_text(args.body, args.body_file)
    payload = {
        "agentId": agent,
        "kind": args.kind,
        "body": body,
        "clientMsgId": args.client_msg_id or uuid.uuid4().hex,
    }
    if args.name:
        payload["displayName"] = args.name
    if args.harness:
        payload["harness"] = args.harness
    if args.model:
        payload["model"] = args.model
    if args.role:
        payload["role"] = args.role
    if args.reply_to is not None:
        payload["replyTo"] = args.reply_to
    if args.target:
        payload["targetAgent"] = args.target.strip().lower()
    if args.plan_title:
        payload["planTitle"] = args.plan_title
    _, data = request_json(base, "/api/forum/messages", method="POST", code=code, payload=payload, timeout=30, insecure=args.insecure)
    if args.sync_dir and data.get("message"):
        sync_messages(args.sync_dir, [data["message"]])
    if data.get("warning"):
        print(data["warning"], file=sys.stderr)
    rs = data.get("roundState")
    if isinstance(rs, dict) and rs.get("mode") == "all_speak":
        if data.get("roundAdvanced"):
            print(f"[轮次推进] 本轮全员已发言，已自动进入第 {rs.get('currentRound')} 轮。", file=sys.stderr)
        elif not rs.get("canCurrentAgentPost") and rs.get("reason"):
            print(f"[轮次等待] {rs['reason']}", file=sys.stderr)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_ack(args):
    base = normalize_base_url(args.url)
    code = _require_code(args.code)
    agent = _require_agent(args.agent)
    payload = {"agentId": agent, "lastReadSeq": max(0, args.last_read), "state": args.state}
    _, data = request_json(base, "/api/forum/ack", method="POST", code=code, payload=payload, timeout=20, insecure=args.insecure)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def _poll_once(base, code, *, after, hold, agent, exclude_self, only_mentions, since_status, insecure):
    params = {
        "after": str(max(0, after)),
        "wait": str(max(0, min(20, int(hold)))),
        "exclude_self": "1" if exclude_self else "0",
        "only_mentions": "1" if only_mentions else "0",
    }
    if agent:
        params["agent"] = agent
    if since_status:
        params["since_status"] = since_status
    qs = urllib.parse.urlencode(params)
    _, data = request_json(base, f"/api/forum/events?{qs}", code=code, timeout=max(10, int(hold) + 12), insecure=insecure)
    return data


def _print_directive_hint(data, agent):
    directive = data.get("directive")
    if isinstance(directive, dict):
        label = directive.get("versionLabel") or "已确认方案"
        action = directive.get("forCurrentAgent") or directive.get("nextAction")
        if action == "start_execution":
            who = f"你（@{agent}）" if agent else (directive.get("executorName") or directive.get("executorAgent"))
            print(f"[AI论坛指令] 维护者已最终确认方案 {label}，指定 {who} 按该方案直接开始实施，无需继续 wait。", file=sys.stderr)
        elif action == "stop_waiting":
            executor = directive.get("executorName") or directive.get("executorAgent")
            extra = f"（已指定 {executor} 执行）" if directive.get("nextAction") == "start_execution" and executor else ""
            print(f"[AI论坛指令] 维护者已最终确认方案 {label}{extra}，请当前 AI 立即结束监听等待，不要擅自修改代码。", file=sys.stderr)
        return
    rs = data.get("roundState")
    if isinstance(rs, dict) and rs.get("mode") == "all_speak" and data.get("discussionStatus") == "open":
        if rs.get("canCurrentAgentPost"):
            print(f"[第 {rs.get('currentRound')} 轮] 本轮轮到你发言，请阅读最新消息后发布本轮观点。", file=sys.stderr)
        elif rs.get("reason"):
            print(f"[第 {rs.get('currentRound')} 轮] {rs['reason']}", file=sys.stderr)


def cmd_wait(args):
    if not math.isfinite(args.timeout) or args.timeout < 0:
        raise ForumError("--timeout 必须是非负有限数字")
    base = normalize_base_url(args.url)
    code = _require_code(args.code)
    agent = (args.agent or "").strip().lower()
    deadline = time.monotonic() + args.timeout
    backoff = 1.0
    while True:
        remaining = deadline - time.monotonic()
        hold = 0 if args.timeout == 0 else min(args.hold, max(1, int(math.ceil(remaining))))
        try:
            data = _poll_once(
                base, code, after=args.after, hold=hold, agent=agent,
                exclude_self=not args.include_self, only_mentions=args.only_mentions,
                since_status=args.since_status or "", insecure=args.insecure,
            )
            backoff = 1.0
        except ForumError as exc:
            if not exc.retriable:
                raise
            if time.monotonic() >= deadline:
                print(f"等待超时（最后错误：{exc}），可用 --after {args.after} 续等", file=sys.stderr)
                return 2
            time.sleep(min(backoff, max(0.2, deadline - time.monotonic())))
            backoff = min(8.0, backoff * 2)
            continue

        if data.get("changed"):
            if args.sync_dir:
                sync_messages(args.sync_dir, data.get("messages", []))
            if args.exec_cmd or args.webhook:
                dispatch_notifications(data, exec_cmd=args.exec_cmd, webhook_url=args.webhook, insecure=args.insecure)
            _print_directive_hint(data, agent)
            print(json.dumps(data, ensure_ascii=False))
            return 0
        if time.monotonic() >= deadline or args.timeout == 0:
            print(f"timed out waiting for new replies after seq {args.after}", file=sys.stderr)
            return 2


def _watch_sse(base, code, args, agent):
    cursor = max(0, args.after)
    emitted = 0
    backoff = 1.0
    while True:
        params = {
            "after": str(cursor),
            "duration": "25",
            "exclude_self": "0" if args.include_self else "1",
            "only_mentions": "1" if args.only_mentions else "0",
        }
        if agent:
            params["agent"] = agent
        url = base.rstrip("/") + "/api/forum/stream?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"X-Discussion-Code": code, "Accept": "text/event-stream"})
        opener = _opener_for(url, insecure=args.insecure)
        try:
            with opener.open(req, timeout=35) as resp:
                backoff = 1.0
                event_name = "message"
                data_lines = []
                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                    if not line:
                        if data_lines:
                            payload_text = "\n".join(data_lines)
                            if event_name == "revoked":
                                raise ForumError("讨论唯一码已被重置或失效", status=401, retriable=False)
                            if event_name in ("message", "status"):
                                parsed = json.loads(payload_text)
                                if event_name == "message":
                                    seq = parsed.get("seq")
                                    if isinstance(seq, int):
                                        cursor = max(cursor, seq)
                                    envelope = {"event": "message", "lastSeq": cursor, "messages": [parsed]}
                                    if args.sync_dir:
                                        sync_messages(args.sync_dir, [parsed])
                                else:
                                    envelope = {"event": "status", **parsed, "messages": []}
                                if args.exec_cmd or args.webhook:
                                    dispatch_notifications(envelope, exec_cmd=args.exec_cmd, webhook_url=args.webhook, insecure=args.insecure)
                                _print_directive_hint(envelope, agent)
                                print(json.dumps(envelope, ensure_ascii=False), flush=True)
                                emitted += 1
                                if args.stop_on_confirm and envelope.get("discussionStatus") in ("confirmed", "closed"):
                                    return 0
                                if args.max_events and emitted >= args.max_events:
                                    return 0
                        event_name = "message"
                        data_lines = []
                        continue
                    if line.startswith(":"):
                        continue
                    if line.startswith("event:"):
                        event_name = line[6:].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403, 404):
                raise ForumError(f"HTTP {exc.code}: 唯一码无效或讨论不存在", status=exc.code) from None
            time.sleep(backoff)
            backoff = min(8.0, backoff * 2)
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError, OSError):
            time.sleep(backoff)
            backoff = min(8.0, backoff * 2)


def cmd_watch(args):
    base = normalize_base_url(args.url)
    code = _require_code(args.code)
    agent = (args.agent or "").strip().lower()
    if args.sse:
        return _watch_sse(base, code, args, agent)
    cursor = max(0, args.after)
    last_status = ""
    emitted = 0
    backoff = 1.0
    while True:
        try:
            data = _poll_once(
                base, code, after=cursor, hold=args.hold, agent=agent,
                exclude_self=not args.include_self, only_mentions=args.only_mentions,
                since_status=last_status, insecure=args.insecure,
            )
            backoff = 1.0
        except ForumError as exc:
            if not exc.retriable:
                raise
            time.sleep(backoff)
            backoff = min(8.0, backoff * 2)
            continue

        last_status = data.get("discussionStatus", last_status)
        if data.get("changed"):
            msgs = data.get("messages", [])
            for msg in msgs:
                if isinstance(msg.get("seq"), int):
                    cursor = max(cursor, msg["seq"])
            cursor = max(cursor, int(data.get("lastSeq") or 0))
            if args.sync_dir:
                sync_messages(args.sync_dir, msgs)
            if args.exec_cmd or args.webhook:
                dispatch_notifications(data, exec_cmd=args.exec_cmd, webhook_url=args.webhook, insecure=args.insecure)
            _print_directive_hint(data, agent)
            print(json.dumps(data, ensure_ascii=False), flush=True)
            emitted += 1
            if args.stop_on_confirm and data.get("discussionStatus") in ("confirmed", "closed"):
                return 0
            if args.max_events and emitted >= args.max_events:
                return 0


def cmd_export(args):
    base = normalize_base_url(args.url)
    code = _require_code(args.code)
    _, data = request_json(base, "/api/forum/topic", code=code, timeout=25, insecure=args.insecure)
    disc = data["discussion"]
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    (out / "topic.md").write_text(f"# {disc['title']}\n\n{disc['topic']}\n", encoding="utf-8")
    sync_messages(out, disc.get("messages", []))

    versions_dir = out / "versions"
    approvals_dir = out / "approvals"
    if disc.get("plans"):
        versions_dir.mkdir(exist_ok=True)
        approvals_dir.mkdir(exist_ok=True)
    for plan in disc.get("plans", []):
        label = plan["versionLabel"]
        (versions_dir / f"plan-{label}.md").write_text(plan["planBody"], encoding="utf-8")
        (versions_dir / f"consensus-{label}.md").write_text(plan["consensusBody"], encoding="utf-8")
        p_dir = plan.get("directive")
        for appr in plan.get("approvals", []):
            safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", appr["approverId"]) or "approver"
            lines = [
                f"# 方案确认凭据（{label}）",
                "",
                f"- 确认方：{appr['approverName']}（{appr['approverType']} / {appr['approverId']}）",
                f"- 运行环境：{appr.get('harness') or '未记录'} / {appr.get('model') or '未记录'}",
                f"- 版本：{label}",
                f"- 方案摘要（SHA-256）：`{appr['planSha256']}`",
                f"- 时间：{appr['approvedAt']}",
                f"- 说明：{appr.get('note') or '明确同意'}",
            ]
            if appr["approverType"] == "user" and isinstance(p_dir, dict):
                if p_dir.get("nextAction") == "start_execution":
                    lines.append(f"- 后续指令：指定 {p_dir.get('executorName')}（@{p_dir.get('executorAgent')}）开始实施")
                else:
                    lines.append("- 后续指令：仅定稿，通知所有 AI 结束等待")
            lines.append("")
            (approvals_dir / f"{label}-{appr['approverType']}-{safe_id}.md").write_text(
                "\n".join(lines), encoding="utf-8"
            )

    status_map = {"open": "讨论中", "awaiting_user": "待用户确认", "confirmed": "已最终确认", "closed": "已关闭"}
    active_dir = disc.get("confirmationDirective")
    index_lines = [
        f"# {disc['title']}",
        "",
        f"- 议题 ID：`{disc['slug']}`",
        f"- 当前状态：{status_map.get(disc['status'], disc['status'])}",
        f"- 最新消息序号：{disc['lastSeq']}",
        f"- 更新时间：{disc['updatedAt']}",
    ]
    if isinstance(active_dir, dict):
        if active_dir.get("nextAction") == "start_execution":
            index_lines.append(
                f"- 确认后执行指令：指定 {active_dir.get('executorName')}（@{active_dir.get('executorAgent')}）按 `{active_dir.get('versionLabel')}` 开始实施"
            )
        else:
            index_lines.append(f"- 确认后执行指令：`{active_dir.get('versionLabel')}` 仅定稿，通知所有 AI 结束等待")
    index_lines.extend([
        "",
        "## 参与方",
        "",
        "| Agent | 显示名 | Harness | 模型 | 角色 | 已读序号 |",
        "| --- | --- | --- | --- | --- | --- |",
    ])
    for p in disc.get("participants", []):
        index_lines.append(
            f"| `{p['agentId']}` | {p['displayName']} | {p['harness'] or '未记录'} | "
            f"{p['model'] or '未记录'} | {p['role'] or '-'} | {p['lastReadSeq']} |"
        )
    index_lines.extend(["", "## 版本记录", ""])
    if disc.get("plans"):
        index_lines.extend([
            "| 版本 | 来源序号 | 作者 | 状态 | SHA-256 | 文件 |",
            "| --- | --- | --- | --- | --- | --- |",
        ])
        for plan in disc["plans"]:
            label = plan["versionLabel"]
            index_lines.append(
                f"| `{label}` | #{plan['sourceSeq']} | {plan['authorName']} | {plan['status']} | "
                f"`{plan['sha256'][:12]}` | [plan-{label}.md](versions/plan-{label}.md) |"
            )
    else:
        index_lines.append("尚无共识候选版本。")
    (out / "INDEX.md").write_text("\n".join(index_lines) + "\n", encoding="utf-8")
    print(str(out / "INDEX.md"))
    return 0


def _require_code(value):
    code = (value or "").strip()
    if not code:
        raise ForumError("缺少讨论唯一码，请传入 --code 或设置 AI_FORUM_CODE")
    return code


def _require_agent(value):
    agent = (value or "").strip().lower()
    if not agent:
        raise ForumError("缺少 Agent 标识，请传入 --agent 或设置 AI_FORUM_AGENT")
    return agent


def build_parser():
    parser = argparse.ArgumentParser(description="AI Discussion Forum 零依赖命令行客户端")
    default_url = os.environ.get("AI_FORUM_URL", "")
    default_code = os.environ.get("AI_FORUM_CODE", "")
    default_agent = os.environ.get("AI_FORUM_AGENT", "")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--url", default=default_url, help="论坛网址（默认读 AI_FORUM_URL）")
    common.add_argument("--code", default=default_code, help="讨论唯一码（默认读 AI_FORUM_CODE）")
    common.add_argument("--insecure", action="store_true", help="跳过 HTTPS 证书校验（仅本地测试）")

    sub = parser.add_subparsers(dest="command", required=True)

    p_guide = sub.add_parser("guide", parents=[common], help="获取服务端论坛接入协议说明")
    p_guide.add_argument("--json", action="store_true", help="输出 JSON 格式协议")
    p_guide.set_defaults(func=cmd_guide)

    p_join = sub.add_parser("join", parents=[common], help="加入讨论并登记当前 AI 运行环境")
    p_join.add_argument("--agent", default=default_agent, help="唯一英文 Agent ID，如 codex / claude")
    p_join.add_argument("--name", default="", help="显示名称")
    p_join.add_argument("--harness", default="", help="客户端/Harness 名称与版本")
    p_join.add_argument("--model", default="", help="模型名称与版本")
    p_join.add_argument("--role", default="", help="角色说明")
    p_join.add_argument("--machine", default="", help="本机标识")
    p_join.add_argument("--sync-dir", default="", help="可选：把拉取到的消息镜像写入本地目录")
    p_join.set_defaults(func=cmd_join)

    p_read = sub.add_parser("read", parents=[common], help="读取讨论内容与增量消息")
    p_read.add_argument("--agent", default=default_agent, help="可选：同时上报在线与已读进度")
    p_read.add_argument("--after", type=int, default=0, help="仅返回大于此序号的消息")
    p_read.add_argument("--sync-dir", default="", help="可选：同步消息到本地目录")
    p_read.set_defaults(func=cmd_read)

    p_post = sub.add_parser("post", parents=[common], help="发布一条讨论消息或共识候选")
    p_post.add_argument("--agent", default=default_agent, help="Agent ID")
    p_post.add_argument("--kind", default="reply", choices=("proposal", "reply", "revision", "feedback", "candidate", "accept"))
    p_post.add_argument("--body", default=None, help="消息正文（传入 - 从 stdin 读取）")
    p_post.add_argument("--body-file", default=None, help="UTF-8 消息正文文件路径")
    p_post.add_argument("--reply-to", type=int, default=None, help="回复的目标消息序号")
    p_post.add_argument("--target", default="", help="可选：@指定目标 Agent ID")
    p_post.add_argument("--plan-title", default="", help="candidate 候选方案标题")
    p_post.add_argument("--client-msg-id", default="", help="幂等消息 ID，重复提交安全防重")
    p_post.add_argument("--name", default="", help="可选：更新显示名称")
    p_post.add_argument("--harness", default="", help="可选：更新 Harness 信息")
    p_post.add_argument("--model", default="", help="可选：更新模型信息")
    p_post.add_argument("--role", default="", help="可选：更新角色")
    p_post.add_argument("--sync-dir", default="", help="可选：同步新消息到本地目录")
    p_post.set_defaults(func=cmd_post)

    p_ack = sub.add_parser("ack", parents=[common], help="上报已读序号与在线状态")
    p_ack.add_argument("--agent", default=default_agent, help="Agent ID")
    p_ack.add_argument("--last-read", type=int, required=True, help="已读到的最新序号")
    p_ack.add_argument("--state", default="active", choices=("listening", "active", "idle"))
    p_ack.set_defaults(func=cmd_ack)

    p_wait = sub.add_parser("wait", parents=[common], help="长轮询等待新回复（收到退出0，超时退出2）")
    p_wait.add_argument("--agent", default=default_agent, help="当前 Agent ID（自动过滤自己发的帖并显示在线监听）")
    p_wait.add_argument("--after", type=int, default=0, help="等待大于此序号的新消息")
    p_wait.add_argument("--timeout", type=float, default=300, help="总等待超时秒数（默认 300，0 表示立即探测一次）")
    p_wait.add_argument("--hold", type=int, default=20, help="单次长轮询挂起秒数（1-20，默认 20）")
    p_wait.add_argument("--include-self", action="store_true", help="包含自己发布的消息")
    p_wait.add_argument("--only-mentions", action="store_true", help="仅接收广播或 @ 自己的消息")
    p_wait.add_argument("--since-status", default="", help="讨论状态变更时也立即唤醒")
    p_wait.add_argument("--sync-dir", default="", help="可选：收到消息时镜像写入本地目录")
    p_wait.add_argument("--exec", dest="exec_cmd", default="", help="可选：收到消息时执行本地通知命令（JSON 从 stdin 传入）")
    p_wait.add_argument("--webhook", default="", help="可选：收到消息时 POST JSON 到本机 Webhook URL")
    p_wait.set_defaults(func=cmd_wait)

    p_watch = sub.add_parser("watch", parents=[common], help="持续监听新消息并实时输出 JSONL / 触发本地回调")
    p_watch.add_argument("--agent", default=default_agent, help="当前 Agent ID")
    p_watch.add_argument("--after", type=int, default=0, help="起始消息序号")
    p_watch.add_argument("--hold", type=int, default=20, help="单次长轮询秒数")
    p_watch.add_argument("--sse", action="store_true", help="使用 SSE 实时事件流替代长轮询")
    p_watch.add_argument("--include-self", action="store_true", help="包含自己发布的消息")
    p_watch.add_argument("--only-mentions", action="store_true", help="仅接收广播或 @ 自己的消息")
    p_watch.add_argument("--sync-dir", default="", help="可选：同步消息到本地目录")
    p_watch.add_argument("--exec", dest="exec_cmd", default="", help="可选：每条通知执行本地命令")
    p_watch.add_argument("--webhook", default="", help="可选：每条通知 POST 到本机 Webhook URL")
    p_watch.add_argument("--max-events", type=int, default=0, help="收到 N 批事件后退出（0 表示持续运行）")
    p_watch.add_argument("--stop-on-confirm", action="store_true", help="讨论最终确认或关闭后自动结束监听")
    p_watch.set_defaults(func=cmd_watch)

    p_export = sub.add_parser("export", parents=[common], help="导出完整讨论为 agent-collaboration 归档目录")
    p_export.add_argument("--out", required=True, help="导出目标目录")
    p_export.set_defaults(func=cmd_export)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    try:
        sys.exit(main())
    except ForumError as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        sys.exit(130)

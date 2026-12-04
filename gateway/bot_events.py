"""Unified Bot messages and events (docs/bot-design.md section 6).

Pure functions only: they turn Chat rows, Chat job events, HAPI records and HAPI
permission requests into one message/part shape, so the Bot page renders every
thread the same way. Nothing here touches the database or the network.

Message: {"id", "role": "user|assistant|system", "created_at": ms, "parts": [...]}
Parts:   text, reasoning, tool, approval, attachment, citation, changes, notice
"""
import json
import re

THREAD_STATES = ("idle", "running", "waiting", "error")

# Agent bookkeeping that says nothing a reader needs (same list as agents.html).
QUIET_EVENTS = {
    "ready", "turn_duration", "thread_goal_cleared", "thread_goal_updated", "token_count",
    "token_usage_record", "task_started", "task_complete", "thread_settings_applied", "turn_context",
    "turn_diff", "item_started", "item_completed", "session_meta", "world_state", "configuration_update",
}
QUIET_SYSTEM_SUBTYPES = {"turn_duration", "init", "status", "stop_hook_summary", "hook_started",
                         "hook_response", "local_command"}

_IMAGE_MD = re.compile(r"!\[([^\]]*)\]\((/api/uploads/\d+/[^)\s]+)\)")
_FILE_MD = re.compile(r"(?<!!)\[([^\]]+)\]\((/api/uploads/\d+/[^)\s]+)\)")
TOOL_OUTPUT_LIMIT = 20_000


def ms(value):
    """Seconds or milliseconds to milliseconds."""
    try:
        value = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return value * 1000 if 0 < value < 100_000_000_000 else value


def clip(value, limit=TOOL_OUTPUT_LIMIT):
    if value is None:
        return None
    if not isinstance(value, str):
        try:
            value = json.dumps(value, ensure_ascii=False, indent=1)
        except (TypeError, ValueError):
            value = str(value)
    return value if len(value) <= limit else value[:limit] + "\n…（已截断）"


# ---------------------------------------------------------------- Chat (c_)

def chat_state(status, job_state=None):
    """Conversation status / job state to the four thread states."""
    if job_state in {"queued", "running"}:
        return "waiting" if status == "waiting" else "running"
    return {"running": "running", "queued": "running", "waiting": "waiting", "failed": "error"}.get(status or "", "idle")


def chat_text_parts(text):
    """Split stored Chat markdown into text and attachment parts."""
    text = str(text or "")
    attachments = [{"type": "attachment", "name": name or url.rsplit("/", 1)[-1], "url": url, "kind": "image"}
                   for name, url in _IMAGE_MD.findall(text)]
    attachments += [{"type": "attachment", "name": name, "url": url, "kind": "file"}
                    for name, url in _FILE_MD.findall(text)]
    body = _FILE_MD.sub("", _IMAGE_MD.sub("", text)).strip()
    return ([{"type": "text", "text": body}] if body else []) + attachments


def plain_preview(text, limit=160):
    """One line of readable text from stored markdown, for list previews."""
    text = _FILE_MD.sub(r"\1", _IMAGE_MD.sub("[图片]", str(text or "")))
    text = re.sub(r"```.*?(```|$)", " ", text, flags=re.S)
    text = re.sub(r"[*_`#>]+|^\s*(?:\d+\.|[-+])\s+", "", text, flags=re.M)
    return re.sub(r"\s+", " ", text).strip()[:limit]


def chat_message(row):
    """A `messages` row (id, role, content, created_at) to a unified message."""
    role = {"ai": "assistant", "assistant": "assistant", "user": "user"}.get(row["role"], "system")
    parts = chat_text_parts(row["content"]) if role == "user" else (
        [{"type": "text", "text": str(row["content"] or "")}] if row["content"] else [])
    return {"id": f"m{row['id']}", "role": role, "created_at": ms(row["created_at"]), "parts": parts}


def job_message_id(job_id):
    return f"job_{job_id}"


def chat_job_event(job_id, event):
    """One stored job event to zero or more unified events."""
    kind = event.get("type")
    message_id = job_message_id(job_id)
    if kind == "job.state":
        state = event.get("state")
        out = [{"type": "thread.state", "state": {"queued": "running", "running": "running", "completed": "idle",
                                                  "failed": "error", "cancelled": "idle"}.get(state, "idle"),
                "detail": str(event.get("message") or ""), "job_state": state}]
        if state == "queued":
            out.append({"type": "message.start", "message_id": message_id, "role": "assistant"})
        return out
    if kind == "delta":
        return [{"type": "part.delta", "message_id": message_id, "index": 0, "part_type": "text",
                 "text": str(event.get("content") or "")}]
    if kind == "replace":
        return [{"type": "part.replace", "message_id": message_id, "index": 0,
                 "part": {"type": "text", "text": str(event.get("content") or "")}}]
    if kind == "status":
        message = str(event.get("message") or "")
        waiting = re.search(r"确认|批准|等待|approval|waiting", message, re.I) and not re.search(r"排队", message)
        return [{"type": "thread.state", "state": "waiting" if waiting else "running", "detail": message}]
    # A job that ends normally writes only "done" / "error" (no terminal job.state), so they carry the state too.
    if kind == "done":
        return [{"type": "message.done", "message_id": message_id}, {"type": "thread.state", "state": "idle", "detail": ""}]
    if kind == "error":
        return [{"type": "error", "message_id": message_id, "message": str(event.get("message") or "任务失败")},
                {"type": "thread.state", "state": "error", "detail": str(event.get("message") or "")}]
    return []


# ---------------------------------------------------------------- Harness (h_)

def hapi_blocks(record):
    """HAPI's wire forms to Claude-style blocks (same rules as agents.html contentBlocks)."""
    value = record.get("content", record) if isinstance(record, dict) else record
    if isinstance(value, dict) and "role" in value and "content" in value:
        value = value["content"]
    if isinstance(value, str):
        return [{"type": "text", "text": value}]
    if not value:
        return []
    if isinstance(value, list):
        return value
    if not isinstance(value, dict):
        return [{"type": "unknown", "data": value}]
    if value.get("type") == "output":
        data = value.get("data") or {}
        if data.get("isMeta") or data.get("isCompactSummary"):
            return []
        if data.get("type") in {"assistant", "user"}:
            content = (data.get("message") or {}).get("content")
            return content if isinstance(content, list) else [{"type": "text", "text": content or ""}]
        if data.get("type") == "summary":
            return [{"type": "summary", "text": data.get("summary")}]
        return [] if quiet(data) else [{"type": "event", "data": data}]
    if isinstance(value.get("data"), dict):
        d = value["data"]
        kind = d.get("type")
        if kind == "message":
            return [{"type": "text", "text": d.get("message")}]
        if kind == "reasoning":
            return [{"type": "thinking", "thinking": d.get("message") if d.get("message") is not None else d.get("text")}]
        if kind == "tool-call":
            return [{"type": "tool_use", "id": d.get("callId"), "name": d.get("name"), "input": d.get("input")}]
        if kind == "tool-call-result":
            output = d.get("output")
            failed = bool(d.get("is_error")) or (isinstance(output, dict) and (output.get("exit_code") or 0) > 0)
            return [{"type": "tool_result", "tool_use_id": d.get("callId"), "content": output, "is_error": failed}]
        if kind in {"plan", "plan_update"}:
            return [{"type": "plan", "entries": d.get("entries") or d.get("plan") or d.get("items") or d.get("steps") or d}]
        if kind == "error":
            return [{"type": "error", "text": d.get("message")}]
        # ACP Harnesses (Antigravity, DSH): HAPI's AgentMessage inside the same envelope.
        if kind == "text":
            return [{"type": "text", "text": d.get("text")}]
        if kind == "tool_call":
            return [{"type": "tool_use", "id": d.get("id"), "name": d.get("title") or d.get("name"), "input": d.get("input"),
                     "status": d.get("status")}]
        if kind == "tool_result":
            return [{"type": "tool_result", "tool_use_id": d.get("id"), "content": d.get("output"), "is_error": d.get("status") == "failed"}]
        if kind == "generated_image":
            return [{"type": "event", "data": {"type": "生成了图片", "file": d.get("fileName")}}]
        if kind in {"usage", "turn_complete", "round_summary"}:
            return []
        return [] if quiet(d) else [{"type": "event", "data": d}]
    if value.get("type") == "text":
        return [value]
    return [{"type": "unknown", "data": value}]


def quiet(data):
    return data.get("type") in QUIET_EVENTS or (data.get("type") == "system" and data.get("subtype") in QUIET_SYSTEM_SUBTYPES)


def record_role(record):
    content = record.get("content") if isinstance(record, dict) else None
    role = content.get("role") if isinstance(content, dict) else None
    return "user" if role == "user" else "assistant"


def tool_result_text(content):
    if isinstance(content, list):
        texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
        if texts:
            return clip("\n".join(texts))
    if isinstance(content, dict) and ("stdout" in content or "output" in content):
        return clip(content.get("stdout") or content.get("output") or "")
    return clip(content)


def blocks_to_parts(blocks, parts, tools):
    """Append parts for `blocks`; tool results update the tool part they answer."""
    for block in blocks:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            text = block.get("text")
            if isinstance(text, str) and text.strip():
                parts.append({"type": "text", "text": text})
        elif kind in {"thinking", "reasoning"}:
            text = block.get("thinking") or block.get("text") or ""
            if text.strip():
                parts.append({"type": "reasoning", "text": text})
        elif kind in {"tool_use", "tool-call"} and block.get("id") and str(block.get("id")) in tools:
            # ACP Harnesses send the same tool call again as it progresses: update it in place.
            part = tools[str(block["id"])]
            if block.get("name") and part.get("name") in {None, "", "工具"}:
                part["name"] = str(block["name"])  # a later update often drops the title; keep the first one
            if block.get("input") is not None:
                part["input"] = block.get("input")
            if block.get("status") == "failed":
                part["status"] = "error"
        elif kind in {"tool_use", "tool-call"}:
            part = {"type": "tool", "id": str(block.get("id") or f"tool-{len(parts)}"),
                    "name": str(block.get("name") or "工具"), "input": block.get("input"), "output": None,
                    "status": "running"}
            tools[part["id"]] = part
            parts.append(part)
        elif kind in {"tool_result", "tool-result"}:
            part = tools.get(str(block.get("tool_use_id")))
            output = tool_result_text(block.get("content"))
            status = "error" if block.get("is_error") else "ok"
            if part is None:
                parts.append({"type": "tool", "id": str(block.get("tool_use_id") or f"tool-{len(parts)}"),
                              "name": "工具", "input": None, "output": output, "status": status})
            else:
                part.update(output=output, status=status)
        elif kind == "image":
            source = block.get("source") or {}
            parts.append({"type": "attachment", "name": "image", "kind": "image",
                          "url": source.get("url") if isinstance(source, dict) else None})
        elif kind == "plan":
            parts.append({"type": "notice", "kind": "plan", "text": clip(block.get("entries"), 4000)})
        elif kind == "summary":
            parts.append({"type": "notice", "kind": "summary", "text": str(block.get("text") or "")})
        elif kind == "error":
            parts.append({"type": "notice", "kind": "error", "text": str(block.get("text") or "")})
        elif kind == "event":
            data = block.get("data") or {}
            parts.append({"type": "notice", "kind": "event", "text": str(data.get("type") or "事件"),
                          "data": clip(data, 2000)})
        elif kind == "unknown":
            parts.append({"type": "notice", "kind": "unknown", "text": clip(block.get("data"), 2000)})
    return parts


def hapi_messages(records):
    """HAPI records (oldest first) to unified messages.

    Consecutive agent records form one assistant message (one turn), so a tool
    call and its result, or several streamed records, read as one reply. The
    message id is the first record's id, which keeps ids stable as a turn grows.
    """
    ordered = sorted((r for r in records if isinstance(r, dict)),
                     key=lambda r: (r.get("seq") if isinstance(r.get("seq"), int) else 0, ms(r.get("createdAt"))))
    messages, tools = [], {}
    for record in ordered:
        role = record_role(record)
        blocks = hapi_blocks(record)
        if role == "user":
            if blocks and all(isinstance(b, dict) and b.get("type") in {"tool_result", "tool-result"} for b in blocks):
                # Claude sends tool results back as "user" records; they belong to the agent turn.
                if messages and messages[-1]["role"] == "assistant":
                    blocks_to_parts(blocks, messages[-1]["parts"], tools)
                    messages[-1]["seq"] = record.get("seq")
                continue
            parts = blocks_to_parts(blocks, [], tools)
            item = {"id": f"r{record.get('id')}", "role": "user", "created_at": ms(record.get("createdAt")),
                    "parts": parts, "seq": record.get("seq")}
            # Still in the Hub's queue: the agent has not picked it up yet (sent while a turn was running).
            if "invokedAt" in record and record.get("invokedAt") is None and isinstance(record.get("localId"), str):
                item.update(queued=True, local_id=record["localId"])
            messages.append(item)
            continue
        if not messages or messages[-1]["role"] != "assistant":
            messages.append({"id": f"r{record.get('id')}", "role": "assistant",
                             "created_at": ms(record.get("createdAt")), "parts": [], "seq": record.get("seq")})
        blocks_to_parts(blocks, messages[-1]["parts"], tools)
        messages[-1]["seq"] = record.get("seq")
    return [m for m in messages if m["parts"] or m["role"] == "user"]


def describe_request(request):
    """A HAPI permission request to the approval part's title and detail."""
    args = request.get("arguments") if isinstance(request.get("arguments"), dict) else {}
    command = args.get("command", args.get("cmd"))
    if isinstance(command, list):
        command = " ".join(str(c) for c in command)
    target = args.get("file_path") or args.get("filePath") or args.get("path")
    if request.get("tool") == "request_user_input" or args.get("questions"):
        return "需要你的回答", clip(args.get("questions"), 4000), "question"
    if isinstance(command, str) and command:
        return "想运行命令", command, "command"
    if isinstance(target, str) and target:
        return "想修改文件", target, "file"
    return f"想使用 {request.get('tool') or '工具'}", clip(args, 4000) if args else "", "tool"


ASK_TOOLS = {"AskUserQuestion", "ask_user_question", "CursorAskQuestion"}
# Codex's wire value for "something else" in request_user_input (HAPI web/requestUserInput.ts).
INPUT_OTHER = "None of the above"


def _text(value, limit=2000):
    return value.strip()[:limit] if isinstance(value, str) else ""


def question_form(request):
    """Structured questions of a form-style request, or None.

    style "ask": Claude AskUserQuestion (answers keyed by question index, or by id for Cursor).
    style "input": Codex request_user_input (answers keyed by question id, notes as "user_note: ...").
    Each question: key, header, question, options [{label, description}], multiple, other, required.
    """
    tool = request.get("tool")
    args = request.get("arguments") if isinstance(request.get("arguments"), dict) else {}
    raw = args.get("questions")
    if not isinstance(raw, list) or tool not in ASK_TOOLS | {"request_user_input"}:
        return None
    style = "input" if tool == "request_user_input" else "ask"
    questions = []
    for index, q in enumerate(raw[:20]):
        if not isinstance(q, dict):
            continue
        options = [{"label": _text(o.get("label"), 300), "description": _text(o.get("description"), 600) or None}
                   for o in (q.get("options") or [])[:30] if isinstance(o, dict) and _text(o.get("label"), 300)]
        if style == "input":
            key = _text(q.get("id"), 200)
            if not key:
                continue
            questions.append({"key": key, "header": _text(q.get("header"), 200) or None, "question": _text(q.get("question")),
                              "options": options, "multiple": q.get("multiple") is True,
                              "other": q.get("isOther") is True or not options, "required": q.get("required") is not False})
        else:
            question = _text(q.get("question"))
            if not question and not options:
                continue
            questions.append({"key": _text(q.get("id"), 200) or str(index), "header": _text(q.get("header"), 200) or None,
                              "question": question, "options": options, "multiple": q.get("multiSelect") is True,
                              "other": q.get("allowFreeText") is not False, "required": True})
    if not questions:
        return None
    return {"style": style, "questions": questions, "other_value": INPUT_OTHER if style == "input" else None}


def valid_answers(answers):
    """The two answer shapes HAPI accepts: {key: [str]} or {key: {"answers": [str]}}, bounded."""
    if not isinstance(answers, dict) or not 1 <= len(answers) <= 20:
        return False
    nested = None
    for key, value in answers.items():
        if not isinstance(key, str) or not 1 <= len(key) <= 200:
            return False
        is_nested = isinstance(value, dict)
        if nested is None:
            nested = is_nested
        if nested != is_nested:
            return False
        items = value.get("answers") if is_nested else value
        if is_nested and set(value) != {"answers"}:
            return False
        if not isinstance(items, list) or len(items) > 30 or not all(isinstance(i, str) and len(i) <= 10000 for i in items):
            return False
    return True


def approval_parts(agent_state, fingerprints=None):
    """Pending HAPI permission requests to approval parts (state pending)."""
    requests = (agent_state or {}).get("requests") or {}
    parts = []
    for rid, request in requests.items():
        if not isinstance(request, dict):
            continue
        title, detail, kind = describe_request(request)
        form = question_form(request) if kind == "question" else None
        parts.append({"type": "approval", "id": str(rid), "title": title, "detail": None if form else detail, "kind": kind,
                      **({"form": form} if form else {}),
                      "tool": request.get("tool"), "state": "pending",
                      "fingerprint": (fingerprints or {}).get(rid),
                      "created_at": ms(request.get("createdAt"))})
    return parts


def hapi_state(session):
    """A HAPI session to the four thread states."""
    if ((session.get("agentState") or {}).get("requests") or {}):
        return "waiting"
    if session.get("active") and session.get("thinking"):
        return "running"
    return "idle"


def diff_messages(before, after):
    """Unified events that turn the `before` message list into `after`.

    Used by the Harness event stream, where HAPI only says "something changed"
    and the bridge re-reads the latest page. Returns events in order.
    """
    known = {m["id"]: m for m in before}
    events = []
    for message in after:
        old = known.get(message["id"])
        if old is None:
            events.append({"type": "message.start", "message_id": message["id"], "role": message["role"],
                           "created_at": message["created_at"]})
            for index, part in enumerate(message["parts"]):
                events.append({"type": "part.add", "message_id": message["id"], "index": index, "part": part})
            continue
        for index, part in enumerate(message["parts"]):
            if index >= len(old["parts"]):
                events.append({"type": "part.add", "message_id": message["id"], "index": index, "part": part})
            elif old["parts"][index] != part:
                kind = "part.replace" if part.get("type") in {"text", "reasoning"} else "part.update"
                events.append({"type": kind, "message_id": message["id"], "index": index, "part": part})
    return events


def diff_approvals(before, after):
    """part.add for new requests, part.update (allowed/denied unknown → resolved) for gone ones."""
    old = {p["id"]: p for p in before}
    new = {p["id"]: p for p in after}
    events = [{"type": "part.add", "message_id": "approvals", "index": None, "part": part}
              for rid, part in new.items() if rid not in old]
    events += [{"type": "part.update", "message_id": "approvals", "index": None,
                "part": {**part, "state": "resolved"}} for rid, part in old.items() if rid not in new]
    return events


def message_text(message):
    """The text parts of a unified message joined together (what copy, memory and handoffs use)."""
    return "\n\n".join(p["text"] for p in (message or {}).get("parts") or []
                       if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)).strip()

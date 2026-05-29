from flask import Flask, send_from_directory, jsonify, request
from pathlib import Path
import json
import os
import re

app = Flask(__name__, static_folder="static")

CODEX_DIR = Path.home() / ".codex"
SESSIONS_DIR = CODEX_DIR / "sessions"


@app.route("/")
def index():
    return send_from_directory("static", "index.html")


@app.route("/<path:path>")
def serve_static(path):
    return send_from_directory("static", path)


@app.route("/api/sessions")
def api_sessions():
    sessions = []

    if not SESSIONS_DIR.exists():
        return jsonify({
            "ok": False,
            "error": f"Codex sessions folder not found: {SESSIONS_DIR}",
            "sessions": []
        })

    for file_path in sorted(SESSIONS_DIR.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True):
        session_id = extract_session_id_from_filename(file_path.name)

        sessions.append({
            "session_id": session_id,
            "file_name": file_path.name,
            "path": str(file_path),
            "modified": file_path.stat().st_mtime,
            "size": file_path.stat().st_size
        })

    return jsonify({
        "ok": True,
        "codex_dir": str(CODEX_DIR),
        "sessions_dir": str(SESSIONS_DIR),
        "count": len(sessions),
        "sessions": sessions
    })


@app.route("/api/session")
def api_session():
    session_id = request.args.get("id", "").strip()

    if not session_id:
        return jsonify({
            "ok": False,
            "error": "Missing session id."
        }), 400

    if not SESSIONS_DIR.exists():
        return jsonify({
            "ok": False,
            "error": f"Codex sessions folder not found: {SESSIONS_DIR}"
        }), 404

    matches = list(SESSIONS_DIR.rglob(f"*{session_id}*.jsonl"))

    if not matches:
        return jsonify({
            "ok": False,
            "error": f"No transcript found for session: {session_id}"
        }), 404

    file_path = matches[0]
    messages = parse_jsonl_messages(file_path)

    return jsonify({
        "ok": True,
        "session_id": session_id,
        "file_name": file_path.name,
        "path": str(file_path),
        "messages": messages,
        "message_count": len(messages)
    })


@app.route("/api/debug-session")
def api_debug_session():
    """
    Debug helper:
    http://127.0.0.1:8080/api/debug-session?id=YOUR_SESSION_ID
    Shows the first few raw JSONL records so we can inspect weird formats.
    """
    session_id = request.args.get("id", "").strip()

    if not session_id:
        return jsonify({"ok": False, "error": "Missing session id."}), 400

    matches = list(SESSIONS_DIR.rglob(f"*{session_id}*.jsonl"))

    if not matches:
        return jsonify({"ok": False, "error": f"No transcript found for session: {session_id}"}), 404

    file_path = matches[0]
    rows = []

    with open(file_path, "r", encoding="utf-8") as f:
        for i, line in enumerate(f):
            if i >= 8:
                break

            line = line.strip()

            if not line:
                continue

            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                rows.append({"raw": line})

    return jsonify({
        "ok": True,
        "file": str(file_path),
        "first_rows": rows
    })


def extract_session_id_from_filename(filename):
    stem = filename.replace(".jsonl", "")

    match = re.search(
        r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
        stem,
        re.IGNORECASE
    )

    if match:
        return match.group(1)

    return stem


def parse_jsonl_messages(file_path):
    messages = []

    with open(file_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()

            if not line:
                continue

            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue

            messages.extend(extract_messages(obj))

    return dedupe_messages(messages)


def extract_messages(obj):
    """
    Flexible recursive parser for several Codex/OpenAI-style JSONL shapes.

    Handles common structures like:
    - {"role": "user", "content": "..."}
    - {"type": "message", "role": "assistant", "content": [...]}
    - {"item": {"type": "message", "role": "assistant", "content": [...]}}
    - {"type": "response_item", "item": {...}}
    - nested payload/data/message/items arrays
    """
    messages = []

    if isinstance(obj, list):
        for item in obj:
            messages.extend(extract_messages(item))
        return messages

    if not isinstance(obj, dict):
        return messages

    possible_role = find_role(obj)
    possible_content = find_content(obj)

    if possible_role and possible_content:
        messages.append({
            "role": normalize_role(possible_role),
            "content": normalize_content(possible_content),
            "timestamp": find_timestamp(obj)
        })

    obj_type = str(obj.get("type", "")).lower()

    if obj_type in [
        "user_message",
        "assistant_message",
        "system_message",
        "tool_message"
    ]:
        role_from_type = obj_type.replace("_message", "")
        content_from_type = (
            obj.get("message")
            or obj.get("text")
            or obj.get("content")
            or obj.get("input")
            or obj.get("output")
        )

        if content_from_type:
            messages.append({
                "role": normalize_role(role_from_type),
                "content": normalize_content(content_from_type),
                "timestamp": find_timestamp(obj)
            })

    nested_keys = [
        "item",
        "payload",
        "data",
        "message",
        "messages",
        "conversation",
        "turns",
        "items",
        "entries",
        "response",
        "request",
        "event",
        "record",
        "delta",
        "snapshot"
    ]

    for key in nested_keys:
        value = obj.get(key)

        if isinstance(value, list):
            for child in value:
                messages.extend(extract_messages(child))

        elif isinstance(value, dict):
            messages.extend(extract_messages(value))

    return [m for m in messages if str(m.get("content", "")).strip()]


def find_role(obj):
    for key in ["role", "author_role", "speaker"]:
        if obj.get(key):
            return obj.get(key)

    author = obj.get("author")
    if isinstance(author, dict):
        if author.get("role"):
            return author.get("role")

    obj_type = str(obj.get("type", "")).lower()

    if "user" in obj_type:
        return "user"

    if "assistant" in obj_type or "codex" in obj_type:
        return "assistant"

    if "system" in obj_type:
        return "system"

    if "tool" in obj_type:
        return "tool"

    return None


def find_content(obj):
    for key in [
        "content",
        "text",
        "message",
        "input",
        "output",
        "value",
        "markdown"
    ]:
        value = obj.get(key)

        if value:
            return value

    return None


def find_timestamp(obj):
    for key in [
        "timestamp",
        "created_at",
        "createdAt",
        "time",
        "date",
        "ts"
    ]:
        if obj.get(key):
            return obj.get(key)

    return None


def normalize_role(role):
    value = str(role).lower()

    if "user" in value or "human" in value:
        return "user"

    if "assistant" in value or "ai" in value or "codex" in value:
        return "assistant"

    if "system" in value:
        return "system"

    if "tool" in value:
        return "tool"

    return value


def normalize_content(content):
    if isinstance(content, str):
        return content

    if isinstance(content, list):
        parts = []

        for item in content:
            normalized = normalize_content(item)

            if normalized:
                parts.append(normalized)

        return "\n".join(parts).strip()

    if isinstance(content, dict):
        for key in [
            "text",
            "content",
            "value",
            "markdown",
            "input_text",
            "output_text"
        ]:
            value = content.get(key)

            if isinstance(value, str) and value.strip():
                return value

        item_type = str(content.get("type", "")).lower()

        if item_type in ["input_text", "output_text", "text"]:
            text = content.get("text")

            if text:
                return str(text)

        collected = []

        for key in ["parts", "items", "content", "message", "messages"]:
            value = content.get(key)

            if isinstance(value, list):
                for child in value:
                    child_text = normalize_content(child)

                    if child_text:
                        collected.append(child_text)

            elif isinstance(value, dict):
                child_text = normalize_content(value)

                if child_text:
                    collected.append(child_text)

        if collected:
            return "\n".join(collected).strip()

        return ""

    return str(content)


def dedupe_messages(messages):
    seen = set()
    output = []

    for msg in messages:
        content = str(msg.get("content", "")).strip()

        if not content:
            continue

        key = f"{msg.get('role')}|{msg.get('timestamp')}|{content}"

        if key not in seen:
            seen.add(key)
            output.append({
                "role": msg.get("role") or "unknown",
                "content": content,
                "timestamp": msg.get("timestamp")
            })

    return output


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port, debug=True)

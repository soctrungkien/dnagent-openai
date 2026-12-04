"""Chuyển request/response giữa chuẩn OpenAI và dn-agent."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any


class BadRequest(Exception):
    def __init__(self, message: str, param: str | None = None, code: str = "invalid_request_error"):
        super().__init__(message)
        self.message = message
        self.param = param
        self.code = code


# ---------------------------------------------------------------- nội dung


def flatten_content(content: Any, *, where: str = "messages") -> str:
    """Chuỗi hoặc mảng part -> text. Ảnh chưa hỗ trợ qua API này."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
                continue
            if not isinstance(part, dict):
                continue
            ptype = str(part.get("type") or "").lower()
            if ptype in ("text", "input_text", "output_text"):
                parts.append(str(part.get("text") or ""))
            elif ptype in ("image_url", "input_image", "image"):
                raise BadRequest(
                    "API này chưa nhận ảnh. Gửi nội dung dạng text, hoặc dùng giao diện web dn-agent để đính kèm ảnh.",
                    where,
                    "unsupported_content",
                )
            elif "text" in part:
                parts.append(str(part.get("text") or ""))
        return "\n".join(p for p in parts if p)
    return str(content)


def _render_transcript(history: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for msg in history:
        role = str(msg.get("role") or "user")
        text = flatten_content(msg.get("content")).strip()
        if not text:
            continue
        if role == "system":
            lines.append(f"[Chỉ dẫn hệ thống] {text}")
        elif role == "assistant":
            lines.append(f"Trợ lý: {text}")
        elif role == "tool":
            lines.append(f"Kết quả công cụ: {text}")
        else:
            lines.append(f"Người dùng: {text}")
    return "\n".join(lines)


def build_upstream_payload(
    body: dict[str, Any],
    *,
    model: str,
    conversation_id: str | None,
    default_reasoning: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Trả (payload gửi dn-agent, text dùng để đếm token đầu vào)."""
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise BadRequest("Thiếu 'messages' (mảng hội thoại).", "messages")

    normalized: list[dict[str, Any]] = []
    for index, msg in enumerate(messages):
        if not isinstance(msg, dict):
            raise BadRequest(f"messages[{index}] không phải object.", f"messages[{index}]")
        role = str(msg.get("role") or "").lower()
        if role not in ("system", "developer", "user", "assistant", "tool"):
            raise BadRequest(f"role '{role}' không hợp lệ.", f"messages[{index}].role")
        normalized.append({"role": role, "content": msg.get("content")})

    if str(normalized[-1]["role"]).lower() not in ("user", "tool"):
        raise BadRequest(
            "Tin nhắn cuối cùng phải là của 'user' (hoặc 'tool').",
            "messages",
            "invalid_role",
        )

    last = normalized[-1]
    content = flatten_content(last.get("content"), where="messages").strip()
    if not content:
        raise BadRequest("Tin nhắn cuối cùng rỗng.", "messages")

    history = normalized[:-1]
    system_parts = [
        flatten_content(m.get("content")).strip()
        for m in history
        if m.get("role") in ("system", "developer") and flatten_content(m.get("content")).strip()
    ]

    payload: dict[str, Any] = {
        "content": content,
        "model": model,
        "savePreference": True,
    }

    reasoning = _reasoning_level(body) or default_reasoning
    if reasoning:
        payload["reasoning"] = reasoning

    if conversation_id:
        # dn-agent đã giữ lịch sử của hội thoại này, chỉ cần gửi câu mới.
        payload["conversationId"] = conversation_id
    elif history:
        # Không nối được hội thoại cũ -> nhồi lịch sử vào lời nhắc đầu tiên.
        transcript = _render_transcript(history)
        if transcript:
            preamble = [
                "Dưới đây là nội dung hội thoại trước đó giữa người dùng và trợ lý.",
                "Hãy đọc để nắm ngữ cảnh rồi trả lời yêu cầu mới nhất ở cuối.",
                "",
                "=== NGỮ CẢNH TRƯỚC ĐÓ ===",
                transcript,
                "=== HẾT NGỮ CẢNH ===",
                "",
            ]
            if system_parts:
                preamble.insert(0, "[Chỉ dẫn hệ thống] " + "\n".join(system_parts))
                preamble.insert(1, "")
            payload["content"] = "\n".join(preamble) + "\n" + content
    elif system_parts:
        payload["content"] = "[Chỉ dẫn hệ thống] " + "\n".join(system_parts) + "\n\n" + content

    counted = "\n".join(system_parts) + "\n" + "\n".join(
        flatten_content(m.get("content")) for m in history
    ) + "\n" + content
    return payload, counted


def _reasoning_level(body: dict[str, Any]) -> str | None:
    explicit = body.get("reasoning")
    if isinstance(explicit, str) and explicit.strip():
        level = explicit.strip().lower()
        if level == "max":
            level = "maximum"
        return level if level in ("low", "medium", "high", "maximum") else None

    effort = body.get("reasoning_effort")
    if isinstance(effort, str) and effort.strip():
        mapped = {
            "minimal": "low",
            "low": "low",
            "medium": "medium",
            "high": "high",
            "max": "maximum",
            "maximum": "maximum",
        }.get(effort.strip().lower())
        if mapped:
            return mapped
    return None


# ---------------------------------------------------------------- token


def estimate_tokens(text: str) -> int:
    """Ước lượng thô: tiếng Việt ~3.2 ký tự/token, code/Anh ~4."""
    if not text:
        return 0
    return max(1, int(len(text) / 3.4) + 3)


# ---------------------------------------------------------------- cache hội thoại


@dataclass
class _Entry:
    conversation_id: str
    expires_at: float


class ConversationCache:
    """Ghép nhiều request OpenAI rời rạc thành một hội thoại bên dn-agent."""

    def __init__(self, ttl: float = 3 * 3600, max_items: int = 512):
        self.ttl = ttl
        self.max_items = max_items
        self._items: OrderedDict[str, _Entry] = OrderedDict()

    @staticmethod
    def key(model: str, messages: list[dict[str, Any]], scope: str = "default") -> str:
        raw = json.dumps(
            {"scope": scope, "model": model, "messages": messages},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def get(self, key: str) -> str | None:
        entry = self._items.get(key)
        if not entry:
            return None
        if entry.expires_at < time.time():
            self._items.pop(key, None)
            return None
        self._items.move_to_end(key)
        return entry.conversation_id

    def put(self, key: str, conversation_id: str) -> None:
        if not conversation_id:
            return
        self._items[key] = _Entry(conversation_id, time.time() + self.ttl)
        self._items.move_to_end(key)
        while len(self._items) > self.max_items:
            self._items.popitem(last=False)


def new_completion_id() -> str:
    return "chatcmpl-" + uuid.uuid4().hex[:26]


def extract_text(event: dict[str, Any]) -> str:
    for field in ("text", "delta", "content", "token"):
        value = event.get(field)
        if isinstance(value, str) and value:
            return value
    choice = event.get("choices")
    if isinstance(choice, list) and choice:
        first = choice[0]
        if isinstance(first, dict):
            delta = first.get("delta")
            if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                return delta["content"]
    return ""


def extract_usage(event: dict[str, Any]) -> tuple[int, int] | None:
    usage = event.get("usage")
    if not isinstance(usage, dict):
        data = event.get("data")
        usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return None
    prompt = usage.get("prompt_tokens") or usage.get("inputTokens") or usage.get("input_tokens")
    completion = usage.get("completion_tokens") or usage.get("outputTokens") or usage.get("output_tokens")
    if prompt is None and completion is None:
        return None
    return int(prompt or 0), int(completion or 0)


def extract_conversation_id(event: dict[str, Any]) -> str | None:
    for field in ("conversationId", "conversation_id", "id"):
        value = event.get(field)
        if isinstance(value, str) and value:
            return value
    data = event.get("data")
    if isinstance(data, dict):
        for field in ("conversationId", "conversation_id", "id"):
            value = data.get(field)
            if isinstance(value, str) and value:
                return value
    return None

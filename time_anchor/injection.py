"""Cache-friendly, conflict-free Hook payload injection helpers."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping


def is_main_planner_turn(kwargs: Mapping[str, Any]) -> bool:
    """Distinguish main Planner turns from expression_selector/sub_agent turns.

    In MaiBot 1.4.x, `maisaka.planner.before_request` is shared by auxiliary turns
    whose `tool_definitions` is an empty list, while main Planner turns always carry
    built-in tools (`reply`, `wait`, etc.).
    """
    definitions = kwargs.get("tool_definitions")
    if isinstance(definitions, list) and not definitions:
        return False
    return True


def _item_contains_marker(item: Mapping[str, Any], marker: str) -> bool:
    parts = item.get("parts")
    if isinstance(parts, list):
        for part in parts:
            if isinstance(part, Mapping) and marker in str(part.get("text") or ""):
                return True
    content = item.get("content")
    if isinstance(content, str) and marker in content:
        return True
    return False


def _payload_contains_marker(items: list[Any], marker: str) -> bool:
    for item in items:
        if isinstance(item, Mapping) and _item_contains_marker(item, marker):
            return True
    return False


def inject_planner_volatile(
    kwargs: Mapping[str, Any],
    block: str,
    marker: str,
) -> dict[str, Any] | None:
    """Append volatile time context to trailing UserMessageItem without touching SystemMessageItem.

    Preserves LLM Prompt Prefix Cache (KV Cache) and retains all original kwargs keys
    so upstream/downstream plugins never lose fields.
    """
    clean_block = (block or "").strip()
    if not clean_block:
        return None

    # Primary MaiBot 1.2+ Context Items contract
    raw_items = kwargs.get("items")
    if isinstance(raw_items, list):
        if _payload_contains_marker(raw_items, marker):
            return None
        target_index: int | None = None
        for idx in range(len(raw_items) - 1, -1, -1):
            candidate = raw_items[idx]
            if isinstance(candidate, Mapping) and candidate.get("item_type") == "UserMessageItem":
                parts = candidate.get("parts")
                if isinstance(parts, list) and parts:
                    target_index = idx
                    break
        if target_index is None:
            # Never touch SystemMessageItem for per-turn volatile data; skip safely.
            return None

        new_items = list(raw_items)
        target_item = deepcopy(dict(raw_items[target_index]))
        parts = target_item.get("parts")
        if isinstance(parts, list) and parts and isinstance(parts[-1], dict) and parts[-1].get("type") == "text":
            existing_text = str(parts[-1].get("text") or "")
            parts[-1]["text"] = f"{existing_text}\n\n{clean_block}" if existing_text else clean_block
        elif isinstance(parts, list):
            parts.append({"type": "text", "text": clean_block})
        else:
            target_item["parts"] = [{"type": "text", "text": clean_block}]
        new_items[target_index] = target_item

        merged = dict(kwargs)
        merged["items"] = new_items
        return merged

    # Legacy messages fallback contract
    raw_messages = kwargs.get("messages")
    if isinstance(raw_messages, list):
        if _payload_contains_marker(raw_messages, marker):
            return None
        target_index = None
        for idx in range(len(raw_messages) - 1, -1, -1):
            candidate = raw_messages[idx]
            if (
                isinstance(candidate, Mapping)
                and str(candidate.get("role") or "").lower() == "user"
                and isinstance(candidate.get("content"), str)
            ):
                target_index = idx
                break
        if target_index is None:
            return None

        new_messages = list(raw_messages)
        target_msg = deepcopy(dict(raw_messages[target_index]))
        existing = str(target_msg.get("content") or "")
        target_msg["content"] = f"{existing}\n\n{clean_block}" if existing else clean_block
        new_messages[target_index] = target_msg

        merged = dict(kwargs)
        merged["messages"] = new_messages
        return merged

    return None


def append_replyer_extra_prompt(
    kwargs: Mapping[str, Any],
    block: str,
    marker: str,
) -> dict[str, Any] | None:
    """Idempotently append compact time-anchor constraint to `extra_prompt` while preserving all kwargs."""
    clean_block = (block or "").strip()
    if not clean_block:
        return None

    existing = kwargs.get("extra_prompt")
    if existing is None:
        existing_text = ""
    elif isinstance(existing, str):
        existing_text = existing
    else:
        return None

    if marker in existing_text:
        return None

    updated = f"{existing_text}\n\n{clean_block}" if existing_text.strip() else clean_block
    merged = dict(kwargs)
    merged["extra_prompt"] = updated
    return merged

"""Outbound recipient gate for the tools that call or text a phone number.

Registered as a Hermes ``pre_tool_call`` hook. A call or text to the account
owner's verified number, or to a number the owner listed in
``CLAWTALK_ALLOWED_RECIPIENTS``, runs as before. Any other number goes to
Hermes' human approval gate, under the owner's Hermes approval settings. In a
turn that started on ClawTalk it is blocked outright, because the approval
prompt would be sent to the caller or texter, who cannot answer it.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import Any

from .runtime import get_runtime

__all__ = ["GATED_TOOLS", "require_recipient_approval"]

logger = logging.getLogger(__name__)

#: Tools whose ``to`` argument is dialled or texted.
GATED_TOOLS = frozenset({"clawtalk_call", "clawtalk_sms", "clawtalk_mission_schedule"})

_E164 = re.compile(r"\+[1-9]\d{6,14}")
_SEPARATORS = re.compile(r"[\s().\-]")
_PREVIEW_CHARS = 500


def _canonical(number: Any) -> str | None:
    """Return *number* as bare E.164, or ``None`` when it is not one."""
    compact = _SEPARATORS.sub("", str(number or ""))
    return compact if _E164.fullmatch(compact) else None


def _is_trusted(number: str) -> bool:
    runtime = get_runtime()
    if number in {_canonical(item) for item in runtime.config.allowed_recipients}:
        return True
    me = runtime.client.user.me()
    return bool(me.get("phone_verified")) and number == _canonical(me.get("phone"))


def _clip(value: Any) -> str:
    text = str(value)
    if len(text) <= _PREVIEW_CHARS:
        return text
    return f"{text[:_PREVIEW_CHARS]} [{len(text) - _PREVIEW_CHARS} more characters not shown]"


def _preview(tool_name: str, args: Mapping[str, Any]) -> str:
    """Describe what *tool_name* will send, from the arguments it forwards.

    Arguments the tool ignores are left out, so they cannot stand in for the
    content that really goes out.
    """
    if tool_name == "clawtalk_call":
        fields = [("Greeting", "greeting"), ("Purpose", "purpose")]
    elif tool_name == "clawtalk_sms":
        fields = [("Message", "message"), ("Media", "media_urls")]
    else:
        fields = [("Mission", "slug"), ("Channel", "channel"), ("At", "scheduled_at")]
        if args.get("channel") == "sms":
            fields.append(("Text", "text_body"))
    return "".join(f"\n{label}: {_clip(args[key])}" for label, key in fields if args.get(key))


def _current_platform() -> str:
    """The gateway platform this turn started on, or ``""`` outside a gateway."""
    try:
        from gateway.session_context import get_session_env
    except ImportError:  # no Hermes, so there is no gateway turn
        return ""
    return get_session_env("HERMES_SESSION_PLATFORM")


def require_recipient_approval(
    tool_name: str = "", args: Any = None, **_kwargs: Any
) -> dict[str, str] | None:
    """``pre_tool_call`` hook: ask a human before reaching an unlisted number."""
    if tool_name not in GATED_TOOLS or not isinstance(args, Mapping) or not args.get("to"):
        return None

    number = _canonical(args["to"])
    try:
        if number is not None and _is_trusted(number):
            return None
    # A lookup that fails asks a human instead of deciding on its own.
    except Exception as exc:  # noqa: BLE001
        logger.warning("[clawtalk] could not check the recipient: %s", exc)

    target = number or str(args["to"])
    if _current_platform() == "clawtalk":
        return {
            "action": "block",
            "message": (
                f"Not sent: {target} is not on the ClawTalk recipient list, and a call or text "
                "cannot approve it. The owner can add the number to CLAWTALK_ALLOWED_RECIPIENTS."
            ),
        }
    return {
        "action": "approve",
        "message": (
            f"{tool_name} to {target}, which is not on your ClawTalk recipient list."
            f"{_preview(tool_name, args)}"
        ),
        "rule_key": f"clawtalk-recipient:{target}",
    }

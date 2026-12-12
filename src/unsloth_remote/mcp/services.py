"""Injected service bundle for the gateway tools (§3.18, §4.2.3).

The gateway never sends anything itself: it resolves a tool call into a request
against one of five ports and awaits a receipt (§3.18). This module is that bundle,
plus the small amount of glue the composition root needs to wire it.

The bundle is deliberately **one object**: a handler cannot reach a Telegram client,
a model, a database or the filesystem from here — only the five communication seams
and the owner chat id. That is the structural half of "no shell, no model control, no
arbitrary path" (§1.1, §3.16), and it is why the tool tests can run with fakes only.
"""

from __future__ import annotations

from dataclasses import dataclass

from unsloth_remote.ports import (
    ApprovalPort,
    ArtifactEgressPort,
    NotificationPort,
    QuestionPort,
    StatusPort,
)

__all__ = ["GatewayServices"]


@dataclass(frozen=True, slots=True)
class GatewayServices:
    """Everything the six tools may talk to (§3.12, §3.18).

    Attributes:
        owner_chat_id: the single owner Telegram chat every delivery targets. Studio
            transmits nothing that identifies a chat, thread or persona (P1-3 §7.1),
            so routing is a configuration value, never an argument (``task_id`` is a
            display hint and is explicitly **not** a routing key, §3.12).
        notification: ``notify_user`` transport (``telegram/notifier.py``, P7-1).
        approval: ``request_approval``/``wait_for_approval`` transport
            (``telegram/cards.py`` + the approval service of P7-2).
        question: ``ask_user`` transport.
        artifact: ``send_file`` egress (``media/egress.py``, P5-8).
        status: ``get_status`` snapshot (``mcp/status.py`` by default).

    Failure modes: none; the bundle is a frozen value and performs no I/O. A port that
    is missing is a construction error (``TypeError``), never a late ``AttributeError``
    inside a tool call.
    """

    owner_chat_id: int
    notification: NotificationPort
    approval: ApprovalPort
    question: QuestionPort
    artifact: ArtifactEgressPort
    status: StatusPort

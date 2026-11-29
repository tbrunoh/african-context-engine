"""Channel adapters stay thin: parse the provider payload in, render a Reply out."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from ..models import Channel, Message, Reply
from ..text import truncate_words

__all__ = ["ChannelAdapter", "decode_tap", "encode_tap", "tap_items", "truncate_words"]


def tap_items(reply: Reply) -> list[dict[str, str]]:
    """The next steps a reply offers, each a label to show and what a tap sends back: a question, or a service to
    run for the place already named (so a tap works in every language, whatever the label says)."""
    return [i for a in reply.actions if a.get("type") == "suggestions" for i in a.get("items", [])
            if i.get("label") and (i.get("text") or i.get("service"))]


def encode_tap(item: dict[str, str]) -> str:
    return f"svc:{item['service']}" if item.get("service") else f"txt:{item.get('text') or item.get('label')}"


def decode_tap(data: str) -> tuple[str, str | None]:
    """What a tapped button sent back: (text, service). Plain text from older buttons is read as text."""
    if data.startswith("svc:"):
        return "", data[4:]
    return (data[4:] if data.startswith("txt:") else data), None


class ChannelAdapter(ABC):
    channel: Channel

    @abstractmethod
    def parse_inbound(self, payload: dict[str, Any]) -> Message:
        """Turn a provider webhook or callback payload into a normalized Message."""

    @abstractmethod
    def render(self, reply: Reply) -> list[str]:
        """Turn a Reply into what the channel can carry: one or more payloads, in order."""

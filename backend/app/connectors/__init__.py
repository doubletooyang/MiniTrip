"""Pluggable external workspace connectors (reserved for optional Notion / Feishu sync)."""
from __future__ import annotations

from abc import ABC, abstractmethod

from app.models import Trip
from app.services.markdown_io import export_trip_to_markdown


class BaseWorkspaceConnector(ABC):
    id: str = ""
    name: str = ""

    @abstractmethod
    def export_payload(self, trip: Trip) -> dict:
        """Build an export payload for the target workspace."""


class UniversalMarkdownConnector(BaseWorkspaceConnector):
    """Exports verbatim Markdown ready for direct paste into Notion, Feishu (飞书文档),
    or bridging via an AI Agent using Notion/Feishu MCP.
    """

    id = "markdown_bridge"
    name = "通用 Markdown 桥接（兼容 Notion / 飞书）"

    def export_payload(self, trip: Trip) -> dict:
        return {
            "connector": self.id,
            "format": "markdown",
            "title": trip.title,
            "content": export_trip_to_markdown(trip, include_completed_callout=True),
        }

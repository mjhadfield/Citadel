"""Change notifications for the event stream.

Events are *triggers only* — they carry at most an id, never data. Every client re-fetches its own,
role-filtered state when told something changed. That keeps a TV (kiosk) subscriber from ever receiving,
say, calendar events it isn't allowed to show, even though it shares the same stream.
"""
from __future__ import annotations

from .bus import bus


def widget(widget_id: str) -> None:
    bus.publish("widget", {"id": widget_id})


def projects() -> None:
    bus.publish("projects", {})


def health() -> None:
    bus.publish("health", {})


def config() -> None:
    """Links/projects/settings were edited: screens should refresh."""
    bus.publish("config", {})


def volume() -> None:
    """A GoXLR volume changed (the header's volume buttons): every device re-reads them."""
    bus.publish("volume", {})


def audio() -> None:
    """The GoXLR's state changed (app/goxlr.py): the Audio page re-reads it."""
    bus.publish("audio", {})


def padd() -> None:
    """PADD Dropzone, Notes, or Shopping list changed: open PADD screens re-fetch."""
    bus.publish("padd", {})


def board() -> None:
    """Project Board or Overland studio state changed: open Unreal/Board screens re-fetch."""
    bus.publish("board", {})


def agents() -> None:
    """An Overland agent's transcript grew (app/board_agents.py): an open Agents tab re-fetches."""
    bus.publish("agents", {})

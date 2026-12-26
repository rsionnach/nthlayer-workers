"""Tests for Slack block builders."""
from __future__ import annotations

from unittest.mock import MagicMock

from nthlayer_workers.respond import notifications


def test_no_slack_approval_blocks():
    # Their Approve/Reject buttons went to the removed approval server's
    # Slack endpoint [opensrm-rv30]; approvals are made in the Bench.
    assert not hasattr(notifications, "build_approval_blocks")


def test_resolve_slack_channel_from_context():
    """resolve_slack_channel reads from service context manifest ownership."""
    from nthlayer_workers.respond.notifications import resolve_slack_channel

    context = MagicMock()
    context.metadata = {
        "service_context": {
            "spec": {
                "ownership": {"slack_channel": "C-PAYMENTS"},
            }
        }
    }
    assert resolve_slack_channel(context) == "C-PAYMENTS"


def test_resolve_slack_channel_fallback_to_env(monkeypatch):
    """resolve_slack_channel falls back to SLACK_CHANNEL_ID env var."""
    from nthlayer_workers.respond.notifications import resolve_slack_channel

    monkeypatch.setenv("SLACK_CHANNEL_ID", "C-DEFAULT")
    context = MagicMock()
    context.metadata = {}
    assert resolve_slack_channel(context) == "C-DEFAULT"


def test_resolve_slack_channel_returns_none():
    """resolve_slack_channel returns None when no channel configured."""
    from nthlayer_workers.respond.notifications import resolve_slack_channel

    context = MagicMock()
    context.metadata = {}
    assert resolve_slack_channel(context, env_fallback="") is None


def test_resolve_slack_channel_from_notifications_section():
    """resolve_slack_channel reads from spec.notifications.slack.channel_id first."""
    from nthlayer_workers.respond.notifications import resolve_slack_channel

    context = MagicMock()
    context.metadata = {
        "service_context": {
            "spec": {
                "notifications": {
                    "slack": {"channel_id": "C-FROM-NOTIFICATIONS"},
                },
                "ownership": {"slack_channel": "C-FROM-OWNERSHIP"},
            }
        }
    }
    assert resolve_slack_channel(context) == "C-FROM-NOTIFICATIONS"


def test_resolve_slack_channel_falls_back_to_ownership():
    """resolve_slack_channel falls back to ownership.slack_channel when no notifications section."""
    from nthlayer_workers.respond.notifications import resolve_slack_channel

    context = MagicMock()
    context.metadata = {
        "service_context": {
            "spec": {
                "ownership": {"slack_channel": "C-FROM-OWNERSHIP"},
            }
        }
    }
    assert resolve_slack_channel(context) == "C-FROM-OWNERSHIP"

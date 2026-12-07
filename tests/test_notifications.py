"""Tests for desktop meeting notifications (SPEC.md §13)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import waynext
from waynext import Meeting, MeetingNotifier, due_notifications, notification_payload

NOW = datetime(2026, 11, 27, 14, 0, tzinfo=timezone.utc)


def _meeting(start_in: timedelta, visio: str | None = "https://meet.example.org/abc") -> Meeting:
    start = NOW + start_in
    return Meeting(
        event_id="ev1",
        summary="Standup",
        start=start,
        end=start + timedelta(minutes=30),
        html_link="https://calendar.example.org/ev1",
        visio_url=visio,
    )


def _kinds(meetings: list[Meeting], sent: set[str] | None = None) -> list[str]:
    return [kind for _m, kind in due_notifications(meetings, NOW, sent or set())]


# ── When notifications are due ────────────────────────────────────────────────


def test_nothing_due_six_minutes_before() -> None:
    assert _kinds([_meeting(timedelta(minutes=6))]) == []


def test_soon_due_five_minutes_before() -> None:
    assert _kinds([_meeting(timedelta(minutes=5))]) == ["soon"]


def test_soon_due_when_daemon_starts_late() -> None:
    assert _kinds([_meeting(timedelta(minutes=1))]) == ["soon"]


def test_now_due_at_start() -> None:
    assert _kinds([_meeting(timedelta(0))]) == ["now"]


def test_now_due_shortly_after_start() -> None:
    assert _kinds([_meeting(timedelta(seconds=-90))]) == ["now"]


def test_nothing_due_mid_meeting() -> None:
    assert _kinds([_meeting(timedelta(minutes=-3))]) == []


def test_already_sent_is_not_due_again() -> None:
    m = _meeting(timedelta(minutes=4))
    sent = {waynext.notification_key(m, "soon")}
    assert _kinds([m], sent) == []


def test_rescheduled_meeting_is_due_again() -> None:
    old = _meeting(timedelta(minutes=-60))
    sent = {waynext.notification_key(old, "soon")}
    assert _kinds([_meeting(timedelta(minutes=4))], sent) == ["soon"]


# ── What is sent ──────────────────────────────────────────────────────────────


def test_soon_payload_is_normal_with_server_timeout() -> None:
    m = _meeting(timedelta(minutes=5))
    p = notification_payload(m, "soon", NOW)
    assert p.summary == "Standup"
    assert p.body.startswith("Starts in 5 min")
    assert p.urgency == 1
    assert p.expire_timeout == -1
    assert p.actions == ["copy", "Copy link", "open", "Open link"]


def test_soon_payload_counts_remaining_minutes() -> None:
    p = notification_payload(_meeting(timedelta(seconds=70)), "soon", NOW)
    assert p.body.startswith("Starts in 2 min")


def test_now_payload_is_critical_and_never_expires() -> None:
    p = notification_payload(_meeting(timedelta(0)), "now", NOW)
    assert p.body.startswith("Starting now")
    assert p.urgency == 2
    assert p.expire_timeout == 0


def test_no_conference_link_means_no_buttons() -> None:
    p = notification_payload(_meeting(timedelta(0), visio=None), "now", NOW)
    assert p.actions == []


# ── Buttons ───────────────────────────────────────────────────────────────────


def _notifier() -> tuple[MeetingNotifier, MagicMock, MagicMock]:
    copy_cb, open_cb = MagicMock(), MagicMock()
    n = MeetingNotifier(copy_cb, open_cb)
    n._urls[7] = "https://meet.example.org/abc"
    return n, copy_cb, open_cb


def test_copy_button_copies_link() -> None:
    n, copy_cb, open_cb = _notifier()
    n._on_action(7, "copy")
    copy_cb.assert_called_once_with("https://meet.example.org/abc")
    open_cb.assert_not_called()


def test_open_button_opens_link() -> None:
    n, copy_cb, open_cb = _notifier()
    n._on_action(7, "open")
    open_cb.assert_called_once_with("https://meet.example.org/abc")
    copy_cb.assert_not_called()


def test_action_for_unknown_notification_is_ignored() -> None:
    n, copy_cb, open_cb = _notifier()
    n._on_action(99, "open")
    copy_cb.assert_not_called()
    open_cb.assert_not_called()


def test_all_day_event_never_notifies() -> None:
    m = _meeting(timedelta(0))
    m.all_day = True
    assert _kinds([m]) == []


def test_failed_send_is_retried() -> None:
    n = MeetingNotifier(MagicMock(), MagicMock())
    n._proxy = MagicMock()
    n._proxy.call.side_effect = RuntimeError("no notification server")
    m = _meeting(timedelta(minutes=4))
    n.send(m, "soon", NOW)
    assert _kinds([m], n.sent) == ["soon"]

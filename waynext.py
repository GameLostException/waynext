#!/usr/bin/env python3
"""
waynext — Wayland GTK4 Google Calendar popup for waybar.

Shows upcoming meetings and colour-codes the waybar icon based on
whether the next meeting has attendees outside a configured domain.

Architecture:
    - GTK main thread: UI updates only, never blocks
    - CalWorker thread: all Google API network calls
    - Communication: worker → UI via GLib.idle_add()
    - IPC: Unix socket server (GLib.io_add_watch)

Subcommands:
    toggle   Show/hide popup (default)
    show     Show popup
    hide     Hide popup
    status   Print waybar JSON to stdout (used by waybar exec)
    reload   Re-read config and re-fetch calendar
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo  # noqa: F401 — available for future tz use

# ── Layer-shell preload ──────────────────────────────────────────────────────
# gtk4-layer-shell must be preloaded before GTK is imported.


def _find_layer_shell_lib() -> str | None:
    candidates = [
        "/usr/lib/libgtk4-layer-shell.so",
        "/usr/lib64/libgtk4-layer-shell.so",
        "/usr/lib/x86_64-linux-gnu/libgtk4-layer-shell.so",
        "/usr/local/lib/libgtk4-layer-shell.so",
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


_LAYER_SHELL_LIB = _find_layer_shell_lib()

if _LAYER_SHELL_LIB and _LAYER_SHELL_LIB not in os.environ.get("LD_PRELOAD", ""):
    os.execve(
        sys.executable,
        [sys.executable] + sys.argv,
        {
            **os.environ,
            "LD_PRELOAD": _LAYER_SHELL_LIB,
            "WAYLAND_DISPLAY": os.environ.get("WAYLAND_DISPLAY", "wayland-1"),
            "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"),
        },
    )

# ── GTK imports (after layer-shell preload) ──────────────────────────────────
# These imports must come after the LD_PRELOAD re-exec block above.


import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
gi.require_version("Adw", "1")

import yaml
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Gtk4LayerShell, Pango

# ── Logging ──────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [waynext] %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("waynext")

# ── Paths & constants ────────────────────────────────────────────────────────

APP_ID = "io.github.waynext"
CONFIG_DIR = Path.home() / ".config" / "waynext"
CONFIG_FILE = CONFIG_DIR / "config.yaml"
SOCKET_PATH = Path(f"/tmp/waynext-{os.getuid()}.sock")  # nosec B108 — UID-scoped IPC socket in /tmp is intentional

SCOPES = ["https://www.googleapis.com/auth/calendar.readonly"]
CACHE_TTL_SEC = 300  # re-fetch Google Calendar at most once every 5 minutes
POLL_INTERVAL_S = 120  # background re-fetch timer interval (2 minutes)
POPUP_WIDTH = 320
MARGIN_TOP = 0

# ── OAuth client secret ───────────────────────────────────────────────────────
# Never committed to git — only client_secret.template.json is tracked.
#
# To set up authentication:
#   cp client_secret.template.json ~/.config/waynext/client_secret.json
#   Fill in client_id and client_secret from your Google Cloud project.
#   Then click "Sign in with Google" in the waynext settings panel.
#
# The refresh token is stored in TOKEN_FILE after first auth and reused
# automatically. It grants read-only calendar access and can be revoked
# at any time via https://myaccount.google.com/permissions
#
# See README.md § Authentication for full step-by-step instructions.
CLIENT_SECRET_FILE = CONFIG_DIR / "client_secret.json"
TOKEN_FILE = CONFIG_DIR / "token.json"

# Visio provider patterns → Nerd Font icons
VISIO_PATTERNS: list[tuple[str, str]] = [
    (r"meet\.google\.com", "Meet"),
    (r"zoom\.us", "Zoom"),
    (r"teams\.microsoft\.com", "Teams"),
    (r"webex\.com|whereby\.com|bluejeans\.com", "Video"),
]
VISIO_URL_RE = re.compile(r"https?://[^\s\"'<>]+")

# ── Default config ────────────────────────────────────────────────────────────

DEFAULT_CONFIG: dict = {
    "lookahead_hours": 4,
    "refresh_interval_min": 2,
    "internal_domain": "@example.com",
    "colours": {
        "no_meetings": "#3daee9",
        "internal_only": "#f0a500",
        "has_externals": "#cc3333",
        "not_configured": "#888888",
    },
}

# ── Data classes ──────────────────────────────────────────────────────────────


@dataclass
class Meeting:
    event_id: str
    summary: str
    start: datetime
    end: datetime
    html_link: str
    attendees: list[dict] = field(default_factory=list)
    visio_url: str | None = None
    visio_icon: str = "Video"
    all_day: bool = False


@dataclass
class CalState:
    status: str = "not_configured"  # not_configured | ok | error
    account: str = ""
    meetings: list[Meeting] = field(default_factory=list)
    fetched_at: float = 0.0


# ── Config helpers ────────────────────────────────────────────────────────────


def load_config() -> dict:
    """Load config.yaml, filling missing keys with defaults."""
    if not CONFIG_FILE.exists():
        return _deep_merge(DEFAULT_CONFIG, {})
    try:
        with CONFIG_FILE.open() as f:
            data = yaml.safe_load(f) or {}
        return _deep_merge(DEFAULT_CONFIG, data)
    except Exception as e:
        log.warning("Failed to load config: %s — using defaults", e)
        return _deep_merge(DEFAULT_CONFIG, {})


def save_config(cfg: dict) -> None:
    """Write config atomically."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_FILE.with_suffix(".yaml.tmp")
    with tmp.open("w") as f:
        yaml.dump(cfg, f, default_flow_style=False, allow_unicode=True)
    tmp.rename(CONFIG_FILE)


def _deep_merge(base: dict, override: dict) -> dict:
    result = dict(base)
    for k, v in override.items():
        if k in result and isinstance(result[k], dict) and isinstance(v, dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = v
    return result


# ── Calendar business logic ───────────────────────────────────────────────────


def extract_visio(event: dict) -> tuple[str | None, str]:
    """Return (url, icon) for first visio link found, or (None, greyed icon).

    Priority:
    1. conferenceData.entryPoints — covers Teams, Meet, Zoom added via calendar
    2. hangoutLink — Google Meet shortcut field
    3. location field URL scan
    4. description field URL scan
    """
    # 1. conferenceData entryPoints
    for ep in event.get("conferenceData", {}).get("entryPoints", []):
        if ep.get("entryPointType") == "video":
            url = ep.get("uri", "")
            if url:
                for pattern, icon in VISIO_PATTERNS:
                    if re.search(pattern, url):
                        return url, icon
                return url, "Video"

    # 2. hangoutLink
    if event.get("hangoutLink"):
        url = event["hangoutLink"]
        for pattern, icon in VISIO_PATTERNS:
            if re.search(pattern, url):
                return url, icon
        return url, "Meet"

    # 3 & 4. Scan location then description
    candidates: list[str] = []
    if event.get("location"):
        candidates.append(event["location"])
    if event.get("description"):
        candidates.append(event["description"])

    for text in candidates:
        for url in VISIO_URL_RE.findall(text):
            for pattern, icon in VISIO_PATTERNS:
                if re.search(pattern, url):
                    return url, icon
    return None, "Video"


def is_declined(event: dict) -> bool:
    """Return True if the authenticated user declined this event."""
    for a in event.get("attendees", []):
        if a.get("self") and a.get("responseStatus") == "declined":
            return True
    return False


def _next_upcoming(meetings: list[Meeting]) -> Meeting | None:
    """Return the first meeting that hasn't started yet."""
    now = datetime.now(timezone.utc)
    for m in meetings:
        if (m.start - now).total_seconds() > 0:
            return m
    return None


def classify_next_meeting(meetings: list[Meeting], domain: str) -> str:
    """Return waybar CSS class based on next upcoming meeting's attendees."""
    m = _next_upcoming(meetings)
    if m is None:
        return "blue"
    if not m.attendees:
        return "orange"
    external = [
        a
        for a in m.attendees
        if domain not in a.get("email", "")
        and not a.get("self")
        and not a.get("resource")
        and a.get("responseStatus") != "declined"
    ]
    return "red" if external else "orange"


def minutes_label(meetings: list[Meeting]) -> str:
    """Return minutes until next upcoming meeting, e.g. '7m'.

    Returns '1m' when 60–119 seconds away, '0m' when < 60 seconds away.
    Returns '' when nothing is upcoming.
    """
    m = _next_upcoming(meetings)
    if m is None:
        return ""
    now = datetime.now(timezone.utc)
    mins = int((m.start - now).total_seconds() / 60)
    return f"{mins}m"  # mins==0 means < 1 min away → show "0m"


def is_imminent(meetings: list[Meeting]) -> bool:
    """Return True when the next meeting is less than 2 minutes away.

    Triggers the pulse animation when the label shows '1m' or '0m'.
    """
    m = _next_upcoming(meetings)
    if m is None:
        return False
    secs = (m.start - datetime.now(timezone.utc)).total_seconds()
    return 0 < secs < 120


# ── Desktop notifications (SPEC.md §13) ───────────────────────────────────────

NOTIFY_SOON_S = 5 * 60  # "soon" notification this long before start
NOTIFY_NOW_GRACE_S = 2 * 60  # "now" notification only this long after start
NOTIFY_CHECK_S = 10  # how often due notifications are checked


@dataclass
class NotificationPayload:
    summary: str
    body: str
    actions: list[str]
    urgency: int  # 1 = normal, 2 = critical
    expire_timeout: int  # -1 = server default, 0 = never


def notification_key(m: Meeting, kind: str) -> str:
    """Identify one notification; a moved meeting gets a new key."""
    return f"{m.event_id}|{m.start.isoformat()}|{kind}"


def due_notifications(
    meetings: list[Meeting], now: datetime, sent: set[str]
) -> list[tuple[Meeting, str]]:
    """Return (meeting, kind) pairs to notify now; kind is 'soon' or 'now'."""
    due = []
    for m in meetings:
        if m.all_day:
            continue
        secs = (m.start - now).total_seconds()
        if 0 < secs <= NOTIFY_SOON_S:
            kind = "soon"
        elif -NOTIFY_NOW_GRACE_S < secs <= 0:
            kind = "now"
        else:
            continue
        if notification_key(m, kind) not in sent:
            due.append((m, kind))
    return due


def notification_payload(m: Meeting, kind: str, now: datetime) -> NotificationPayload:
    """Build the notification for one meeting."""
    at = m.start.astimezone().strftime("%H:%M")
    actions = ["copy", "Copy link", "open", "Open link"] if m.visio_url else []
    if kind == "now":
        return NotificationPayload(m.summary, f"Starting now · {at}", actions, 2, 0)
    mins = -(-int((m.start - now).total_seconds()) // 60)  # round up
    return NotificationPayload(m.summary, f"Starts in {mins} min · {at}", actions, 1, -1)


def waybar_json(state: CalState, cfg: dict) -> str:
    """Produce the JSON line waybar reads from exec."""
    if state.status == "not_configured" or state.status == "error":
        css_class = "grey"
    else:
        css_class = classify_next_meeting(state.meetings, cfg["internal_domain"])
    label = minutes_label(state.meetings) if state.status == "ok" else ""
    text = f"󰃭 {label}" if label else "󰃭"
    # Append "-imminent" suffix when < 2 min away so waybar can animate the widget.
    # Waybar 0.15 does not split space-separated classes, so we use a compound
    # single class (e.g. "orange-imminent") matched by a single CSS rule.
    if state.status == "ok" and is_imminent(state.meetings):
        css_class = f"{css_class}-imminent"
    return json.dumps({"text": text, "class": css_class, "tooltip": ""}, ensure_ascii=False)


# ── Google Calendar worker ────────────────────────────────────────────────────


class CalWorker:
    """Background thread for Google Calendar API calls."""

    def __init__(self, on_update: Callable[[CalState], None]) -> None:
        self._on_update = on_update
        self._state = CalState()
        self._lock = threading.Lock()
        self._cfg: dict = load_config()

    def reload_config(self) -> None:
        with self._lock:
            self._cfg = load_config()

    def get_state(self) -> CalState:
        with self._lock:
            return self._state

    def fetch(self) -> None:
        """Fetch events in a background thread and post result to GTK."""
        threading.Thread(target=self._do_fetch, daemon=True).start()

    def authenticate(self, on_done: Callable[[bool, str], None]) -> None:
        """Run OAuth flow in a background thread.

        on_done(success: bool, message: str) is called on the GTK thread when done.
        """

        def _do() -> None:
            try:
                _service, account = self._build_service()
                GLib.idle_add(lambda: (on_done(True, account), False)[1])
                # Immediately fetch events now that we're authed
                self._do_fetch()
            except FileNotFoundError:
                GLib.idle_add(
                    lambda: (
                        on_done(
                            False, "client_secret.json not found — see README § Authentication"
                        ),
                        False,
                    )[1]
                )
            except Exception as e:
                msg = str(e)
                GLib.idle_add(lambda: (on_done(False, msg), False)[1])

        threading.Thread(target=_do, daemon=True).start()

    def fetch_if_stale(self) -> None:
        with self._lock:
            age = time.time() - self._state.fetched_at
            ttl = int(self._cfg.get("refresh_interval_min", 2)) * 60
        if age > ttl:
            self.fetch()

    # ── Internal ──────────────────────────────────────────────────────────────

    def _do_fetch(self) -> None:
        try:
            service, account = self._build_service()
        except FileNotFoundError:
            new_state = CalState(status="not_configured")
            self._post(new_state)
            return
        except Exception as e:
            log.error("Auth error: %s", e)
            new_state = CalState(status="error", account="Auth error")
            self._post(new_state)
            return

        with self._lock:
            cfg = dict(self._cfg)

        try:
            meetings = self._fetch_events(service, cfg)
        except Exception as e:
            log.error("Calendar fetch error: %s", e)
            new_state = CalState(status="error", account=account)
            self._post(new_state)
            return

        new_state = CalState(
            status="ok",
            account=account,
            meetings=meetings,
            fetched_at=time.time(),
        )
        self._post(new_state)

    def _build_service(self):  # type: ignore[return]
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build

        creds: Credentials | None = None

        if TOKEN_FILE.exists():
            creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)

        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            else:
                if not CLIENT_SECRET_FILE.exists():
                    raise FileNotFoundError(
                        f"client_secret.json not found at {CLIENT_SECRET_FILE}\n"
                        f"Copy client_secret.template.json → {CLIENT_SECRET_FILE} "
                        f"and fill in your client_id and client_secret."
                    )
                # Ensure browser-related env vars are set — the daemon may have
                # been started with a stripped environment (nohup, systemd, etc.)
                # without WAYLAND_DISPLAY or DISPLAY, which prevents xdg-open
                # from finding a browser.
                os.environ.setdefault("WAYLAND_DISPLAY", "wayland-1")
                os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
                os.environ.setdefault(
                    "DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{os.getuid()}/bus"
                )
                flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET_FILE), SCOPES)
                creds = flow.run_local_server(port=0, open_browser=True)

            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            TOKEN_FILE.write_text(creds.to_json())

        service = build("calendar", "v3", credentials=creds)

        # Resolve account email
        try:
            me = service.calendars().get(calendarId="primary").execute()
            account = me.get("id", "")
        except Exception:
            account = ""

        return service, account

    def _fetch_events(self, service, cfg: dict) -> list[Meeting]:
        now = datetime.now(timezone.utc)
        end = now + timedelta(hours=cfg["lookahead_hours"])

        result = (
            service.events()
            .list(
                calendarId="primary",
                timeMin=now.isoformat(),
                timeMax=end.isoformat(),
                singleEvents=True,
                orderBy="startTime",
                fields="items(id,summary,start,end,attendees,hangoutLink,location,description,htmlLink,conferenceData)",
            )
            .execute()
        )

        meetings: list[Meeting] = []
        for ev in result.get("items", []):
            if is_declined(ev):
                continue

            start_raw = ev.get("start", {})
            end_raw = ev.get("end", {})

            start = _parse_dt(start_raw)
            end_dt = _parse_dt(end_raw)
            if start is None:
                continue
            ev_end: datetime = end_dt if end_dt is not None else start

            visio_url, visio_icon = extract_visio(ev)

            meetings.append(
                Meeting(
                    event_id=ev.get("id", ""),
                    summary=ev.get("summary", "(No title)"),
                    start=start,
                    end=ev_end,
                    html_link=ev.get("htmlLink", ""),
                    attendees=ev.get("attendees", []),
                    visio_url=visio_url,
                    visio_icon=visio_icon,
                    all_day="dateTime" not in start_raw,
                )
            )

        return meetings

    def _post(self, state: CalState) -> None:
        with self._lock:
            self._state = state
        # Write state file for the waybar exec subcommand (cmd_status).
        # Runs in the worker thread — write atomically to avoid partial reads.
        try:
            state_file = Path(f"/tmp/waynext-state-{os.getuid()}.json")  # nosec B108 — UID-scoped state file
            payload = {
                "status": state.status,
                "account": state.account,
                "meetings": [
                    {
                        "id": m.event_id,
                        "summary": m.summary,
                        "start": m.start.isoformat(),
                        "html_link": m.html_link,
                        "attendees": m.attendees,
                    }
                    for m in state.meetings
                ],
            }
            tmp = state_file.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False))
            tmp.rename(state_file)
        except Exception as e:
            log.warning("Failed to write state file: %s", e)
        GLib.idle_add(lambda: (self._on_update(state), False)[1])


def _parse_dt(raw: dict) -> datetime | None:
    """Parse a Calendar API start/end dict to datetime."""
    if "dateTime" in raw:
        dt = datetime.fromisoformat(raw["dateTime"])
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    if "date" in raw:
        # All-day event — treat as midnight UTC
        d = datetime.fromisoformat(raw["date"])
        return d.replace(tzinfo=timezone.utc)
    return None


# ── GTK4 popup window ─────────────────────────────────────────────────────────

CSS = """
/* Transparent window surface — Adwaita adds .background class which must be
   explicitly overridden to allow the inner box border-radius to show through */
window,
window.background,
.wn-transparent {
    background-color: transparent;
    background-image: none;
}

.wn-main {
    background-color: @window_bg_color;
    border-radius: 8px;
}
.wn-status-row {
    padding: 8px 12px;
    border-bottom: 1px solid alpha(@borders, 0.5);
}
.wn-status-dot-ok     { color: #57c75a; font-size: 16px; }
.wn-status-dot-error  { color: #cc3333; font-size: 16px; }
.wn-status-dot-none   { color: #888888; font-size: 16px; }
.wn-status-text {
    font-size: 12px;
    color: @dim-label-color;
}
.wn-gear-btn {
    padding: 2px 4px;
    border-radius: 4px;
    min-width: 0;
    min-height: 0;
    font-size: 16px;
}
.wn-meeting-row {
    padding: 7px 12px;
    border-bottom: 1px solid alpha(@borders, 0.3);
}
.wn-meeting-row:hover {
    background-color: alpha(@accent_bg_color, 0.12);
}
.wn-meeting-left-btn {
    padding: 0;
    border-radius: 0;
}
.wn-meeting-left-btn:hover {
    background-color: alpha(@accent_bg_color, 0.15);
}
.wn-meeting-time {
    font-size: 12px;
    font-weight: bold;
    color: #81a2be;
    min-width: 42px;
}
.wn-meeting-topic {
    font-size: 12px;
    color: #c5c8c6;
}
.wn-meeting-topic-orange { color: #f0a500; }
.wn-meeting-topic-red    { color: #cc3333; }
.wn-visio-btn {
    padding: 0 4px;
    min-width: 0;
    min-height: 0;
    border-radius: 4px;
    font-size: 16px;
}
.wn-visio-btn-grey { color: alpha(#c5c8c6, 0.3); }
.wn-empty-label {
    padding: 14px 12px;
    font-size: 12px;
    color: @dim-label-color;
    font-style: italic;
}
.wn-settings-panel {
    padding: 10px 12px 6px 12px;
}
.wn-settings-label {
    font-size: 12px;
    color: @dim-label-color;
    min-width: 140px;
}
.wn-settings-btns {
    padding: 6px 12px 10px 12px;
    border-top: 1px solid alpha(@borders, 0.4);
}
.wn-auth-section {
    padding: 8px 12px;
    border-bottom: 1px solid alpha(@borders, 0.4);
}
.wn-auth-status {
    font-size: 11px;
    color: @dim-label-color;
    font-style: italic;
}
.wn-auth-status-ok    { color: #57c75a; font-style: normal; }
.wn-auth-status-error { color: #cc3333; font-style: normal; }
"""


# ── Browser focus helpers ─────────────────────────────────────────────────────


def _hypr_socket2_path() -> str | None:
    """Resolve the Hyprland event socket2 path."""
    uid = os.getuid()
    base = Path(f"/run/user/{uid}/hypr")
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
    if sig:
        candidate = base / sig / ".socket2.sock"
        if candidate.exists():
            return str(candidate)
    try:
        dirs = sorted(
            (d for d in base.iterdir() if d.is_dir()),
            key=lambda d: d.stat().st_mtime,
            reverse=True,
        )
        for d in dirs:
            c = d / ".socket2.sock"
            if c.exists():
                return str(c)
    except Exception:
        pass
    return None


def _browser_addrs_before(browser_class: str) -> set[str]:
    """
    Return the set of raw (no-0x) addresses of all current browser windows.
    Called before xdg-open so we can match urgent/windowtitle events that
    carry addresses without the 0x prefix.
    """
    try:
        r = subprocess.run(
            ["hyprctl", "clients", "-j"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        return {
            c["address"].removeprefix("0x")
            for c in json.loads(r.stdout)
            if browser_class.lower() in (c.get("class") or "").lower()
        }
    except Exception:
        return set()


def _wait_for_browser_activation(
    browser_class: str, known_before: set[str], timeout_s: float
) -> str:
    """
    Subscribe to the Hyprland event socket and wait for the browser to signal
    it received the URL after xdg-open is called.

    Chrome does NOT emit activewindow when opening a URL in an existing window.
    Instead it emits:
      urgent>>addr        — immediately when the new tab opens
      windowtitle>>addr   — when the page title updates (fallback)

    Both carry the raw address without 0x prefix. We match against
    known_before (browser addresses snapshotted before xdg-open).

    For a brand-new browser window, openwindow>>addr,ws,class,title fires.

    Returns "0x<addr>" to pass to focuswindow, or "" on timeout.
    focuswindow address: is display-agnostic — it follows the window to
    whatever monitor/workspace it lives on.
    """
    import select as _select

    sock_path = _hypr_socket2_path()
    if not sock_path:
        log.warning("Hyprland socket2 not found — cannot watch for browser activation")
        return ""

    deadline = time.monotonic() + timeout_s
    buf = ""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.connect(sock_path)
            s.setblocking(False)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                ready, _, _ = _select.select([s], [], [], remaining)
                if not ready:
                    break
                chunk = s.recv(4096).decode("utf-8", errors="replace")
                if not chunk:
                    break
                buf += chunk
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)

                    # openwindow>>addr,ws,class,title — new window
                    if line.startswith("openwindow>>"):
                        parts = line[len("openwindow>>") :].split(",", 3)
                        if len(parts) >= 3 and browser_class.lower() in parts[2].lower():
                            addr_raw = parts[0]
                            addr = addr_raw if addr_raw.startswith("0x") else f"0x{addr_raw}"
                            log.info("openwindow: addr=%s", addr)
                            return addr

                    # urgent>>addr — browser requests attention for new tab (primary)
                    elif line.startswith("urgent>>"):
                        addr_raw = line[len("urgent>>") :].strip()
                        if addr_raw in known_before:
                            log.info("urgent from browser: addr=%s", addr_raw)
                            return f"0x{addr_raw}"

                    # windowtitle>>addr — title update on browser window (fallback)
                    elif line.startswith("windowtitle>>"):
                        addr_raw = line[len("windowtitle>>") :].strip()
                        if addr_raw in known_before:
                            log.info("windowtitle from browser: addr=%s", addr_raw)
                            return f"0x{addr_raw}"

    except Exception as e:
        log.warning("socket watch error: %s", e)
    return ""


class MeetingNotifier:
    """Sends meeting notifications over D-Bus and handles their buttons."""

    def __init__(self, copy_link: Callable[[str], None], open_link: Callable[[str], None]) -> None:
        self._copy_link = copy_link
        self._open_link = open_link
        self._urls: dict[int, str] = {}  # notification id → conference URL
        self.sent: set[str] = set()
        self._proxy = None  # connected on first send

    def _connect(self):  # type: ignore[no-untyped-def]
        if self._proxy is None:
            self._proxy = Gio.DBusProxy.new_for_bus_sync(
                Gio.BusType.SESSION,
                Gio.DBusProxyFlags.NONE,
                None,
                "org.freedesktop.Notifications",
                "/org/freedesktop/Notifications",
                "org.freedesktop.Notifications",
                None,
            )
            self._proxy.connect("g-signal", self._on_signal)
        return self._proxy

    def send(self, m: Meeting, kind: str, now: datetime) -> None:
        key = notification_key(m, kind)
        self.sent.add(key)  # added now so the next tick doesn't resend while in flight
        p = notification_payload(m, kind, now)
        args = GLib.Variant(
            "(susssasa{sv}i)",
            (
                "waynext",
                0,
                "appointment-soon",
                p.summary,
                p.body,
                p.actions,
                {"urgency": GLib.Variant("y", p.urgency)},
                p.expire_timeout,
            ),
        )

        def _done(proxy, result) -> None:  # type: ignore[no-untyped-def]
            try:
                (nid,) = proxy.call_finish(result).unpack()
            except Exception as e:
                log.error("notification failed: %s", e)
                self.sent.discard(key)  # retry on the next tick
                return
            if m.visio_url:
                self._urls[nid] = m.visio_url

        try:
            self._connect().call("Notify", args, Gio.DBusCallFlags.NONE, -1, None, _done)
            log.info("notification sent: %s (%s)", m.summary, kind)
        except Exception as e:
            log.error("notification failed: %s", e)
            self.sent.discard(key)  # retry on the next tick

    def _on_signal(self, _proxy, _sender, signal: str, params) -> None:  # type: ignore[no-untyped-def]
        if signal == "ActionInvoked":
            nid, action = params.unpack()
            self._on_action(nid, action)
        elif signal == "NotificationClosed":
            nid, _reason = params.unpack()
            self._urls.pop(nid, None)

    def _on_action(self, nid: int, action: str) -> None:
        url = self._urls.get(nid)
        if url is None:
            return
        if action == "copy":
            self._copy_link(url)
        elif action == "open":
            self._open_link(url)


class WayNextWindow(Gtk.Window):
    """GTK4 popup window for waynext."""

    def __init__(self) -> None:
        super().__init__()
        self._cfg: dict = load_config()
        self._settings_open = False
        self._settings_draft: dict = {}

        self._setup_layer_shell()
        self._setup_css()
        self._build_ui()

        self._cal_state = CalState()
        self._notifier = MeetingNotifier(self._copy_to_clipboard, self._open_url)
        GLib.timeout_add_seconds(NOTIFY_CHECK_S, self._check_notifications)

        self._cal = CalWorker(on_update=self._on_cal_update)
        self._cal.fetch()

    # ── Layer shell ───────────────────────────────────────────────────────────

    def _setup_layer_shell(self) -> None:
        Gtk4LayerShell.init_for_window(self)
        Gtk4LayerShell.set_layer(self, Gtk4LayerShell.Layer.OVERLAY)
        Gtk4LayerShell.set_namespace(self, "waynext")
        Gtk4LayerShell.set_anchor(self, Gtk4LayerShell.Edge.TOP, True)
        Gtk4LayerShell.set_anchor(self, Gtk4LayerShell.Edge.RIGHT, True)
        Gtk4LayerShell.set_margin(self, Gtk4LayerShell.Edge.TOP, MARGIN_TOP)
        Gtk4LayerShell.set_margin(self, Gtk4LayerShell.Edge.RIGHT, self._calc_margin_right())
        Gtk4LayerShell.set_keyboard_mode(self, Gtk4LayerShell.KeyboardMode.NONE)
        self.set_default_size(POPUP_WIDTH, -1)
        self.set_decorated(False)

    def _calc_margin_right(self) -> int:
        """Return right margin so the popup sits flush against the right edge of the bar.

        We anchor to the RIGHT edge with a small fixed margin — the calendar
        icon is always near the right end of the bar, so the popup should
        always appear at the top-right of the monitor.
        """
        return 4

    # ── CSS ───────────────────────────────────────────────────────────────────

    def _setup_css(self) -> None:
        provider = Gtk.CssProvider()
        provider.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_USER,
        )

    # ── UI construction ───────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        self.set_decorated(False)
        self.set_resizable(False)

        self.set_decorated(False)
        self.add_css_class("wn-transparent")

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.add_css_class("wn-main")
        outer.set_overflow(Gtk.Overflow.HIDDEN)  # clip children to border-radius
        self.set_child(outer)

        # Status row
        outer.append(self._build_status_row())

        # Meeting list (scrollable)
        self._list_box = Gtk.ListBox()
        self._list_box.set_selection_mode(Gtk.SelectionMode.NONE)
        self._list_box.add_css_class("wn-meeting-list")
        outer.append(self._list_box)

        # Settings panel (Revealer)
        self._settings_revealer = Gtk.Revealer()
        self._settings_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self._settings_revealer.set_transition_duration(150)
        outer.append(self._settings_revealer)

        # Auto-hide on mouse leave (mirrors wayblue behaviour)
        motion = Gtk.EventControllerMotion()
        motion.connect("enter", lambda *_: self._cancel_hide())
        motion.connect("leave", lambda *_: self._schedule_hide())
        self.add_controller(motion)

        self._poll_timer_id: int | None = None
        self._imminent_timer_id: int = 0
        self._hide_timer_id: int = 0

    def _build_status_row(self) -> Gtk.Box:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        row.add_css_class("wn-status-row")

        self._status_dot = Gtk.Label(label="●")
        self._status_dot.add_css_class("wn-status-dot-none")
        row.append(self._status_dot)

        self._status_label = Gtk.Label(label="Not configured")
        self._status_label.add_css_class("wn-status-text")
        self._status_label.set_hexpand(True)
        self._status_label.set_xalign(0)
        self._status_label.set_ellipsize(Pango.EllipsizeMode.END)
        row.append(self._status_label)

        gear_btn = Gtk.Button(label="⚙")
        gear_btn.add_css_class("wn-gear-btn")
        gear_btn.add_css_class("flat")
        gear_btn.connect("clicked", self._toggle_settings)
        row.append(gear_btn)

        help_btn = Gtk.Button(label="?")
        help_btn.add_css_class("wn-gear-btn")
        help_btn.add_css_class("flat")
        help_btn.connect("clicked", lambda _: self._open_help())
        row.append(help_btn)

        return row

    def _build_meeting_row(self, m: Meeting, domain: str) -> Gtk.ListBoxRow:
        lbr = Gtk.ListBoxRow()
        lbr.add_css_class("wn-meeting-row")

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)

        local_time = m.start.astimezone().strftime("%H:%M")

        # ── Meeting row: two buttons side by side ────────────────────────────
        # Left button (time + topic) → opens Google Calendar event
        # Right button (visio label) → opens meeting link
        # Using two separate Buttons avoids all GTK4 gesture propagation issues.

        left_btn = Gtk.Button()
        left_btn.add_css_class("flat")
        left_btn.add_css_class("wn-meeting-left-btn")
        left_btn.set_hexpand(True)
        left_btn.connect("clicked", lambda _b, link=m.html_link: self._open_url(link))

        left_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)

        time_lbl = Gtk.Label(label=local_time)
        time_lbl.add_css_class("wn-meeting-time")
        left_box.append(time_lbl)

        topic_lbl = Gtk.Label(label=m.summary)
        topic_lbl.add_css_class("wn-meeting-topic")
        # Colour title by attendee classification — matches waybar icon logic
        colour = classify_next_meeting([m], domain)
        if colour == "red":
            topic_lbl.add_css_class("wn-meeting-topic-red")
        elif colour == "orange":
            topic_lbl.add_css_class("wn-meeting-topic-orange")
        topic_lbl.add_css_class("wn-meeting-topic")
        topic_lbl.set_hexpand(True)
        topic_lbl.set_xalign(0)
        topic_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        left_box.append(topic_lbl)

        left_btn.set_child(left_box)
        box.append(left_btn)

        # Visio open button — 󰕧 phone-in-talk icon
        visio_btn = Gtk.Button(label="󰕧")
        visio_btn.add_css_class("wn-visio-btn")
        visio_btn.add_css_class("flat")
        # Copy-to-clipboard button — 󰆏 content-copy icon
        copy_btn = Gtk.Button(label="󰆏")
        copy_btn.add_css_class("wn-visio-btn")
        copy_btn.add_css_class("flat")
        if m.visio_url:
            visio_btn.connect("clicked", lambda _b, url=m.visio_url: self._open_url(url))
            copy_btn.connect("clicked", lambda _b, url=m.visio_url: self._copy_to_clipboard(url))
        else:
            for btn in (visio_btn, copy_btn):
                btn.add_css_class("wn-visio-btn-grey")
                btn.set_sensitive(False)
        box.append(visio_btn)
        box.append(copy_btn)

        lbr.set_child(box)
        lbr.set_activatable(False)
        lbr.set_can_focus(False)

        return lbr

    # ── Settings panel ────────────────────────────────────────────────────────

    def _toggle_settings(self, _btn: Gtk.Button) -> None:
        if self._settings_open:
            self._close_settings(save=False)
        else:
            self._open_settings()

    def _open_settings(self) -> None:
        self._settings_open = True
        self._settings_draft = _deep_merge(self._cfg, {})

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        # ── Google Account section ────────────────────────────────────────────
        auth_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        auth_box.add_css_class("wn-auth-section")

        auth_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)

        auth_title = Gtk.Label(label="Google Account")
        auth_title.add_css_class("wn-settings-label")
        auth_title.set_xalign(0)
        auth_title.set_hexpand(True)
        auth_header.append(auth_title)

        self._auth_btn = Gtk.Button(label="Sign in with Google")
        self._auth_btn.add_css_class("suggested-action")
        self._auth_btn.connect("clicked", self._on_auth_click)
        auth_header.append(self._auth_btn)

        auth_box.append(auth_header)

        # Auth status line — shows current account or error
        self._auth_status_lbl = Gtk.Label()
        self._auth_status_lbl.set_xalign(0)
        self._auth_status_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._auth_status_lbl.add_css_class("wn-auth-status")
        state = self._cal.get_state()
        if state.status == "ok" and state.account:
            self._auth_status_lbl.set_text(f"Signed in as {state.account}")
            self._auth_status_lbl.remove_css_class("wn-auth-status-error")
            self._auth_status_lbl.add_css_class("wn-auth-status-ok")
            self._auth_btn.set_label("Re-authenticate")
        elif state.status == "error":
            self._auth_status_lbl.set_text(state.account or "Auth error")
            self._auth_status_lbl.remove_css_class("wn-auth-status-ok")
            self._auth_status_lbl.add_css_class("wn-auth-status-error")
        else:
            self._auth_status_lbl.set_text(
                "Not signed in — place client_secret.json in ~/.config/waynext/"
            )
        auth_box.append(self._auth_status_lbl)

        outer.append(auth_box)

        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        panel.add_css_class("wn-settings-panel")

        def _row(label_text: str, widget: Gtk.Widget) -> Gtk.Box:
            r = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            lbl = Gtk.Label(label=label_text)
            lbl.add_css_class("wn-settings-label")
            lbl.set_xalign(0)
            r.append(lbl)
            r.append(widget)
            return r

        # Lookahead hours
        spin = Gtk.SpinButton()
        spin.set_adjustment(
            Gtk.Adjustment(
                value=self._cfg["lookahead_hours"],
                lower=1,
                upper=24,
                step_increment=1,
            )
        )
        spin.connect(
            "value-changed",
            lambda w: self._settings_draft.update({"lookahead_hours": int(w.get_value())}),
        )
        panel.append(_row("Lookahead (hours)", spin))

        # Refresh interval
        max_refresh = self._cfg["lookahead_hours"] * 60
        refresh_spin = Gtk.SpinButton()
        refresh_spin.set_adjustment(
            Gtk.Adjustment(
                value=self._cfg.get("refresh_interval_min", 2),
                lower=1,
                upper=max_refresh,
                step_increment=1,
            )
        )
        # Keep max in sync when lookahead changes
        spin.connect(
            "value-changed",
            lambda w, rs=refresh_spin: rs.set_adjustment(
                Gtk.Adjustment(
                    value=min(rs.get_value(), w.get_value() * 60),
                    lower=1,
                    upper=int(w.get_value()) * 60,
                    step_increment=1,
                )
            ),
        )
        refresh_spin.connect(
            "value-changed",
            lambda w: self._settings_draft.update({"refresh_interval_min": int(w.get_value())}),
        )
        panel.append(_row("Refresh interval (min)", refresh_spin))

        # Internal domain
        domain_entry = Gtk.Entry()
        domain_entry.set_text(self._cfg["internal_domain"])
        domain_entry.connect(
            "changed",
            lambda w: self._settings_draft.update({"internal_domain": w.get_text()}),
        )
        panel.append(_row("Internal domain", domain_entry))

        # Colour pickers
        colours = self._cfg["colours"]
        colour_fields = [
            ("no_meetings", "No meeting ahead"),
            ("internal_only", "Internal meeting"),
            ("has_externals", "External meeting"),
        ]
        for key, label_text in colour_fields:
            btn = Gtk.ColorButton()
            rgba = Gdk.RGBA()
            rgba.parse(colours[key])
            btn.set_rgba(rgba)
            btn.connect(
                "color-set",
                lambda w, k=key: self._settings_draft["colours"].update(
                    {k: self._rgba_to_hex(w.get_rgba())}
                ),
            )
            panel.append(_row(label_text, btn))

        outer.append(panel)

        # Cancel / Save buttons
        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_row.add_css_class("wn-settings-btns")
        btn_row.set_halign(Gtk.Align.END)

        cancel_btn = Gtk.Button(label="Cancel")
        cancel_btn.add_css_class("flat")
        cancel_btn.connect("clicked", lambda _: self._close_settings(save=False))
        btn_row.append(cancel_btn)

        save_btn = Gtk.Button(label="Save")
        save_btn.add_css_class("suggested-action")
        save_btn.connect("clicked", lambda _: self._close_settings(save=True))
        btn_row.append(save_btn)

        outer.append(btn_row)

        self._settings_revealer.set_child(outer)
        self._settings_revealer.set_reveal_child(True)
        # Hide meeting list while settings are open
        self._list_box.set_visible(False)

    def _on_auth_click(self, _btn: Gtk.Button) -> None:
        """Trigger OAuth flow in background thread."""
        self._auth_btn.set_label("Opening browser…")
        self._auth_btn.set_sensitive(False)
        self._auth_status_lbl.remove_css_class("wn-auth-status-ok")
        self._auth_status_lbl.remove_css_class("wn-auth-status-error")
        self._auth_status_lbl.add_css_class("wn-auth-status")
        self._auth_status_lbl.set_text("Waiting for browser consent…")

        def _on_done(success: bool, message: str) -> None:
            self._auth_btn.set_sensitive(True)
            if success:
                self._auth_btn.set_label("Re-authenticate")
                self._auth_status_lbl.remove_css_class("wn-auth-status-error")
                self._auth_status_lbl.add_css_class("wn-auth-status-ok")
                self._auth_status_lbl.set_text(f"Signed in as {message}")
            else:
                self._auth_btn.set_label("Sign in with Google")
                self._auth_status_lbl.remove_css_class("wn-auth-status-ok")
                self._auth_status_lbl.add_css_class("wn-auth-status-error")
                self._auth_status_lbl.set_text(f"Error: {message}")

        self._cal.authenticate(_on_done)

    def _close_settings(self, save: bool) -> None:
        self._settings_open = False
        self._settings_revealer.set_reveal_child(False)
        self._list_box.set_visible(True)

        if save:
            self._cfg = _deep_merge(self._cfg, self._settings_draft)
            save_config(self._cfg)
            self._cal.reload_config()
            self._cal.fetch()
            self._start_poll_timer()  # reschedule with new interval

    @staticmethod
    def _rgba_to_hex(rgba: Gdk.RGBA) -> str:
        r = int(rgba.red * 255)
        g = int(rgba.green * 255)
        b = int(rgba.blue * 255)
        return f"#{r:02x}{g:02x}{b:02x}"

    # ── Calendar update callback (GTK thread) ─────────────────────────────────

    def _check_notifications(self) -> bool:
        if self._cal_state.status == "ok":
            now = datetime.now(timezone.utc)
            for m, kind in due_notifications(self._cal_state.meetings, now, self._notifier.sent):
                self._notifier.send(m, kind, now)
        return True  # keep the timer running

    def _on_cal_update(self, state: CalState) -> None:
        self._cal_state = state
        self._refresh_status(state)
        self._refresh_meetings(state)
        self._schedule_imminent_signal(state)

    def _refresh_status(self, state: CalState) -> None:
        if state.status == "ok":
            self._status_dot.remove_css_class("wn-status-dot-none")
            self._status_dot.remove_css_class("wn-status-dot-error")
            self._status_dot.add_css_class("wn-status-dot-ok")
            if state.account:
                self._status_label.set_text(f"Connected as {state.account}")
            else:
                self._status_label.set_text("Connected")
        elif state.status == "error":
            self._status_dot.remove_css_class("wn-status-dot-none")
            self._status_dot.remove_css_class("wn-status-dot-ok")
            self._status_dot.add_css_class("wn-status-dot-error")
            self._status_label.set_text("Auth error")
        else:
            self._status_dot.remove_css_class("wn-status-dot-ok")
            self._status_dot.remove_css_class("wn-status-dot-error")
            self._status_dot.add_css_class("wn-status-dot-none")
            self._status_label.set_text("Not configured")

    def _refresh_meetings(self, state: CalState) -> None:
        # Clear existing rows
        while True:
            row = self._list_box.get_first_child()
            if row is None:
                break
            self._list_box.remove(row)

        if state.status != "ok":
            return

        if not state.meetings:
            lbr = Gtk.ListBoxRow()
            lbr.set_activatable(False)
            lbl = Gtk.Label(label=f"No meetings in the next {self._cfg['lookahead_hours']}h")
            lbl.add_css_class("wn-empty-label")
            lbr.set_child(lbl)
            self._list_box.append(lbr)
            return

        # Show at most 1 past/in-progress meeting (the current one),
        # then all upcoming meetings.
        now = datetime.now(timezone.utc)
        past = [m for m in state.meetings if (m.start - now).total_seconds() <= 0]
        upcoming = [m for m in state.meetings if (m.start - now).total_seconds() > 0]
        visible = past[-1:] + upcoming  # last past (current) + all future

        for m in visible:
            self._list_box.append(self._build_meeting_row(m, self._cfg["internal_domain"]))

    def _start_poll_timer(self) -> None:
        """Start (or restart) the background calendar poll timer from config."""
        if self._poll_timer_id is not None:
            GLib.source_remove(self._poll_timer_id)
        interval_s = int(self._cfg.get("refresh_interval_min", 2)) * 60

        def _tick() -> bool:
            self._cal.fetch_if_stale()
            return True

        self._poll_timer_id = GLib.timeout_add_seconds(interval_s, _tick)
        log.info("poll timer set to every %ds", interval_s)

    def _schedule_imminent_signal(self, state: CalState) -> None:
        """
        Schedule a one-shot GLib timer to send SIGRTMIN+1 to waybar exactly
        when the next meeting is 120s away (transitions into imminent state).

        waybar's custom/waynext module has signal:1 and interval:5, so the
        blink animation resets every 5s keeping it visually looping.

        Called on every calendar update so the timer is always fresh.
        """
        # Cancel any previously scheduled imminent timer
        if hasattr(self, "_imminent_timer_id") and self._imminent_timer_id:
            GLib.source_remove(self._imminent_timer_id)
            self._imminent_timer_id = 0

        if state.status != "ok":
            return

        m = _next_upcoming(state.meetings)
        if m is None:
            return

        secs_until = (m.start - datetime.now(timezone.utc)).total_seconds()
        delay_to_imminent = secs_until - 120
        if 0 < delay_to_imminent < 3600:

            def _fire_imminent() -> bool:
                log.info("imminent threshold reached — signalling waybar")
                subprocess.run(["pkill", "-RTMIN+1", "waybar"], capture_output=True)
                self._imminent_timer_id = 0
                # Signal again at start time to clear imminent class
                secs_left = (m.start - datetime.now(timezone.utc)).total_seconds()
                if 0 < secs_left < 120:

                    def _fire_start() -> bool:
                        subprocess.run(["pkill", "-RTMIN+1", "waybar"], capture_output=True)
                        return False

                    GLib.timeout_add_seconds(max(1, int(secs_left)), _fire_start)
                return False  # one-shot

            self._imminent_timer_id = GLib.timeout_add_seconds(
                max(1, int(delay_to_imminent)), _fire_imminent
            )
            log.info("imminent signal scheduled in %.0fs", delay_to_imminent)
        elif 0 < secs_until <= 120:
            # Already in imminent window — signal immediately
            subprocess.run(["pkill", "-RTMIN+1", "waybar"], capture_output=True)

    # ── Auto-hide ─────────────────────────────────────────────────────────────
    def _cancel_hide(self) -> None:
        """Cancel any pending mouse-leave auto-hide."""
        if self._hide_timer_id:
            GLib.source_remove(self._hide_timer_id)
            self._hide_timer_id = 0

    def _schedule_hide(self) -> None:
        """Schedule auto-hide 1000ms after mouse leaves the popup."""
        self._cancel_hide()
        self._hide_timer_id = GLib.timeout_add(500, self._do_hide)

    def _do_hide(self) -> None:
        self._cancel_hide()
        self.set_visible(False)
        if self._settings_open:
            self._close_settings(save=False)

    # ── Utilities ─────────────────────────────────────────────────────────────

    def _copy_to_clipboard(self, text: str) -> None:
        """Copy text to Wayland clipboard via wl-copy, fall back to xclip."""
        log.info("copy to clipboard: %s", text)

        def _do() -> None:
            try:
                subprocess.run(
                    ["wl-copy", text],
                    check=True,
                    timeout=3,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                log.info("copied via wl-copy")
            except (FileNotFoundError, subprocess.CalledProcessError):
                try:
                    proc = subprocess.Popen(
                        ["xclip", "-selection", "clipboard"],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    proc.communicate(input=text.encode(), timeout=3)
                    log.info("copied via xclip")
                except Exception as e:
                    log.error("clipboard copy failed: %s", e)

        threading.Thread(target=_do, daemon=True).start()

    def _open_help(self) -> None:
        """Render README.md to a temp HTML file and open it in the browser."""
        readme = Path(__file__).parent / "README.md"
        if not readme.exists():
            # Fallback: look relative to the installed binary
            readme = Path.home() / "Lab" / "waynext" / "README.md"
        if not readme.exists():
            log.warning("README.md not found for help page")
            return

        def _render() -> None:
            try:
                import tempfile

                import markdown  # type: ignore[import-untyped]

                md_text = readme.read_text(encoding="utf-8")
                body = markdown.markdown(
                    md_text,
                    extensions=["fenced_code", "tables", "toc"],
                )
                html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>WayNext — Help</title>
<style>
  body {{ font-family: sans-serif; max-width: 860px; margin: 2em auto;
         padding: 0 1em; background: #1d1f21; color: #c5c8c6; line-height: 1.6; }}
  h1, h2, h3 {{ color: #81a2be; border-bottom: 1px solid #373b41; padding-bottom: .3em; }}
  code {{ background: #282a2e; padding: .15em .4em; border-radius: 3px; font-size: .9em; }}
  pre {{ background: #282a2e; padding: 1em; border-radius: 5px; overflow-x: auto; }}
  pre code {{ background: none; padding: 0; }}
  a {{ color: #8abeb7; }}
  table {{ border-collapse: collapse; width: 100%; }}
  th, td {{ border: 1px solid #373b41; padding: .5em .8em; }}
  th {{ background: #282a2e; }}
</style>
</head>
<body>{body}</body>
</html>"""
                tmp = tempfile.NamedTemporaryFile(  # noqa: SIM115
                    suffix=".html", prefix="waynext-help-", delete=False, mode="w", encoding="utf-8"
                )
                with tmp:
                    tmp.write(html)
                tmp_path = tmp.name
                log.info("help HTML written to %s", tmp_path)

                def _open_help_url(p: str = tmp_path) -> bool:
                    self._open_url(f"file://{p}")
                    return False

                GLib.idle_add(_open_help_url)
            except Exception as e:
                log.error("help render failed: %s", e)

        threading.Thread(target=_render, daemon=True).start()

    def _open_url(self, url: str) -> None:
        log.info("_open_url: %s", url)

        # Build a clean environment — do NOT inherit from os.environ because
        # LD_PRELOAD=libgtk4-layer-shell.so is set and causes Firefox/Chrome
        # to crash with "gdk_display_manager_get() before gtk_init()".
        uid = os.getuid()
        clean_env = {
            "HOME": str(Path.home()),
            "USER": os.environ.get("USER", ""),
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "WAYLAND_DISPLAY": os.environ.get("WAYLAND_DISPLAY", "wayland-1"),
            "DISPLAY": os.environ.get("DISPLAY", ""),
            "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{uid}"),
            "XDG_SESSION_TYPE": os.environ.get("XDG_SESSION_TYPE", "wayland"),
            "XDG_CURRENT_DESKTOP": os.environ.get("XDG_CURRENT_DESKTOP", "Hyprland"),
            "XDG_SESSION_DESKTOP": os.environ.get("XDG_SESSION_DESKTOP", "Hyprland"),
            "DBUS_SESSION_BUS_ADDRESS": os.environ.get(
                "DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus"
            ),
            "MOZ_ENABLE_WAYLAND": "1",
        }
        clean_env = {k: v for k, v in clean_env.items() if v}

        def _launch() -> None:
            try:
                # Derive browser window class from xdg-settings (browser-agnostic).
                try:
                    desktop_file = subprocess.run(
                        ["xdg-settings", "get", "default-web-browser"],
                        capture_output=True,
                        text=True,
                        timeout=2,
                    ).stdout.strip()
                    browser_class = desktop_file.removesuffix(".desktop")
                except Exception:
                    browser_class = ""

                # Snapshot existing browser window addresses before opening so
                # the socket watcher can match urgent/windowtitle events.
                known_before = _browser_addrs_before(browser_class) if browser_class else set()

                subprocess.Popen(
                    ["xdg-open", url],
                    env=clean_env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                log.info("xdg-open launched")

                if not browser_class:
                    log.info("no browser class detected — skipping focus")
                    return

                # Wait for the browser to signal it received the URL.
                # Event-driven via Hyprland socket — no polling, no sleep.
                # Timeout of 4s is a pure safety net.
                addr = _wait_for_browser_activation(browser_class, known_before, timeout_s=4.0)

                if addr:
                    # focuswindow address: follows the window to its monitor/workspace
                    subprocess.run(
                        ["hyprctl", "dispatch", "focuswindow", f"address:{addr}"],
                        capture_output=True,
                    )
                    log.info("focused browser window address:%s", addr)
                else:
                    log.info("browser activation not detected within timeout — no focus change")

            except Exception as e:
                log.error("xdg-open error: %s", e)

        threading.Thread(target=_launch, daemon=True).start()
        self._do_hide()

    def poll(self) -> None:
        """Trigger a calendar refresh (called on show)."""
        self._cal.fetch_if_stale()


# ── IPC server ────────────────────────────────────────────────────────────────


class IPCServer:
    """Unix socket server for waybar / CLI control."""

    def __init__(self, window: WayNextWindow) -> None:
        self._window = window

        if SOCKET_PATH.exists():
            SOCKET_PATH.unlink()

        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(SOCKET_PATH))
        self._sock.listen(1)
        self._sock.setblocking(False)

        GLib.io_add_watch(self._sock, GLib.IO_IN, self._on_connection)

    def _on_connection(self, _source, _condition) -> bool:
        try:
            conn, _ = self._sock.accept()
            cmd = conn.recv(64).decode().strip()
            conn.close()
            GLib.idle_add(self._handle, cmd)
        except Exception:
            pass
        return True

    def _handle(self, cmd: str) -> None:
        win = self._window
        if cmd == "show":
            self._show()
        elif cmd == "hide":
            win._do_hide()
        elif cmd == "toggle":
            if win.is_visible():
                win._do_hide()
            else:
                self._show()
        elif cmd == "reload":
            win._cfg = load_config()
            win._cal.reload_config()
            win._cal.fetch()

    def _show(self) -> None:
        win = self._window
        win._cancel_hide()
        win.set_visible(True)
        win.present()
        win.poll()


def send_ipc(cmd: str) -> bool:
    """Send command to a running daemon. Returns True if delivered."""
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(str(SOCKET_PATH))
        s.send(cmd.encode())
        s.close()
        return True
    except (ConnectionRefusedError, FileNotFoundError):
        return False


# ── Status subcommand (non-GTK, for waybar exec) ──────────────────────────────


def cmd_status() -> None:
    """Print waybar JSON and exit. Reads cached state from a temp file."""
    state_file = Path(f"/tmp/waynext-state-{os.getuid()}.json")  # nosec B108 — UID-scoped state file
    cfg = load_config()

    if state_file.exists():
        try:
            data = json.loads(state_file.read_text())
            status = data.get("status", "not_configured")
            meetings_raw = data.get("meetings", [])

            # Reconstruct minimal Meeting objects for classify_next_meeting
            meetings: list[Meeting] = []
            for m in meetings_raw:
                start = datetime.fromisoformat(m["start"])
                meetings.append(
                    Meeting(
                        event_id=m.get("id", ""),
                        summary=m.get("summary", ""),
                        start=start,
                        end=start,
                        html_link=m.get("html_link", ""),
                        attendees=m.get("attendees", []),
                    )
                )

            if status != "ok":
                css_class = "grey"
                label = ""
            else:
                css_class = classify_next_meeting(meetings, cfg["internal_domain"])
                label = minutes_label(meetings)
            text = f"󰃭 {label}" if label else "󰃭"
            print(json.dumps({"text": text, "class": css_class, "tooltip": ""}, ensure_ascii=False))
            return
        except Exception:
            pass

    # No state file or error — show grey (not configured / daemon not running)
    print(json.dumps({"text": "󰃭", "class": "grey", "tooltip": ""}, ensure_ascii=False))


# ── Entry point ───────────────────────────────────────────────────────────────


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "toggle"

    if cmd == "status":
        cmd_status()
        return

    # Try running daemon
    if send_ipc(cmd):
        return

    # Start new daemon
    app = Adw.Application(application_id=APP_ID)

    def on_activate(_app: Adw.Application) -> None:
        style_mgr = Adw.StyleManager.get_default()
        style_mgr.set_color_scheme(Adw.ColorScheme.PREFER_DARK)

        window = WayNextWindow()
        window.set_application(app)
        app.add_window(window)

        IPCServer(window)

        # Always fetch on startup so the state file is written immediately —
        # waybar reads it via `waynext-status` and needs it to colour the icon.
        # Touch the state file with status=fetching immediately so the
        # staleness check in waynext-status doesn't fire during the first fetch.
        _state_file = Path(f"/tmp/waynext-state-{os.getuid()}.json")  # nosec B108 — UID-scoped state file
        try:
            import json as _json

            _state_file.write_text(_json.dumps({"status": "fetching", "meetings": []}))
        except Exception:
            pass
        window._cal.fetch()

        # Background polling — re-fetch calendar periodically.
        # Interval comes from config (refresh_interval_min), rescheduled on save.
        window._start_poll_timer()

        # Always realize the window at startup — a layer-shell window that has
        # never been presented cannot be shown later via set_visible(True).
        # Present it, then hide after one GLib iteration if not requested,
        # giving GTK time to map the surface with the compositor.
        window.set_visible(True)
        window.present()
        if cmd not in ("show", "toggle"):

            def _hide_once() -> bool:
                window._do_hide()
                return False

            GLib.timeout_add(100, _hide_once)

    app.connect("activate", on_activate)
    app.run([])


if __name__ == "__main__":
    main()

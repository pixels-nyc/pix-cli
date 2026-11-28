"""calendar_provider.py — trix Domain Provider for Calendar, Agenda & Schedules.

Integrates calendar.db / calendar.py into trix with:
- Agenda timeline views (Today, Upcoming 7 days, All Events, Account feeds).
- Event inspector with live countdowns and meeting URL detection.
- Bi-directional cross-linking: Convert event to task ([t]).
- Breakout engine: Floating calendar/planner ([f] via smart-open) and meeting launcher ([Enter]).
- Sync trigger ([s]) and calendar management.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .base_provider import (
    BaseProvider,
    get_visible_width,
    launch_breakout_floating,
    launch_breakout_terminal,
    truncate_ansi,
)


def resolve_calendar_db_path() -> Path:
    env_db = os.environ.get("SYSTEM_CALENDAR_DB_PATH") or os.environ.get("CALENDAR_DB")
    if env_db and os.path.exists(env_db):
        return Path(env_db)
    p_menus = Path.home() / ".config" / "system-menus" / "calendar.db"
    if p_menus.exists():
        return p_menus
    p_cal = Path.home() / ".config" / "calendar" / "calendar.db"
    if p_cal.exists():
        return p_cal
    p_local = Path.home() / ".local" / "share" / "pixos" / "calendar.db"
    if p_local.exists():
        return p_local
    return p_menus


def _parse_datetime(dt_str: Optional[str]) -> Optional[datetime]:
    if not dt_str:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(dt_str[:len(fmt) + 2].strip(), fmt)
        except Exception:
            continue
    return None


class CalendarProvider(BaseProvider):
    """Provider for Calendar & Agenda view in trix (F5)."""

    def __init__(self):
        super().__init__(
            name="Calendar & Agenda",
            shortcut="F5",
            description="Agenda timelines, meeting links, and event-to-task conversion",
        )
        self.db_path = resolve_calendar_db_path()
        self._cached_events: List[Dict[str, Any]] = []
        self._cached_sources: List[Dict[str, Any]] = []
        self.selected_filter: str = "today"

    def _refresh_cache_if_needed(self) -> None:
        now = time.monotonic()
        if (now - self.last_cache_time) < 1.0:
            return

        db_file = self.db_path
        if not db_file.exists():
            self._cached_events = []
            self._cached_sources = []
            self.last_cache_time = now
            return

        try:
            conn = sqlite3.connect(str(db_file), timeout=1.0)
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()

            # Load sources
            sources = []
            try:
                cur.execute("SELECT id, name, type, last_sync FROM sources ORDER BY id ASC")
                for r in cur.fetchall():
                    sources.append(dict(r))
            except Exception:
                pass
            self._cached_sources = sources

            # Load events
            events = []
            try:
                cur.execute(
                    """
                    SELECT id, title, start_time, end_time, description, location,
                           all_day, source_id, uid, recurrence_parent_id, sync_state, task_id
                    FROM events
                    ORDER BY start_time ASC
                    """
                )
                for r in cur.fetchall():
                    events.append(dict(r))
            except Exception:
                pass
            self._cached_events = events
            conn.close()
            self.last_cache_time = now
        except Exception:
            pass

    def get_col1_items(self) -> List[Dict[str, Any]]:
        self._refresh_cache_if_needed()
        today_str = datetime.now().strftime("%Y-%m-%d")
        seven_days_later = (datetime.now() + timedelta(days=7)).strftime("%Y-%m-%d")

        today_count = sum(
            1 for e in self._cached_events
            if (e.get("start_time") or "").startswith(today_str)
        )
        upcoming_count = sum(
            1 for e in self._cached_events
            if today_str <= (e.get("start_time") or "")[:10] <= seven_days_later
        )
        total_count = len(self._cached_events)

        items: List[Dict[str, Any]] = [
            {
                "id": "today",
                "filter_id": "today",
                "title": f"📅 Today ({today_count})",
                "type": "calendar_filter",
            },
            {
                "id": "upcoming",
                "filter_id": "upcoming",
                "title": f"📆 Upcoming 7 Days ({upcoming_count})",
                "type": "calendar_filter",
            },
            {
                "id": "all",
                "filter_id": "all",
                "title": f"📋 All Events ({total_count})",
                "type": "calendar_filter",
            },
        ]

        if self._cached_sources:
            items.append({
                "id": "sep_sources",
                "title": "── Accounts & Feeds ──",
                "type": "separator",
                "selectable": False,
            })
            for s in self._cached_sources:
                s_id = s.get("id")
                s_name = s.get("name") or f"Source {s_id}"
                s_type = s.get("type") or "local"
                s_count = sum(1 for e in self._cached_events if e.get("source_id") == s_id)
                icon = "🌐" if s_type in ("caldav", "gcal") else ("🔒" if s_type == "proton" else "📁")
                items.append({
                    "id": f"source_{s_id}",
                    "filter_id": f"source:{s_id}",
                    "source_id": s_id,
                    "title": f"{icon} {s_name} ({s_count})",
                    "type": "calendar_source",
                })

        return items

    def get_col2_items(self, col1_item: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        self._refresh_cache_if_needed()
        fid = (col1_item.get("filter_id") or "today") if col1_item else "today"
        self.selected_filter = fid

        now = datetime.now()
        today_str = now.strftime("%Y-%m-%d")
        seven_days_later = (now + timedelta(days=7)).strftime("%Y-%m-%d")

        filtered = []
        for e in self._cached_events:
            st = (e.get("start_time") or "")
            st_date = st[:10]

            if fid == "today":
                if st.startswith(today_str):
                    filtered.append(e)
            elif fid == "upcoming":
                if today_str <= st_date <= seven_days_later:
                    filtered.append(e)
            elif fid == "all":
                filtered.append(e)
            elif fid.startswith("source:"):
                try:
                    target_sid = int(fid.split(":", 1)[1])
                    if e.get("source_id") == target_sid:
                        filtered.append(e)
                except ValueError:
                    pass

        items: List[Dict[str, Any]] = []
        for ev in filtered:
            eid = ev.get("id")
            title = ev.get("title") or "(Untitled Event)"
            st = ev.get("start_time") or ""
            et = ev.get("end_time") or ""
            all_day = bool(ev.get("all_day"))
            loc = (ev.get("location") or "").strip()
            task_id = ev.get("task_id")

            # Time badge
            if all_day:
                time_badge = "\x1b[38;5;174m[All-Day]\x1b[0m"
            else:
                t_start = st[11:16] if len(st) >= 16 else st
                t_end = et[11:16] if len(et) >= 16 else ""
                if t_start and t_end:
                    time_badge = f"\x1b[38;5;116m{t_start}-{t_end}\x1b[0m"
                elif t_start:
                    time_badge = f"\x1b[38;5;116m{t_start}\x1b[0m"
                else:
                    time_badge = "\x1b[38;5;244m--:--\x1b[0m"

            # Icon badge
            if loc.startswith("http://") or loc.startswith("https://") or "meet" in loc.lower() or "zoom" in loc.lower():
                icon = "\x1b[38;5;73m🌐\x1b[0m"
            elif loc:
                icon = "\x1b[38;5;108m📍\x1b[0m"
            else:
                icon = "\x1b[38;5;223m📅\x1b[0m"

            # Task link badge
            task_badge = f" \x1b[38;5;142m[Task #{task_id}]\x1b[0m" if task_id else ""

            # Check if happening now
            now_dt = datetime.now()
            dt_s = _parse_datetime(st)
            dt_e = _parse_datetime(et)
            live_badge = ""
            if dt_s and dt_e and dt_s <= now_dt <= dt_e:
                live_badge = " \x1b[38;5;203m● LIVE\x1b[0m"

            display_text = f"{time_badge} {icon} {title}{task_badge}{live_badge}"

            items.append({
                "id": f"event_{eid}",
                "event_id": eid,
                "title": display_text,
                "raw_title": title,
                "type": "event",
                "event": ev,
            })

        if not items:
            items.append({
                "id": "empty_events",
                "title": "\x1b[38;5;244m(No events in this view)\x1b[0m",
                "type": "placeholder",
                "selectable": False,
            })

        return items

    def render_col3(
        self,
        target: Optional[Dict[str, Any]],
        width: int,
        height: int,
    ) -> List[str]:
        if not target or target.get("type") != "event":
            return [
                "",
                "  \x1b[38;5;223mCalendar & Agenda Inspector\x1b[0m",
                "  \x1b[38;5;244mSelect an event in Column 2 to inspect schedule.\x1b[0m",
                "",
                "  \x1b[1;36mKeybindings:\x1b[0m",
                "    \x1b[1;32m[Enter]\x1b[0m   Join meeting / Open URL / Breakout editor",
                "    \x1b[1;32m[t]\x1b[0m       Convert event to Task in calendar.db",
                "    \x1b[1;32m[f]\x1b[0m       Breakout floating agenda popup (smart-open)",
                "    \x1b[1;32m[s]\x1b[0m       Trigger calendar sync (CalDAV/Proton/Google)",
                "    \x1b[1;32m[d]\x1b[0m       Delete event",
                "    \x1b[1;32m[F1-F5]\x1b[0m   Switch productivity domain views",
            ]

        ev = target.get("event") or {}
        eid = ev.get("id")
        title = ev.get("title") or "(Untitled Event)"
        st = ev.get("start_time") or "N/A"
        et = ev.get("end_time") or "N/A"
        all_day = bool(ev.get("all_day"))
        desc = (ev.get("description") or "").strip()
        loc = (ev.get("location") or "").strip()
        source_id = ev.get("source_id")
        sync_state = ev.get("sync_state") or "synced"
        task_id = ev.get("task_id")

        # Source lookup
        source_name = "Local"
        for s in self._cached_sources:
            if s.get("id") == source_id:
                source_name = f"{s.get('name')} ({s.get('type')})"
                break

        # Calculate time delta / countdown
        now_dt = datetime.now()
        dt_s = _parse_datetime(st)
        dt_e = _parse_datetime(et)

        status_line = "\x1b[38;5;244mScheduled\x1b[0m"
        duration_str = "N/A"
        if dt_s and dt_e:
            dur = dt_e - dt_s
            hours, remainder = divmod(int(dur.total_seconds()), 3600)
            minutes = remainder // 60
            duration_str = f"{hours}h {minutes}m" if hours else f"{minutes}m"

            if dt_s <= now_dt <= dt_e:
                rem_mins = int((dt_e - now_dt).total_seconds()) // 60
                status_line = f"\x1b[1;31m🔴 HAPPENING NOW\x1b[0m \x1b[38;5;203m(ends in {rem_mins}m)\x1b[0m"
            elif now_dt < dt_s:
                delta_s = dt_s - now_dt
                if delta_s.days == 0:
                    hrs = delta_s.seconds // 3600
                    mins = (delta_s.seconds % 3600) // 60
                    status_line = f"\x1b[1;33m⏳ Starts in {hrs}h {mins}m\x1b[0m"
                else:
                    status_line = f"\x1b[38;5;108m📅 In {delta_s.days} day(s)\x1b[0m"
            else:
                status_line = "\x1b[38;5;244m✓ Concluded\x1b[0m"

        lines: List[str] = [
            f" \x1b[1;33mEvent #{eid}:\x1b[0m \x1b[1;37m{title}\x1b[0m",
            f" \x1b[38;5;244m{'─' * max(10, width - 4)}\x1b[0m",
            f" \x1b[1;36mStatus:\x1b[0m   {status_line}",
            f" \x1b[1;36mDate:\x1b[0m     \x1b[38;5;223m{st[:10] if len(st) >= 10 else st}\x1b[0m",
            f" \x1b[1;36mTime:\x1b[0m     \x1b[38;5;116m{st[11:16] if len(st) >= 16 else st} ➔ {et[11:16] if len(et) >= 16 else et}\x1b[0m ({duration_str})" if not all_day else " \x1b[1;36mTime:\x1b[0m     \x1b[38;5;174mAll Day Event\x1b[0m",
            f" \x1b[1;36mCalendar:\x1b[0m \x1b[38;5;109m{source_name}\x1b[0m \x1b[38;5;244m({sync_state})\x1b[0m",
        ]

        if loc:
            is_url = loc.startswith("http://") or loc.startswith("https://")
            loc_label = f"\x1b[4;38;5;73m{loc}\x1b[0m" if is_url else f"\x1b[38;5;108m{loc}\x1b[0m"
            lines.append(f" \x1b[1;36mLocation:\x1b[0m {loc_label}")

        if task_id:
            lines.append(f" \x1b[1;36mLinked Task:\x1b[0m \x1b[1;32mTask #{task_id}\x1b[0m (Press F2 to view)")
        else:
            lines.append(" \x1b[1;36mLinked Task:\x1b[0m \x1b[38;5;244mNone (Press [t] to convert to Task)\x1b[0m")

        lines.append(f" \x1b[38;5;244m{'─' * max(10, width - 4)}\x1b[0m")
        lines.append(" \x1b[1;37mDescription:\x1b[0m")

        if desc:
            for dl in desc.splitlines():
                lines.append(f"   \x1b[38;5;252m{dl}\x1b[0m")
        else:
            lines.append("   \x1b[38;5;244m(No description provided)\x1b[0m")

        # Action shortcuts box
        lines.append("")
        lines.append(f" \x1b[38;5;240m╭─ Available Actions {'─' * max(0, width - 26)}╮\x1b[0m")
        lines.append(" \x1b[38;5;240m│\x1b[0m \x1b[1;32m[Enter]\x1b[0m Join meeting / Launch link    \x1b[1;32m[t]\x1b[0m Convert to Task")
        lines.append(" \x1b[38;5;240m│\x1b[0m \x1b[1;32m[f]\x1b[0m     Floating Agenda (smart-open)   \x1b[1;32m[s]\x1b[0m Sync Feeds")
        lines.append(" \x1b[38;5;240m│\x1b[0m \x1b[1;32m[d]\x1b[0m     Delete Event                   \x1b[1;32m[n]\x1b[0m New Event")
        lines.append(f" \x1b[38;5;240m╰{'─' * max(0, width - 4)}╯\x1b[0m")

        # Format and truncate to width
        out = []
        for l in lines[:height]:
            out.append(truncate_ansi(l, width))
        return out

    def handle_key(self, key: str, tui: Any, target: Optional[Dict[str, Any]]) -> bool:
        if key == "s":
            # Sync feeds
            tui.flash_message = "⏳ Syncing calendar feeds..."
            try:
                subprocess.Popen(
                    ["systemctl", "--user", "start", "calendar-sync.service"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                try:
                    subprocess.Popen(
                        ["calendar", "sync"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except Exception:
                    pass
            self.invalidate_cache()
            return True

        if key == "f":
            # Breakout floating calendar popup via smart-open
            tui.flash_message = "⚡ Launching floating calendar breakout..."
            launch_breakout_floating(
                target="calendar",
                mode="calendar",
                width=75,
                draw_type="scratchpad",
            )
            return True

        if not target or target.get("type") != "event":
            return False

        ev = target.get("event") or {}
        eid = ev.get("id")
        title = ev.get("title") or "Event"
        loc = (ev.get("location") or "").strip()
        task_id = ev.get("task_id")

        if key in ("\n", "\r", "o"):
            # Join meeting or open location
            if loc.startswith("http://") or loc.startswith("https://"):
                tui.flash_message = f"🌐 Opening meeting: {loc}"
                try:
                    subprocess.Popen(
                        ["xdg-open", loc],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        stdin=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    return True
                except Exception:
                    pass

            launch_breakout_floating(
                target=f"event:{eid}",
                mode="view",
                width=70,
            )
            tui.flash_message = f"📅 Opened event #{eid}"
            return True

        if key == "t":
            # Convert event to task
            if task_id:
                tui.flash_message = f"ℹ Event #{eid} is already linked to Task #{task_id}"
                return True

            db_file = self.db_path
            if not db_file.exists():
                tui.flash_message = "❌ calendar.db not found"
                return True

            try:
                conn = sqlite3.connect(str(db_file), timeout=2.0)
                cur = conn.cursor()
                due_date = (ev.get("start_time") or "")[:10]
                desc = ev.get("description") or f"Converted from calendar event: {title}"
                if loc:
                    desc += f"\nLocation: {loc}"

                cur.execute(
                    """
                    INSERT INTO tasks (title, description, due_date, priority, status, created_at)
                    VALUES (?, ?, ?, 'medium', 'pending', datetime('now'))
                    """,
                    (title, desc, due_date),
                )
                new_task_id = cur.lastrowid
                cur.execute(
                    "UPDATE events SET task_id = ? WHERE id = ?",
                    (new_task_id, eid),
                )
                conn.commit()
                conn.close()

                self.invalidate_cache()
                tui.flash_message = f"✓ Converted event to Task #{new_task_id}"
                return True
            except Exception as e:
                tui.flash_message = f"❌ Failed to convert event to task: {e}"
                return True

        if key == "d":
            # Delete event
            db_file = self.db_path
            if not db_file.exists():
                return False

            try:
                conn = sqlite3.connect(str(db_file), timeout=2.0)
                cur = conn.cursor()
                cur.execute("DELETE FROM events WHERE id = ?", (eid,))
                conn.commit()
                conn.close()
                self.invalidate_cache()
                tui.flash_message = f"✓ Deleted event #{eid}"
                return True
            except Exception as e:
                tui.flash_message = f"❌ Error deleting event: {e}"
                return True

        return False

    def get_footer(self, target: Optional[Dict[str, Any]], width: int) -> str:
        s_part = f"\x1b[1;33m[F5 Calendar]\x1b[0m filter:\x1b[1;36m{self.selected_filter}\x1b[0m"
        keys_part = "\x1b[1;32m[Enter]\x1b[0mJoin \x1b[1;32m[t]\x1b[0mTo-Task \x1b[1;32m[f]\x1b[0mFloat \x1b[1;32m[s]\x1b[0mSync \x1b[1;32m[d]\x1b[0mDel \x1b[1;32m[F1-F5]\x1b[0mViews"
        vis_s = get_visible_width(s_part)
        vis_k = get_visible_width(keys_part)
        gap = max(2, width - vis_s - vis_k - 2)
        return truncate_ansi(f" {s_part}{' ' * gap}{keys_part} ", width)

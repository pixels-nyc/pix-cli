#!/usr/bin/env python3
"""grouping — Fleet-wide window/session/project grouping matcher.

Answers "which grouping does this (node, device, cwd, app, title) belong
to?" identically on every node. Pure functions over small JSON-serializable
rule maps so groupings replicate cleanly across the fleet.

Vocabulary mirrors the Niri workspace router's remote-grouping semantics
(device tags, ssh/mosh/vnc/rdp/waypipe markers, CWD-to-project mapping)
minus headful-only glyphs, so CLI labels stay readable in plain terminals:

    remote project window  ->  "pixos @ bl"
    remote device fallback  ->  "bl @ Remote" (device first, like the router)
    local project window   ->  "pixos"
    app fallback           ->  "term"
"""

import os
import re
from typing import Any, Dict, List, Optional, Tuple

# -----------------------------------------------------------------------------
# Remote-transport markers (mirror the router's REMOTE_* sets)
# -----------------------------------------------------------------------------
SSH_EXES = frozenset({"ssh", "mosh", "mosh-client", "waypipe"})
REMOTE_VIEWER_EXES = frozenset({
    "vncviewer", "tigervnc", "wayvnc", "xfreerdp", "freerdp",
    "rdesktop", "remmina", "krdc", "vinagre",
})
REMOTE_HOST_ENV_VARS = (
    "WAYPIPE_HOST", "WAYPIPE_REMOTE", "WAYPIPE_SSH_HOST",
    "REMOTE_HOST", "REMOTEHOST",
)

# Default app-id substring rules: first hit wins (order = priority).
DEFAULT_APP_RULES: Tuple[Tuple[str, str], ...] = (
    ("firefox", "web"),
    ("chrome", "web"),
    ("chromium", "web"),
    ("zen", "web"),
    ("code", "dev"),
    ("cursor", "dev"),
    ("nvim", "dev"),
    ("neovim", "dev"),
    ("emacs", "dev"),
    ("kitty", "term"),
    ("alacritty", "term"),
    ("ghostty", "term"),
    ("foot", "term"),
    ("wezterm", "term"),
    ("gnome-terminal", "term"),
    ("discord", "chat"),
    ("slack", "chat"),
    ("telegram", "chat"),
    ("thunderbird", "mail"),
    ("evolution", "mail"),
    ("spotify", "media"),
    ("vlc", "media"),
    ("mpv", "media"),
    ("obs", "media"),
    ("gimp", "creative"),
    ("krita", "creative"),
    ("inkscape", "creative"),
    ("blender", "creative"),
    ("libreoffice", "office"),
    ("obsidian", "notes"),
)

# Default label templates. {node} is the fleet node running the session,
# {device} the remote endpoint (ssh/mosh target), {project} the detected
# project, {app} the app category fallback.
DEFAULT_TEMPLATES: Dict[str, str] = {
    "remote_project": "{project} @ {device}",
    "remote_device": "{device} @ Remote",
    "local_project": "{project}",
    "app": "{app}",
}

_UNKNOWN_TOKENS = frozenset({"unknown", "localhost", "local", "home", "here"})


def extract_device_tag(text: str,
                       known_devices: Optional[List[str]] = None) -> Optional[str]:
    """Device tag from a window title or command line, or None.

    Matches `[bl] app` prefixes, `name @ bl` suffixes, and `user@host`
    tokens. When known_devices is given, only those names match (exact,
    case-insensitive); otherwise any plausible token matches.
    """
    if not text or not isinstance(text, str):
        return None
    known = {d.strip().lower() for d in (known_devices or []) if d.strip()}

    def _accept(token: Optional[str]) -> Optional[str]:
        if not token:
            return None
        clean = token.strip().lower()
        if not clean or clean in _UNKNOWN_TOKENS:
            return None
        if known and clean not in known:
            return None
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,62}", clean):
            return None
        return clean

    # [bl] app / [user@bl] app (single token only; prose skips)
    m = re.match(r"\s*\[([^\]]+)\]", text)
    if m:
        inner = m.group(1).strip()
        if inner and not any(c.isspace() for c in inner):
            if "@" in inner:
                hit = _accept(inner.rsplit("@", 1)[1])
            else:
                hit = _accept(inner)
            if hit:
                return hit
    # name @ bl (device-qualified suffix; never the / output form).
    # Device-first remote labels ("bl @ Remote", like the router)
    # read the device from the left instead.
    if " @ " in text:
        left, _, right = text.rpartition(" @ ")
        right_toks = right.split()
        right_tok = right_toks[0] if right_toks else None
        if right_tok and right_tok.strip().lower() == "remote":
            left_toks = left.split()
            hit = _accept(left_toks[-1] if left_toks else None)
        else:
            hit = _accept(right_tok)
        if hit:
            return hit
    # user@host tokens anywhere
    for m in re.finditer(r"(\S+)@(\S+)", text):
        host = m.group(2).strip().rstrip(".,:;!?").split("/")[0]
        hit = _accept(host)
        if hit:
            return hit
    # bare `ssh bl` / `mosh bl -- ...`: first non-flag, non-value token
    m = re.match(r"\s*(?:\S*/)?(ssh|mosh|mosh-client)\s+(.*)$", text)
    if m:
        toks = m.group(2).split()
        skip_next = False
        end_of_opts = False
        for tok in toks:
            if skip_next:
                skip_next = False
                continue
            if tok == "--" and not end_of_opts:
                # Separator ends local options; the destination follows
                # (`mosh -- bl`, `ssh -- super@zb`).
                end_of_opts = True
                continue
            if tok.startswith("-") and len(tok) > 1 and not end_of_opts:
                if tok in ("-p", "-i", "-l", "-o", "-L", "-R", "-D",
                           "-J", "-W", "-F", "-S", "-E", "-O", "-b", "-c"):
                    skip_next = True
                continue
            if "@" in tok:
                tok = tok.rsplit("@", 1)[1]
            if tok.isdigit():
                break
            hit = _accept(tok)
            if hit:
                return hit
            break
    return None


_SSH_INTERACTIVE_REJECT_FLAGS = frozenset({"T", "N", "G"})
_SSH_INTERACTIVE_REJECT_ARG_FLAGS = frozenset({"W", "O", "Q"})

_SSH_OPTS_WITH_ARG = frozenset({
    "-p", "-i", "-l", "-o", "-J", "-W", "-L", "-R", "-D", "-b", "-c",
    "-e", "-F", "-I", "-m", "-O", "-Q", "-S", "-w", "-B", "-E",
})


def ssh_is_interactive_session(cmdline: str) -> bool:
    """True when an ssh cmdline is an interactive session (not plumbing).

    One-shot automation — `ssh -T host <cmd>` (piped fleet sync runs),
    -N (tunnels only), -W (stdio forwarding), -O (multiplex control),
    -G/-Q (print-and-exit queries) — is never an interactive session
    even though a destination host is present. Plain `ssh host [cmd]`
    still counts: remote commands like `ssh host tmux` are sessions.
    Option parsing stops at the destination: later tokens are the
    remote command, never flags (`ssh host ls -T` stays a session).
    Mirrors the Niri workspace router's `_ssh_is_interactive_session`
    so Alt+A node routing and window grouping agree.
    """
    if not cmdline or not isinstance(cmdline, str):
        return False
    try:
        import shlex
        tokens = shlex.split(cmdline.strip(), posix=True)
    except Exception:
        tokens = cmdline.split()
    if len(tokens) < 2:
        return False
    if os.path.basename(tokens[0]).lower() != "ssh":
        return False
    arg_takers = {opt[1] for opt in _SSH_OPTS_WITH_ARG
                  if isinstance(opt, str) and len(opt) == 2}
    i = 1
    end_of_opts = False
    while i < len(tokens):
        tok = tokens[i]
        if not end_of_opts and tok == "--":
            end_of_opts = True
            i += 1
            continue
        if not end_of_opts and tok.startswith("-") and tok != "-":
            j = 1
            while j < len(tok):
                ch = tok[j]
                if ch in arg_takers:
                    if ch in _SSH_INTERACTIVE_REJECT_ARG_FLAGS:
                        return False
                    if j + 1 >= len(tok):
                        i += 1
                    break
                if ch in _SSH_INTERACTIVE_REJECT_FLAGS:
                    return False
                j += 1
            i += 1
            continue
        return True
    return False


def detect_remote_kind(command: str) -> Optional[str]:
    """Transport kind named by a command line: ssh/mosh/waypipe/vnc/rdp."""
    if not command or not isinstance(command, str):
        return None
    exe = os.path.basename(command.strip().split()[0]).lower() \
        if command.strip().split() else ""
    low = command.lower()
    if exe == "mosh" or exe == "mosh-client" or low.startswith("mosh "):
        return "mosh"
    if exe == "waypipe" or "waypipe" in low:
        return "waypipe"
    if exe in REMOTE_VIEWER_EXES or any(v in low for v in ("vnc", "rdp", "freerdp", "remmina")):
        if any(v in low for v in ("rdp", "freerdp", "rdesktop")):
            return "rdp"
        return "vnc"
    if exe == "ssh" or low.startswith("ssh ") or " ssh " in f" {low} ":
        return "ssh"
    return None


def project_for_cwd(path: Optional[str], home: Optional[str] = None) -> Optional[str]:
    """Git-repo basename or folder basename for path, else None.

    Walks up to the innermost `.git` (nested repos win); $HOME and /
    never name a project.
    """
    if not path or not isinstance(path, str):
        return None
    try:
        real = os.path.realpath(path)
        home_real = os.path.realpath(os.path.expanduser(home or "~"))
    except Exception:
        return None
    if real == home_real or real == "/":
        return None
    curr = real
    while curr and curr != home_real and curr != "/":
        if os.path.exists(os.path.join(curr, ".git")):
            return os.path.basename(curr) or None
        parent = os.path.dirname(curr)
        if parent == curr:
            break
        curr = parent
    return os.path.basename(real) or None


def match_app_window(app_id: Optional[str], title: Optional[str],
                     app_rules: Optional[List[Tuple[str, str]]] = None,
                     title_triggers: Optional[List[Dict[str, str]]] = None
                     ) -> Tuple[Optional[str], List[str]]:
    """(category, reasons) for an application window.

    Title regex triggers win over app-id substring rules; both are
    case-insensitive. Returns (None, []) when nothing matches.
    """
    reasons: List[str] = []
    app = (app_id or "").lower()
    text = title or ""
    for trig in title_triggers or []:
        if not isinstance(trig, dict):
            continue
        pattern = trig.get("pattern")
        target = trig.get("target")
        if not pattern or not target:
            continue
        try:
            if re.search(pattern, text, re.IGNORECASE):
                reasons.append(f"title trigger '{pattern}' -> {target}")
                return target, reasons
        except re.error:
            continue
    rules = list(app_rules) if app_rules is not None \
        else list(DEFAULT_APP_RULES)
    for pattern, category in rules:
        if pattern and pattern.lower() in app:
            reasons.append(f"app rule '{pattern}' -> {category}")
            return category, reasons
    return None, reasons


def render_label(key: Dict[str, Any],
                 templates: Optional[Dict[str, str]] = None) -> str:
    """Human label for a grouping key via the template map."""
    tmpl = dict(DEFAULT_TEMPLATES)
    if isinstance(templates, dict):
        tmpl.update({k: v for k, v in templates.items()
                     if isinstance(v, str) and v})
    project = key.get("project")
    device = key.get("device")
    app = key.get("app") or "general"
    if project and device:
        kind = "remote_project"
    elif device:
        kind = "remote_device"
    elif project:
        kind = "local_project"
    else:
        kind = "app"
    try:
        return tmpl[kind].format(node=key.get("node") or "",
                                 device=device or "", project=project or "",
                                 app=app)
    except (KeyError, IndexError, ValueError):
        return project or app


def resolve_grouping(node: Optional[str] = None,
                     device: Optional[str] = None,
                     cwd: Optional[str] = None,
                     app_id: Optional[str] = None,
                     title: Optional[str] = None,
                     tmux_session: Optional[str] = None,
                     command: Optional[str] = None,
                     opts: Optional[Dict[str, Any]] = None
                     ) -> Tuple[Dict[str, Any], str, List[str]]:
    """(key, label, reasons) grouping for one window/session.

    Precedence: explicit device > device tag in title/command; project
    from CWD; app category from title triggers then app rules. opts may
    carry known_devices, app_rules, title_triggers, templates, and home
    (repo-walk root for tests).
    """
    opts = opts if isinstance(opts, dict) else {}
    reasons: List[str] = []
    known = opts.get("known_devices")
    home = opts.get("home")

    dev = (device or "").strip().lower() or None
    if dev:
        reasons.append(f"explicit device '{dev}'")
    else:
        for source in (title, command):
            found = extract_device_tag(source or "", known)
            if found:
                dev = found
                reasons.append(f"device tag '{found}' in "
                               f"{'title' if source == title else 'command'}")
                break
    kind = detect_remote_kind(command or "")
    if kind and not dev:
        reasons.append(f"transport '{kind}' without device: "
                       "device grouping unavailable")
    elif kind:
        reasons.append(f"transport '{kind}'")

    project = project_for_cwd(cwd, home=home)
    if project:
        reasons.append(f"CWD '{cwd}' -> project '{project}'")
    category, why = match_app_window(
        app_id, title, opts.get("app_rules"), opts.get("title_triggers"))
    reasons.extend(why)

    key = {"node": (node or "").strip() or None,
           "device": dev,
           "project": project,
           "app": category or (app_id or "").strip().lower() or None,
           "tmux_session": (tmux_session or "").strip() or None,
           "cwd": cwd}
    label = render_label(key, opts.get("templates"))
    reasons.append(f"label '{label}'")
    return key, label, reasons

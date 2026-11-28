#!/usr/bin/env python3
"""Modular flow adapter for Antigravity (`agy`)."""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple

from agent.harnesses.flows import HarnessFlow

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_HEX32_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_UUID_ANY_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
_LOG_CONV_RE = re.compile(
    r"(?:(?:Resuming|Streaming|found|for)\s+conversation|conversation\s+update\s+stream\s+for)\s+([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)


def _normalize_uuid(val: Optional[str]) -> Optional[str]:
    s = (val or "").strip()
    if not s:
        return None
    if _UUID_RE.match(s.lower()):
        return s.lower()
    if _HEX32_RE.match(s):
        h = s.lower()
        return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"
    return s


class AgyFlow(HarnessFlow):
    """Antigravity-specific conversation tracking, temp-HOME isolation, and arg normalization."""

    @staticmethod
    def _real_home() -> str:
        rh = os.environ.get("REAL_HOME")
        if rh:
            return rh
        home = os.path.expanduser("~")
        if os.path.basename(home).startswith("agy-env-home-") and not os.path.isdir(
            os.path.join(home, ".gemini", "antigravity-cli", "conversations")
        ):
            try:
                import pwd
                return pwd.getpwuid(os.getuid()).pw_dir
            except Exception:
                pass
        return home

    @classmethod
    def _cli_dir(cls) -> str:
        return os.path.join(cls._real_home(), ".gemini", "antigravity-cli")

    def normalize_args(self, args: List[str]) -> List[str]:
        out: List[str] = []
        for a in args:
            if a == "/grill" or a.startswith("/grill ") or a.startswith("/grill\n"):
                out.append("/grill-me" + a[6:])
            else:
                out.append(a)
        return out

    def build_resume_args(self, conv_id: Optional[str] = None) -> List[str]:
        """Return CLI args to resume an agy session using Contract v2 handoff config."""
        flags = (self.cfg.get("handoff") or {}).get("resume_flags")
        if isinstance(flags, list) and flags:
            return [f.replace("{conv_id}", conv_id or "") for f in flags]
        if conv_id:
            return ["--conversation", conv_id]
        return ["-c"]

    def get_conversation_locator(self) -> Dict[str, Any]:
        """Return Contract v2 conversation locator metadata for agy."""
        return dict((self.cfg.get("handoff") or {}).get("conversation_locator") or {})

    @classmethod
    def get_most_recent_conv(cls) -> Optional[str]:
        brain_dir = os.path.join(cls._cli_dir(), "brain")
        if not os.path.isdir(brain_dir):
            return None
        uuids = [
            d for d in os.listdir(brain_dir)
            if os.path.isdir(os.path.join(brain_dir, d)) and _UUID_RE.match(d)
        ]
        if not uuids:
            return None
        uuids.sort(key=lambda d: os.path.getmtime(os.path.join(brain_dir, d)), reverse=True)
        return uuids[0]

    def resolve_conversation_id(self, conv_id: Optional[str]) -> Optional[str]:
        """Map an agy id to a resumable conversation id.

        agy resumes by *conversation* id (conversations/<id>.db), but trix metadata
        often holds the inner *trajectory* id or a 32-hex unhyphenated UUID. If
        conv_id isn't a conversation file, search the most recent conversation DBs
        (and WALs) for it.
        """
        if not conv_id:
            return None
        norm_id = _normalize_uuid(conv_id) or conv_id
        home = self._real_home()
        cdir = os.path.join(home, ".gemini", "antigravity-cli", "conversations")
        bdir = os.path.join(home, ".gemini", "antigravity-cli", "brain")
        for cand in (norm_id, conv_id):
            if cand and (
                os.path.exists(os.path.join(cdir, f"{cand}.db"))
                or os.path.isdir(os.path.join(bdir, cand))
            ):
                return cand
        try:
            import mmap
            dbs = [f for f in os.listdir(cdir) if f.endswith(".db")]
            dbs.sort(key=lambda f: os.path.getmtime(os.path.join(cdir, f)), reverse=True)
            needles = [norm_id.encode()]
            if conv_id != norm_id:
                needles.append(conv_id.encode())
            for f in dbs[:80]:
                for suffix in ("", "-wal"):
                    fp = os.path.join(cdir, f + suffix)
                    try:
                        if os.path.getsize(fp) == 0:
                            continue
                        with open(fp, "rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                            if any(mm.find(n) != -1 for n in needles):
                                return f[:-3]
                    except (OSError, ValueError):
                        continue
        except OSError:
            pass
        return None

    def extract_conversation_id(self, args: List[str], env: Dict[str, str]) -> Optional[str]:
        conv_id = super().extract_conversation_id(args, env)
        if conv_id:
            return conv_id
        i = 0
        while i < len(args):
            arg = args[i]
            if arg.startswith("--resume="):
                return arg.split("=", 1)[1] or None
            if arg in ("--resume", "-r") and i + 1 < len(args) and not args[i + 1].startswith("-"):
                return args[i + 1] or None
            i += 1
        if "-c" in args or "--continue" in args:
            return self.get_most_recent_conv()
        return None

    @staticmethod
    def _conv_id_from_log(log_path: str) -> Optional[str]:
        try:
            size = os.path.getsize(log_path)
            if size <= 0:
                return None
            with open(log_path, "rb") as fh:
                if size > 65536:
                    fh.seek(-65536, os.SEEK_END)
                chunk = fh.read().decode("utf-8", errors="ignore")
            matches = _LOG_CONV_RE.findall(chunk)
            if matches:
                return matches[-1].lower()
        except OSError:
            pass
        return None

    def discover_conversation_id(self, pid: int, args: List[str], env: Dict[str, str]) -> Optional[str]:
        cid = self.extract_conversation_id(args, env)
        if cid:
            return _normalize_uuid(cid) or cid
        fd_dir = f"/proc/{pid}/fd"
        if not os.path.isdir(fd_dir):
            return None
        log_paths: List[str] = []
        try:
            for fd in os.listdir(fd_dir):
                try:
                    target = os.readlink(os.path.join(fd_dir, fd))
                except OSError:
                    continue
                m = re.search(r"/(?:brain|conversations)/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:\.db|$|/)", target, re.IGNORECASE)
                if m:
                    return m.group(1).lower()
                m_crash = re.search(r"/crashes/crash_\d+_([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.log", target, re.IGNORECASE)
                if m_crash:
                    return m_crash.group(1).lower()
                if "/antigravity-cli/log/cli-" in target and target.endswith(".log") and target not in log_paths:
                    log_paths.append(target)
        except Exception:
            pass
        for lp in log_paths:
            cid = self._conv_id_from_log(lp)
            if cid:
                return cid
        return None

    def resolve_mapped_account(self, conv_id: Optional[str]) -> Optional[str]:
        if not conv_id:
            return None
        mapping_file = os.path.join(self._cli_dir(), "conversation_accounts.json")
        if not os.path.exists(mapping_file):
            return None
        try:
            with open(mapping_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data.get(conv_id)
        except Exception:
            return None

    def bind_conversation_account(self, conv_id: Optional[str], account: Optional[str]) -> None:
        if not conv_id or not account:
            return
        mapping_file = os.path.join(self._cli_dir(), "conversation_accounts.json")
        try:
            scripts_dir = os.path.expanduser("~/system-configuration/scripts")
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            import agy_identity
            agy_identity.update_conversation_map({conv_id: account}, cli=self._cli_dir())
            return
        except Exception:
            pass
        try:
            data: Dict[str, Any] = {}
            if os.path.exists(mapping_file):
                with open(mapping_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
            data[conv_id] = account
            os.makedirs(os.path.dirname(mapping_file), exist_ok=True)
            with open(mapping_file, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass

    def prepare_env_and_isolation(
        self,
        account: Optional[str],
        secret: Optional[str],
        env: Dict[str, str],
        conv_id: Optional[str] = None,
    ) -> Tuple[Dict[str, str], Optional[Any]]:
        out = dict(env)
        for ssh_var in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"):
            out.pop(ssh_var, None)
        out.setdefault("CLI_GRAPHICS", "kitty")
        if account:
            out["AGY_ACCOUNT"] = account
        if conv_id:
            out["PIX_RUN_CONVERSATION"] = conv_id

        shield_sh = os.path.join(self._real_home(), ".config", "pixos", "agent_test_shield.sh")
        if os.path.exists(shield_sh):
            out["BASH_ENV"] = shield_sh

        cli_dir = self._cli_dir()
        if not secret or not os.path.isdir(cli_dir):
            return out, None

        temp_home = tempfile.mkdtemp(prefix="agy-env-home-")
        temp_cli = os.path.join(temp_home, ".gemini", "antigravity-cli")
        os.makedirs(temp_cli, exist_ok=True)
        for item in os.listdir(cli_dir):
            if item.startswith("antigravity-oauth-token"):
                continue
            src = os.path.join(cli_dir, item)
            dst = os.path.join(temp_cli, item)
            try:
                os.symlink(src, dst, target_is_directory=os.path.isdir(src))
            except Exception:
                pass

        token_dest = os.path.join(temp_cli, "antigravity-oauth-token")
        with open(token_dest, "w", encoding="utf-8") as f:
            f.write(secret)
        out["HOME"] = temp_home
        return out, {"temp_home": temp_home, "token_dest": token_dest}

    def cleanup_isolation(
        self,
        handle: Optional[Any],
        conv_id: Optional[str] = None,
        account: Optional[str] = None,
    ) -> None:
        if not isinstance(handle, dict):
            return
        token_dest = handle.get("token_dest")
        temp_home = handle.get("temp_home")
        if token_dest and os.path.exists(token_dest) and account:
            try:
                cdir = self._cli_dir()
                target = os.path.join(cdir, f"antigravity-oauth-token.{account}")

                def _rt(path):
                    try:
                        with open(path, encoding="utf-8") as fh:
                            return (json.load(fh).get("token") or {}).get("refresh_token") or ""
                    except Exception:
                        return ""

                new_rt = _rt(token_dest)
                # Never write one account's credential into another
                # account's named file (identity clobber).
                clobber = bool(new_rt) and any(
                    _rt(fp) == new_rt
                    for fp in glob.glob(os.path.join(cdir, "antigravity-oauth-token.*@*"))
                    if os.path.abspath(fp) != os.path.abspath(target)
                )
                if new_rt and not clobber:
                    shutil.copy2(token_dest, target)
            except Exception:
                pass
        if temp_home and os.path.isdir(temp_home):
            shutil.rmtree(temp_home, ignore_errors=True)

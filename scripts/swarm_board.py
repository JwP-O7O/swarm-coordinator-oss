#!/usr/bin/env python3
"""Persistent shared message board CLI for the `swarm-coordinator` skill.

Zero third-party dependencies (Python 3.10+ stdlib only).
Stores durable swarm state under ``$SWARM_HOME/<swarm_id>/``
(defaulting to ``~/.agents/swarms/<swarm_id>/``, or ``$HERMES_HOME/swarms/<swarm_id>/``
if ``HERMES_HOME`` is set):
  - swarm.json   : swarm metadata
  - members.json : roster, member states, cursors, and channel registry
  - board.jsonl  : append-only message log with monotonic #seq numbers
  - plan.json    : optional goal / tasks / threads overview
  - board.lock   : lock file for serialized reads/mutations
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

LOCK_STALE_SECONDS = 30.0
LOCK_ACQUIRE_TIMEOUT = 15.0

MAIN = "main"
ALL = "*"

MEMBER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
CHANNEL_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
COPY_SUFFIX_RE = re.compile(r"^(.+)-(\d+)$")
ROLE_WORKER_RE = re.compile(r"^(?:narrator|monitor)(?:-\d+)?$")

RESERVED_MEMBER_NAMES = frozenset({"all", "coordinator"})
RESERVED_CHANNEL_NAMES = frozenset({"main", "all", "here"})
ALL_CHANNEL_ROLES = frozenset({"coordinator", "narrator", "monitor"})

VALID_ROLES = frozenset({"coordinator", "worker", "verifier", "monitor", "narrator"})
VALID_STATES = frozenset({"waiting", "working", "stopped", "killed"})
VALID_WAKE_MODES = frozenset({"mentions", "anything", "working"})
VALID_WORKSPACES = frozenset({"inherit", "share", "branch"})


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_now_board() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def get_swarms_root() -> Path:
    env_swarm = os.environ.get("SWARM_HOME", "").strip()
    if env_swarm:
        return Path(env_swarm).expanduser()
    env_hermes = os.environ.get("HERMES_HOME", "").strip()
    if env_hermes:
        return Path(env_hermes).expanduser() / "swarms"
    return Path.home() / ".agents" / "swarms"


def get_swarm_dir(swarm_id: str) -> Path:
    clean = swarm_id.strip()
    if not clean or "/" in clean or "\\" in clean or clean in (".", ".."):
        raise ValueError(f"Invalid swarm_id: {swarm_id!r}")
    return get_swarms_root() / clean


def _is_name_rune(ch: str) -> bool:
    return bool(ch) and (ch.isalnum() or ch in ("_", "-"))


def _named_token(lower_text: str, lower_name: str) -> bool:
    if not lower_name:
        return False
    start = 0
    while True:
        idx = lower_text.find("@", start)
        if idx < 0:
            return False
        start = idx + 1
        if idx > 0 and _is_name_rune(lower_text[idx - 1]):
            continue
        if not lower_text.startswith(lower_name, idx + 1):
            continue
        end = idx + 1 + len(lower_name)
        if end >= len(lower_text) or not _is_name_rune(lower_text[end]):
            return True


def _named(lower_text: str, lower_name: str) -> bool:
    if _named_token(lower_text, lower_name):
        return True
    match = COPY_SUFFIX_RE.match(lower_name)
    return _named_token(lower_text, match.group(1)) if match else False


def mentions_of(text: str, names: list[str]) -> dict[str, Any]:
    lower = (text or "").lower()
    return {
        "mentions": [n for n in names if _named(lower, n.lower())],
        "all": _named(lower, "all"),
    }


def mentions(text: str, name: str) -> bool:
    lower = (text or "").lower()
    return _named(lower, (name or "").lower()) or _named(lower, "all")


def channel_mentions(text: str) -> list[str]:
    lower = (text or "").lower()
    out: list[str] = []
    start = 0
    while True:
        idx = lower.find("@#", start)
        if idx < 0:
            break
        start = idx + 2
        if idx > 0 and _is_name_rune(lower[idx - 1]):
            continue
        j = idx + 2
        while j < len(lower) and _is_name_rune(lower[j]):
            j += 1
        cname = lower[idx + 2 : j]
        if (
            cname == MAIN
            or (CHANNEL_NAME_RE.match(cname) and cname not in RESERVED_CHANNEL_NAMES)
        ) and cname not in out:
            out.append(cname)
    return out


def channel_of(msg: dict[str, Any]) -> str:
    ch = msg.get("channel")
    return ch if isinstance(ch, str) and ch else MAIN


def control_of(msg: dict[str, Any]) -> dict[str, Any] | None:
    ctrl = msg.get("control")
    return ctrl if isinstance(ctrl, dict) else None


def effective_channels(role: str | None, stored: list[str] | None, name: str = "") -> list[str]:
    if isinstance(stored, list):
        return stored
    if role in ALL_CHANNEL_ROLES:
        return [ALL]
    if (not role or role == "worker") and ROLE_WORKER_RE.match(name or ""):
        return [ALL]
    return []


def _touches(msg: dict[str, Any], name: str) -> bool:
    ctrl = control_of(msg)
    if not ctrl:
        return False
    return ctrl.get("op") in ("subscribe", "unsubscribe") and name in (ctrl.get("members") or [])


def _stored_set(mapping: Any, name: str) -> list[str] | None:
    if isinstance(mapping, dict):
        val = mapping.get(name)
        if isinstance(val, list):
            return list(val)
    return None


def channels_at(name: str, current: list[str] | None, msgs: list[dict[str, Any]]) -> list[list[str] | None]:
    cur: list[str] | None = list(current) if isinstance(current, list) else None
    for m in msgs:
        if _touches(m, name):
            cur = _stored_set(control_of(m).get("prev"), name)  # type: ignore[union-attr]
            break
    out: list[list[str] | None] = []
    for m in msgs:
        if _touches(m, name):
            cur = _stored_set(control_of(m).get("next"), name)  # type: ignore[union-attr]
        out.append(list(cur) if isinstance(cur, list) else None)
    return out


def active_at(
    registry: list[dict[str, Any]] | None,
    msgs: list[dict[str, Any]],
) -> list[Callable[[str], bool] | None]:
    reg = {c["name"]: c for c in (registry or []) if isinstance(c, dict) and c.get("name")}
    if not reg:
        return [None for _ in msgs]
    created: dict[str, int] = {}
    archived: dict[str, int] = {}
    for m in msgs:
        ctrl = control_of(m)
        if not ctrl:
            continue
        op = ctrl.get("op")
        ch = ctrl.get("channel")
        seq = int(m.get("seq") or 0)
        if op == "create" and ch:
            created[ch] = seq
        elif op == "archive" and ch:
            archived[ch] = seq

    fns: list[Callable[[str], bool] | None] = []
    for m in msgs:
        seq = int(m.get("seq") or 0)

        def _make_check(at_seq: int) -> Callable[[str], bool]:
            def _is_active(c: str) -> bool:
                info = reg.get(c)
                if not info:
                    return False
                if c in created and at_seq < created[c]:
                    return False
                if info.get("archived"):
                    return c in archived and at_seq < archived[c]
                return True

            return _is_active

        fns.append(_make_check(seq))
    return fns


def direct_mentions_in(
    text: str,
    name: str,
    eff_set: list[str],
    active_fn: Callable[[str], bool] | None,
) -> bool:
    """Whether text directly calls on name (@name, copy prefix, or active @#channel), excluding @all."""
    if _named((text or "").lower(), (name or "").lower()):
        return True
    if active_fn is None:
        return False
    has_all = ALL in eff_set
    return any(
        c != MAIN and (has_all or c in eff_set) and active_fn(c)
        for c in channel_mentions(text)
    )


def mentions_in(
    text: str,
    name: str,
    eff_set: list[str],
    active_fn: Callable[[str], bool] | None,
) -> bool:
    if mentions(text, name):
        return True
    return direct_mentions_in(text, name, eff_set, active_fn)


def sees_in(
    name: str,
    eff_set: list[str],
    msg: dict[str, Any],
    active_fn: Callable[[str], bool] | None,
) -> bool:
    ch = channel_of(msg)
    if ch == MAIN or msg.get("agent") == name:
        return True
    if ALL in eff_set or ch in eff_set:
        return True
    return mentions_in(str(msg.get("text") or ""), name, eff_set, active_fn)


def counts_unread(msg: dict[str, Any]) -> bool:
    return control_of(msg) is None


def member_view(
    name: str,
    role: str | None,
    current: list[str] | None,
    msgs: list[dict[str, Any]],
    registry: list[dict[str, Any]] | None,
) -> tuple[list[bool], list[bool]]:
    sets = channels_at(name, current, msgs)
    actives = active_at(registry, msgs)
    visible = [
        sees_in(name, effective_channels(role, sets[i], name), m, actives[i])
        for i, m in enumerate(msgs)
    ]
    unread = [visible[i] and counts_unread(m) for i, m in enumerate(msgs)]
    return visible, unread


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class SwarmBoard:
    """File-backed, lock-synchronized swarm board."""

    def __init__(self, swarm_dir: Path) -> None:
        self.swarm_dir = swarm_dir
        self.swarm_json_path = swarm_dir / "swarm.json"
        self.members_json_path = swarm_dir / "members.json"
        self.board_jsonl_path = swarm_dir / "board.jsonl"
        self.plan_json_path = swarm_dir / "plan.json"
        self.lock_path = swarm_dir / "board.lock"

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    def _try_clear_stale_lock(self) -> bool:
        try:
            raw = self.lock_path.read_text(encoding="utf-8", errors="ignore").strip()
            age = time.time() - self.lock_path.stat().st_mtime
        except OSError:
            return False
        pid = 0
        try:
            info = json.loads(raw)
            pid = int(info.get("pid") or 0)
        except Exception:
            if raw.isdigit():
                pid = int(raw)
        is_stale = age >= LOCK_STALE_SECONDS or (pid > 0 and not self._pid_alive(pid))
        if not is_stale:
            return False
        try:
            self.lock_path.unlink()
            return True
        except OSError:
            return False

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        """Cross-platform atomic O_CREAT|O_EXCL lockfile with PID/age stale recovery."""
        self.swarm_dir.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + LOCK_ACQUIRE_TIMEOUT
        token = f"{os.getpid()}:{uuid.uuid4().hex}"
        acquired = False
        while True:
            try:
                fd = os.open(
                    str(self.lock_path),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                )
                try:
                    payload = json.dumps({"pid": os.getpid(), "token": token, "at": utc_now_iso()})
                    os.write(fd, payload.encode("utf-8"))
                finally:
                    os.close(fd)
                acquired = True
                break
            except FileExistsError:
                if self._try_clear_stale_lock():
                    continue
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for board lock: {self.lock_path}")
                time.sleep(0.02)
        try:
            yield
        finally:
            if acquired:
                try:
                    raw = self.lock_path.read_text(encoding="utf-8", errors="ignore")
                    if token in raw:
                        self.lock_path.unlink()
                except OSError:
                    pass

    def _require_initialized(self) -> None:
        if not self.swarm_json_path.exists() or not self.members_json_path.exists():
            raise FileNotFoundError(
                f"Swarm not initialized at {self.swarm_dir}. Run `init` first."
            )

    def _load_swarm_meta(self) -> dict[str, Any]:
        return json.loads(self.swarm_json_path.read_text(encoding="utf-8"))

    def _load_members_doc(self) -> dict[str, Any]:
        doc = json.loads(self.members_json_path.read_text(encoding="utf-8"))
        doc.setdefault("title", "")
        doc.setdefault("members", {})
        doc.setdefault("channels", [])
        return doc

    def _save_members_doc(self, doc: dict[str, Any]) -> None:
        _atomic_write_json(self.members_json_path, doc)

    def _load_messages(self) -> list[dict[str, Any]]:
        if not self.board_jsonl_path.exists():
            return []
        msgs: list[dict[str, Any]] = []
        with open(self.board_jsonl_path, "r", encoding="utf-8") as fh:
            for line in fh:
                raw = line.strip()
                if not raw:
                    continue
                msgs.append(json.loads(raw))
        return msgs

    def _append_message(self, msg: dict[str, Any]) -> dict[str, Any]:
        msgs = self._load_messages()
        next_seq = (int(msgs[-1]["seq"]) + 1) if msgs else 1
        record = {"seq": next_seq, **msg}
        with open(self.board_jsonl_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return record

    def _validate_worker_name(self, name: str) -> str:
        clean = name.strip().lower()
        if not MEMBER_NAME_RE.match(clean):
            raise ValueError(
                f"Invalid worker name {name!r}: must match ^[a-z0-9][a-z0-9_-]{{0,23}}$"
            )
        if clean in RESERVED_MEMBER_NAMES or clean.startswith("coordinator-"):
            raise ValueError(f"Reserved worker name: {clean!r}")
        return clean

    def _validate_channel_name(self, channel: str) -> str:
        clean = channel.strip().lower().lstrip("#")
        if not CHANNEL_NAME_RE.match(clean) or clean in RESERVED_CHANNEL_NAMES:
            raise ValueError(
                f"Invalid or reserved channel name {channel!r}: "
                "must match ^[a-z][a-z0-9-]{0,23}$ and not be main/all/here"
            )
        return clean

    def _active_channel_checker(self, registry: list[dict[str, Any]]) -> Callable[[str], bool]:
        by_name = {c["name"]: c for c in registry if isinstance(c, dict) and c.get("name")}
        return lambda c: bool(c in by_name and not by_name[c].get("archived"))

    def init(self, swarm_id: str, title: str = "", workdir: str = "") -> dict[str, Any]:
        with self.locked():
            if self.swarm_json_path.exists():
                meta = self._load_swarm_meta()
                return {
                    "status": "already_initialized",
                    "swarm_id": meta["swarm_id"],
                    "swarm_dir": str(self.swarm_dir),
                    "title": meta.get("title", ""),
                }
            now = utc_now_iso()
            meta = {
                "version": 1,
                "backend": "local-board",
                "swarm_id": swarm_id,
                "title": title,
                "workdir": workdir or os.getcwd(),
                "created_at": now,
            }
            members_doc = {
                "title": title,
                "members": {
                    "coordinator": {
                        "role": "coordinator",
                        "state": "working",
                        "workspace": "inherit",
                        "channels": [ALL],
                        "added_by": None,
                        "added_at": now,
                        "last_read_seq": 0,
                        "wait_since": 0,
                        "wake_mode": "working",
                        "last_post_seq": 0,
                        "last_post_at": None,
                        "subagent_id": None,
                        "killed": False,
                        "killed_at": None,
                    }
                },
                "channels": [],
            }
            _atomic_write_json(self.swarm_json_path, meta)
            self._save_members_doc(members_doc)
            self.board_jsonl_path.touch(exist_ok=True)
            return {
                "status": "initialized",
                "swarm_id": swarm_id,
                "swarm_dir": str(self.swarm_dir),
                "title": title,
                "workdir": meta["workdir"],
            }

    def set_title(self, title: str) -> dict[str, Any]:
        with self.locked():
            self._require_initialized()
            meta = self._load_swarm_meta()
            doc = self._load_members_doc()
            meta["title"] = title
            doc["title"] = title
            _atomic_write_json(self.swarm_json_path, meta)
            self._save_members_doc(doc)
            return {"status": "ok", "swarm_id": meta["swarm_id"], "title": title}

    def add(
        self,
        name: str,
        brief: str,
        *,
        role: str = "worker",
        n: int | None = None,
        tasks: list[str] | None = None,
        channels: list[str] | None = None,
        workspace: str = "inherit",
        added_by: str = "coordinator",
        subagent_id: str | None = None,
    ) -> dict[str, Any]:
        if role not in VALID_ROLES or role == "coordinator":
            raise ValueError(f"Invalid role {role!r}; choose from worker/verifier/monitor/narrator")
        if workspace not in VALID_WORKSPACES:
            raise ValueError(f"Invalid workspace {workspace!r}; choose from inherit/share/branch")
        if not brief.strip():
            raise ValueError("Brief must not be empty")
        if n is not None and tasks:
            raise ValueError("Specify at most one of --n or --tasks")
        if n is not None and n < 1:
            raise ValueError("--n must be >= 1")

        base = self._validate_worker_name(name)
        targets: list[tuple[str, str]] = []
        if tasks:
            for idx, slice_text in enumerate(tasks, start=1):
                wname = self._validate_worker_name(f"{base}-{idx}")
                full_brief = f"{brief.strip()}\n\nAssigned slice: {slice_text.strip()}"
                targets.append((wname, full_brief))
        elif n is not None and n > 1:
            for idx in range(1, n + 1):
                wname = self._validate_worker_name(f"{base}-{idx}")
                targets.append((wname, brief.strip()))
        else:
            targets.append((base, brief.strip()))

        with self.locked():
            self._require_initialized()
            doc = self._load_members_doc()
            members = doc["members"]
            registry = doc["channels"]

            if added_by not in members or members[added_by].get("killed"):
                raise ValueError(f"Adder {added_by!r} is not a live swarm member")

            # Resolve channels: explicit list > inherit from non-coordinator adder > role default
            resolved_channels: list[str] | None
            if channels is not None:
                clean_chs = [self._validate_channel_name(c) for c in channels if c.strip()]
                reg_map = {c["name"]: c for c in registry}
                for ch in clean_chs:
                    if ch not in reg_map:
                        raise ValueError(f"Unknown channel #{ch}; create it first")
                    if reg_map[ch].get("archived"):
                        raise ValueError(f"Channel #{ch} is archived")
                resolved_channels = clean_chs
            elif role in ("monitor", "narrator") or ROLE_WORKER_RE.match(base):
                resolved_channels = [ALL]
            elif added_by != "coordinator":
                adder_chs = members[added_by].get("channels")
                resolved_channels = list(adder_chs) if isinstance(adder_chs, list) else []
            else:
                resolved_channels = []

            for wname, _ in targets:
                if wname in members:
                    prev = members[wname]
                    if prev.get("killed"):
                        raise ValueError(
                            f"Worker name {wname!r} was previously killed and cannot be reused"
                        )
                    raise ValueError(f"Worker {wname!r} already exists in swarm")

            post_channel = (
                resolved_channels[0]
                if resolved_channels and resolved_channels[0] != ALL
                else MAIN
            )
            now_iso = utc_now_iso()
            now_board = utc_now_board()
            added_names: list[str] = []
            brief_seqs: list[int] = []
            last_seq = 0

            for wname, wbrief in targets:
                prefix = f"@{wname} "
                text = wbrief if wbrief.lower().startswith(prefix.lower()) else f"{prefix}{wbrief}"
                msg_payload: dict[str, Any] = {
                    "agent": added_by,
                    "text": text,
                    "time": now_board,
                    "kind": "brief",
                    "request_id": str(uuid.uuid4()),
                }
                if post_channel != MAIN:
                    msg_payload["channel"] = post_channel
                posted = self._append_message(msg_payload)
                seq = int(posted["seq"])
                last_seq = seq
                brief_seqs.append(seq)
                added_names.append(wname)

                members[wname] = {
                    "role": role,
                    "state": "working",
                    "workspace": workspace,
                    "channels": list(resolved_channels),
                    "added_by": added_by,
                    "added_at": now_iso,
                    "last_read_seq": seq,
                    "wait_since": seq,
                    "wake_mode": "working",
                    "last_post_seq": 0,
                    "last_post_at": None,
                    "subagent_id": subagent_id if len(targets) == 1 else None,
                    "killed": False,
                    "killed_at": None,
                }

            members[added_by]["last_post_seq"] = last_seq
            members[added_by]["last_post_at"] = now_board
            members[added_by]["last_read_seq"] = max(
                int(members[added_by].get("last_read_seq") or 0), last_seq
            )
            self._save_members_doc(doc)
            return {
                "status": "added",
                "added": added_names,
                "role": role,
                "workspace": workspace,
                "channels": resolved_channels,
                "brief_channel": post_channel,
                "brief_seqs": brief_seqs,
                "head": last_seq,
            }

    def set_state(
        self,
        name: str,
        state: str,
        *,
        wake_mode: str | None = None,
        wait_since: int | None = None,
        subagent_id: str | None = None,
    ) -> dict[str, Any]:
        if state not in VALID_STATES:
            raise ValueError(f"Invalid state {state!r}; expected one of {sorted(VALID_STATES)}")
        if wake_mode is not None and wake_mode not in VALID_WAKE_MODES:
            raise ValueError(f"Invalid wake_mode {wake_mode!r}")

        with self.locked():
            self._require_initialized()
            doc = self._load_members_doc()
            members = doc["members"]
            if name not in members:
                raise KeyError(f"Unknown member: {name!r}")
            m = members[name]
            if m.get("killed") and state != "killed":
                raise ValueError(f"Member {name!r} is killed and cannot be revived")
            m["state"] = state
            if state == "killed":
                m["killed"] = True
                m["killed_at"] = utc_now_iso()
                m["wake_mode"] = "working"
            elif state == "working":
                m["wake_mode"] = wake_mode or "working"
            elif state == "waiting":
                m["wake_mode"] = wake_mode or (
                    m["wake_mode"] if m.get("wake_mode") in ("mentions", "anything") else "mentions"
                )
            if wait_since is not None:
                m["wait_since"] = int(wait_since)
            if subagent_id is not None:
                m["subagent_id"] = subagent_id
            self._save_members_doc(doc)
            return {"status": "ok", "name": name, "state": m["state"], "wake_mode": m["wake_mode"]}

    def kill(self, name: str, *, by: str = "coordinator") -> dict[str, Any]:
        clean = name.strip().lower()
        if clean == "coordinator":
            raise ValueError("Cannot kill coordinator")
        with self.locked():
            self._require_initialized()
            doc = self._load_members_doc()
            members = doc["members"]
            if by not in members or members[by].get("killed"):
                raise ValueError(f"Caller {by!r} is not a live member")

            # Match exact member or numbered group `<name>-<digits>`
            targets: list[str] = []
            if clean in members:
                targets = [clean]
            else:
                group_re = re.compile(rf"^{re.escape(clean)}-\d+$")
                targets = sorted(
                    mname for mname, info in members.items()
                    if group_re.match(mname) and not info.get("killed")
                )
            if not targets:
                raise KeyError(f"No live member or numbered group matching {clean!r}")

            for t in targets:
                if by != "coordinator" and members[t].get("added_by") != by:
                    raise PermissionError(
                        f"Member {by!r} cannot kill {t!r} (added_by={members[t].get('added_by')!r})"
                    )

            now_iso = utc_now_iso()
            killed_now: list[str] = []
            for t in targets:
                if not members[t].get("killed"):
                    members[t]["state"] = "killed"
                    members[t]["killed"] = True
                    members[t]["killed_at"] = now_iso
                    members[t]["wake_mode"] = "working"
                    killed_now.append(t)

            orphaned = sorted(
                mname
                for mname, info in members.items()
                if not info.get("killed") and info.get("added_by") in set(targets)
            )
            self._save_members_doc(doc)
            return {
                "status": "killed",
                "killed": killed_now,
                "orphaned_helpers": orphaned,
            }

    def channel_op(
        self,
        op: str,
        *,
        channel: str | None = None,
        topic: str = "",
        member_name: str | None = None,
        agent: str = "coordinator",
    ) -> dict[str, Any]:
        with self.locked():
            self._require_initialized()
            doc = self._load_members_doc()
            members = doc["members"]
            registry = doc["channels"]

            if op == "list":
                counts: dict[str, int] = {}
                for info in members.values():
                    if info.get("killed"):
                        continue
                    chs = info.get("channels") or []
                    if ALL in chs:
                        continue
                    for ch in chs:
                        counts[ch] = counts.get(ch, 0) + 1
                items = [
                    {
                        "name": c["name"],
                        "topic": c.get("topic", ""),
                        "created_by": c.get("created_by", ""),
                        "archived": bool(c.get("archived", False)),
                        "subscribers": counts.get(c["name"], 0),
                    }
                    for c in registry
                ]
                return {"status": "ok", "channels": items}

            if agent not in members or members[agent].get("killed"):
                raise ValueError(f"Agent {agent!r} is not a live member")
            if not channel:
                raise ValueError(f"--channel is required for op={op!r}")
            ch = self._validate_channel_name(channel)
            reg_map = {c["name"]: c for c in registry}

            if op == "create":
                if ch in reg_map:
                    raise ValueError(f"Channel #{ch} already exists")
                entry = {"name": ch, "topic": topic, "created_by": agent, "archived": False}
                registry.append(entry)
                posted = self._append_message(
                    {
                        "agent": agent,
                        "text": f"created channel #{ch}" + (f": {topic}" if topic else ""),
                        "time": utc_now_board(),
                        "channel": MAIN,
                        "control": {"op": "create", "channel": ch, "topic": topic},
                        "request_id": str(uuid.uuid4()),
                    }
                )
                self._save_members_doc(doc)
                return {"status": "created", "channel": entry, "seq": posted["seq"]}

            if ch not in reg_map:
                raise KeyError(f"Unknown channel #{ch}")

            if op == "archive":
                if reg_map[ch].get("archived"):
                    return {"status": "already_archived", "channel": ch}
                reg_map[ch]["archived"] = True
                posted = self._append_message(
                    {
                        "agent": agent,
                        "text": f"archived channel #{ch}",
                        "time": utc_now_board(),
                        "channel": MAIN,
                        "control": {"op": "archive", "channel": ch},
                        "request_id": str(uuid.uuid4()),
                    }
                )
                self._save_members_doc(doc)
                return {"status": "archived", "channel": ch, "seq": posted["seq"]}

            if op in ("subscribe", "unsubscribe"):
                if not member_name or member_name not in members or members[member_name].get("killed"):
                    raise ValueError(f"Target member {member_name!r} is not a live member")
                if agent != "coordinator" and agent != member_name and members[member_name].get("added_by") != agent:
                    raise PermissionError(
                        f"{agent!r} may only move itself or its own helpers"
                    )
                if op == "subscribe" and reg_map[ch].get("archived"):
                    raise ValueError(f"Cannot subscribe to archived channel #{ch}")

                prev_raw = members[member_name].get("channels")
                prev_list = list(prev_raw) if isinstance(prev_raw, list) else None
                if prev_list == [ALL]:
                    return {"status": "unchanged", "member": member_name, "channels": [ALL]}
                next_list = list(prev_list or [])
                if op == "subscribe" and ch not in next_list:
                    next_list.append(ch)
                elif op == "unsubscribe" and ch in next_list:
                    next_list.remove(ch)

                members[member_name]["channels"] = next_list
                posted = self._append_message(
                    {
                        "agent": agent,
                        "text": f"{op}d {member_name} {'to' if op == 'subscribe' else 'from'} #{ch}",
                        "time": utc_now_board(),
                        "channel": MAIN,
                        "control": {
                            "op": op,
                            "channel": ch,
                            "members": [member_name],
                            "prev": {member_name: prev_list},
                            "next": {member_name: next_list},
                        },
                        "request_id": str(uuid.uuid4()),
                    }
                )
                self._save_members_doc(doc)
                return {
                    "status": op + "d",
                    "member": member_name,
                    "channel": ch,
                    "channels": next_list,
                    "seq": posted["seq"],
                }

            raise ValueError(f"Unknown channel op: {op!r}")

    def post(
        self,
        agent: str,
        text: str,
        *,
        channel: str | None = None,
        kind: str | None = None,
    ) -> dict[str, Any]:
        if not text or not text.strip():
            raise ValueError("Message text must not be empty")
        with self.locked():
            self._require_initialized()
            doc = self._load_members_doc()
            members = doc["members"]
            registry = doc["channels"]

            if agent not in members:
                raise KeyError(f"Unknown member: {agent!r}")
            if members[agent].get("killed"):
                raise ValueError(f"Killed member {agent!r} cannot post")

            reg_map = {c["name"]: c for c in registry}
            if channel:
                target_ch = channel.strip().lower().lstrip("#")
                if target_ch != MAIN:
                    if target_ch not in reg_map:
                        raise KeyError(f"Unknown channel #{target_ch}")
                    if reg_map[target_ch].get("archived"):
                        raise ValueError(f"Channel #{target_ch} is archived")
            else:
                agent_chs = members[agent].get("channels") or []
                non_star = [c for c in agent_chs if c != ALL]
                target_ch = non_star[0] if non_star and not reg_map.get(non_star[0], {}).get("archived") else MAIN

            ch_mentions = channel_mentions(text)
            refused_channel_mentions = [c for c in ch_mentions if c == MAIN]

            now_board = utc_now_board()
            payload: dict[str, Any] = {
                "agent": agent,
                "text": text,
                "time": now_board,
                "request_id": str(uuid.uuid4()),
            }
            if target_ch != MAIN:
                payload["channel"] = target_ch
            if kind:
                payload["kind"] = kind

            posted = self._append_message(payload)
            seq = int(posted["seq"])

            members[agent]["last_post_seq"] = seq
            members[agent]["last_post_at"] = now_board
            members[agent]["last_read_seq"] = max(int(members[agent].get("last_read_seq") or 0), seq)

            active_fn = self._active_channel_checker(registry)
            woken: list[str] = []
            revived: list[str] = []
            for mname, info in members.items():
                if mname == agent or info.get("killed"):
                    continue
                eff = effective_channels(info.get("role"), info.get("channels"), mname)
                called = mentions_in(text, mname, eff, active_fn)
                sees_area = target_ch == MAIN or ALL in eff or target_ch in eff
                wake_mode = info.get("wake_mode", "mentions")
                if called or (wake_mode == "anything" and sees_area):
                    woken.append(mname)
                    if info.get("state") == "stopped" and called:
                        info["state"] = "waiting"
                        revived.append(mname)

            self._save_members_doc(doc)
            res: dict[str, Any] = {
                "status": "posted",
                "seq": seq,
                "agent": agent,
                "channel": target_ch,
                "woken": sorted(woken),
            }
            if revived:
                res["revived"] = sorted(revived)
            if refused_channel_mentions:
                res["warning"] = "@#main is refused (use @all instead) and wakes nobody"
            return res

    def status(self, *, include_killed: bool = False) -> dict[str, Any]:
        with self.locked():
            self._require_initialized()
            meta = self._load_swarm_meta()
            doc = self._load_members_doc()
            msgs = self._load_messages()
            head = int(msgs[-1]["seq"]) if msgs else 0
            registry = doc["channels"]

            rows: list[dict[str, Any]] = []
            killed_count = 0
            for mname, info in sorted(doc["members"].items()):
                if info.get("killed"):
                    killed_count += 1
                    if not include_killed:
                        continue
                _, unread_flags = member_view(
                    mname, info.get("role"), info.get("channels"), msgs, registry
                )
                last_read = int(info.get("last_read_seq") or 0)
                unread = sum(
                    1
                    for i, m in enumerate(msgs)
                    if unread_flags[i] and int(m.get("seq") or 0) > last_read
                )
                parked_on = (
                    f"{info.get('wake_mode', 'mentions')} after #{info.get('wait_since', 0)}"
                    if info.get("state") == "waiting"
                    else info.get("state", "working")
                )
                rows.append(
                    {
                        "name": mname,
                        "role": info.get("role", "worker"),
                        "state": info.get("state", "working"),
                        "workspace": info.get("workspace", "inherit"),
                        "channels": effective_channels(info.get("role"), info.get("channels"), mname),
                        "added_by": info.get("added_by"),
                        "subagent_id": info.get("subagent_id"),
                        "parked_on": parked_on,
                        "last_read_seq": last_read,
                        "wait_since": int(info.get("wait_since") or 0),
                        "last_post_seq": int(info.get("last_post_seq") or 0),
                        "last_post_at": info.get("last_post_at"),
                        "unread": unread,
                    }
                )
            return {
                "swarm_id": meta["swarm_id"],
                "title": doc.get("title") or meta.get("title", ""),
                "head": head,
                "live_count": len(doc["members"]) - killed_count,
                "killed_count": killed_count,
                "channels": registry,
                "members": rows,
            }

    def read(
        self,
        *,
        agent: str | None = None,
        since: int | None = None,
        limit: int = 20,
        seqs: list[int] | None = None,
        channel: str | None = None,
        status_only: bool = False,
        advance_cursor: bool = True,
    ) -> dict[str, Any]:
        if status_only:
            return self.status(include_killed=False)
        with self.locked():
            self._require_initialized()
            doc = self._load_members_doc()
            members = doc["members"]
            registry = doc["channels"]
            msgs = self._load_messages()
            head = int(msgs[-1]["seq"]) if msgs else 0

            if agent and agent not in members:
                raise KeyError(f"Unknown member: {agent!r}")

            if seqs is not None:
                wanted = set(seqs)
                selected = [m for m in msgs if int(m.get("seq") or 0) in wanted]
                return {"messages": selected, "head": head}

            # Filter visibility
            if channel == ALL:
                visible_msgs = msgs
            elif channel:
                ch_clean = channel.strip().lower().lstrip("#")
                visible_msgs = [m for m in msgs if channel_of(m) == ch_clean]
            elif agent:
                info = members[agent]
                vis_flags, _ = member_view(
                    agent, info.get("role"), info.get("channels"), msgs, registry
                )
                visible_msgs = [m for m, v in zip(msgs, vis_flags) if v]
            else:
                visible_msgs = msgs

            if since is not None:
                filtered = [m for m in visible_msgs if int(m.get("seq") or 0) > since]
                selected = filtered[:limit] if limit > 0 else filtered
            else:
                selected = visible_msgs[-limit:] if limit > 0 else visible_msgs

            if agent and advance_cursor and selected:
                highest = max(int(m.get("seq") or 0) for m in selected)
                members[agent]["last_read_seq"] = max(
                    int(members[agent].get("last_read_seq") or 0), highest
                )
                self._save_members_doc(doc)

            return {"messages": selected, "head": head}

    def wait(
        self,
        agent: str,
        since: int,
        *,
        mentions_only: bool = True,
        timeout: float = 30.0,
        poll_interval: float = 0.25,
    ) -> dict[str, Any]:
        wake_mode = "mentions" if mentions_only else "anything"
        with self.locked():
            self._require_initialized()
            doc = self._load_members_doc()
            if agent not in doc["members"]:
                raise KeyError(f"Unknown member: {agent!r}")
            if doc["members"][agent].get("killed"):
                raise ValueError(f"Killed member {agent!r} cannot wait")
            doc["members"][agent]["state"] = "waiting"
            doc["members"][agent]["wake_mode"] = wake_mode
            doc["members"][agent]["wait_since"] = int(since)
            self._save_members_doc(doc)

        deadline = time.monotonic() + max(0.0, timeout)
        last_stat: tuple[tuple[int, int, int], tuple[int, int, int]] | None = None

        while True:
            b_st = self.board_jsonl_path.stat() if self.board_jsonl_path.exists() else None
            m_st = self.members_json_path.stat() if self.members_json_path.exists() else None
            cur_stat = (
                (b_st.st_ino, b_st.st_mtime_ns, b_st.st_size) if b_st else (0, 0, 0),
                (m_st.st_ino, m_st.st_mtime_ns, m_st.st_size) if m_st else (0, 0, 0),
            )
            if cur_stat != last_stat:
                last_stat = cur_stat
                with self.locked():
                    doc = self._load_members_doc()
                    info = doc["members"][agent]
                    msgs = self._load_messages()
                    head = int(msgs[-1]["seq"]) if msgs else 0
                    if info.get("killed"):
                        return {"woken": False, "killed": True, "head": head, "since": since, "messages": []}
                    registry = doc["channels"]
                    vis_flags, _ = member_view(
                        agent, info.get("role"), info.get("channels"), msgs, registry
                    )
                    sets = channels_at(agent, info.get("channels"), msgs)
                    actives = active_at(registry, msgs)

                    triggers: list[dict[str, Any]] = []
                    for i, m in enumerate(msgs):
                        seq = int(m.get("seq") or 0)
                        if seq <= since or m.get("agent") == agent or not counts_unread(m):
                            continue
                        if not vis_flags[i]:
                            continue
                        eff = effective_channels(info.get("role"), sets[i], agent)
                        if mentions_only:
                            if mentions_in(str(m.get("text") or ""), agent, eff, actives[i]):
                                triggers.append(m)
                        else:
                            triggers.append(m)

                    if triggers:
                        visible_after = [
                            m for m, v in zip(msgs, vis_flags) if v and int(m.get("seq") or 0) > since
                        ]
                        info["state"] = "working"
                        info["wake_mode"] = "working"
                        info["last_read_seq"] = max(
                            int(info.get("last_read_seq") or 0),
                            max(int(m["seq"]) for m in visible_after),
                        )
                        self._save_members_doc(doc)
                        return {
                            "woken": True,
                            "head": head,
                            "triggered_seqs": [int(m["seq"]) for m in triggers],
                            "messages": visible_after,
                        }

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with self.locked():
                    msgs = self._load_messages()
                    head = int(msgs[-1]["seq"]) if msgs else 0
                return {
                    "woken": False,
                    "timed_out": True,
                    "head": head,
                    "since": since,
                    "messages": [],
                }
            time.sleep(min(poll_interval, remaining))

    def stall_check(self) -> dict[str, Any]:
        """Deterministic stall detector matching Antigravity's swarm_monitor rules."""
        with self.locked():
            self._require_initialized()
            doc = self._load_members_doc()
            members = doc["members"]
            registry = doc["channels"]
            msgs = self._load_messages()
            head = int(msgs[-1]["seq"]) if msgs else 0

            # 1. Check coordinator [done] dormancy (unaddressed [done] with no @)
            for m in reversed(msgs):
                if m.get("agent") == "coordinator" and counts_unread(m):
                    txt = str(m.get("text") or "").strip()
                    if txt.lower().startswith("[done]") and "@" not in txt:
                        return {
                            "stalled": False,
                            "dormant": True,
                            "reason": "coordinator_done",
                            "done_seq": m["seq"],
                            "head": head,
                        }
                    break

            def _is_observer(mname: str) -> bool:
                minfo = members.get(mname) or {}
                return minfo.get("role") in ("monitor", "narrator") or bool(ROLE_WORKER_RE.match(mname))

            live = {
                n: info for n, info in members.items() if not info.get("killed")
            }
            non_observer_workers = {
                n: info
                for n, info in live.items()
                if n != "coordinator" and not _is_observer(n)
            }
            if not non_observer_workers:
                return {
                    "stalled": False,
                    "dormant": True,
                    "reason": "no_active_workers",
                    "head": head,
                }

            working = sorted(
                n
                for n, info in live.items()
                if not _is_observer(n) and info.get("state") == "working"
            )
            if working:
                return {
                    "stalled": False,
                    "dormant": False,
                    "reason": "members_working",
                    "working": working,
                    "head": head,
                }

            # Everyone (coordinator + all workers) is waiting or stopped.
            coord = live.get("coordinator", {})
            coord_read = int(coord.get("last_read_seq") or 0)
            actives = active_at(registry, msgs)
            worker_sets = {
                wname: channels_at(wname, info.get("channels"), msgs)
                for wname, info in non_observer_workers.items()
            }

            # Cause A: Unaddressed results / unread posts explicitly addressing coordinator
            unaddressed: list[int] = []
            unread_coord: list[int] = []
            for i, m in enumerate(msgs):
                seq = int(m.get("seq") or 0)
                poster = str(m.get("agent") or "")
                if seq <= coord_read or not counts_unread(m) or poster == "coordinator" or _is_observer(poster):
                    continue
                txt = str(m.get("text") or "")
                if mentions(txt, "coordinator"):
                    unread_coord.append(seq)
                    continue
                addressed_live_peer = any(
                    direct_mentions_in(
                        txt,
                        wname,
                        effective_channels(winfo.get("role"), worker_sets[wname][i], wname),
                        actives[i],
                    )
                    for wname, winfo in non_observer_workers.items()
                    if wname != poster
                )
                if not addressed_live_peer:
                    unaddressed.append(seq)

            if unaddressed:
                refs = ", ".join(f"#{s}" for s in unaddressed)
                return {
                    "stalled": True,
                    "dormant": False,
                    "cause": "unaddressed_result",
                    "target": "coordinator",
                    "seqs": unaddressed,
                    "suggested_post": (
                        f"@coordinator [stall] {refs} posted after your last read (#{coord_read}) "
                        "without naming @coordinator; all members are waiting."
                    ),
                    "head": head,
                }

            if unread_coord:
                refs = ", ".join(f"#{s}" for s in unread_coord)
                return {
                    "stalled": True,
                    "dormant": False,
                    "cause": "coordinator_unread",
                    "target": "coordinator",
                    "seqs": unread_coord,
                    "suggested_post": (
                        f"@coordinator [stall] unread posts {refs} (your last read is #{coord_read}); "
                        "all members are waiting."
                    ),
                    "head": head,
                }

            # Cause B: Unanswered direct @mention (or @#channel) to a waiting/stopped worker
            for wname, info in sorted(non_observer_workers.items()):
                last_post = int(info.get("last_post_seq") or 0)
                sets = worker_sets[wname]
                unanswered: list[int] = []
                for i, m in enumerate(msgs):
                    seq = int(m.get("seq") or 0)
                    poster = str(m.get("agent") or "")
                    if seq <= last_post or not counts_unread(m) or poster == wname or _is_observer(poster):
                        continue
                    eff = effective_channels(info.get("role"), sets[i], wname)
                    if direct_mentions_in(str(m.get("text") or ""), wname, eff, actives[i]):
                        unanswered.append(seq)
                if unanswered:
                    last_mention = unanswered[-1]
                    return {
                        "stalled": True,
                        "dormant": False,
                        "cause": "unanswered_mention",
                        "target": wname,
                        "seqs": unanswered,
                        "suggested_post": f"@{wname} [stall] #{last_mention} is for you.",
                        "head": head,
                    }

            # Cause C: Fallback — everyone waiting with no active assignment
            summary = ", ".join(
                f"{n}(last=#{info.get('last_post_seq', 0)})"
                for n, info in sorted(non_observer_workers.items())
            )
            return {
                "stalled": True,
                "dormant": False,
                "cause": "all_waiting",
                "target": "coordinator",
                "seqs": [head] if head else [],
                "suggested_post": f"@coordinator [stall] everyone is waiting (head=#{head}): {summary}.",
                "head": head,
            }

    def plan(self, data: dict[str, Any] | None = None) -> dict[str, Any]:
        with self.locked():
            self._require_initialized()
            if data is None:
                if not self.plan_json_path.exists():
                    return {"status": "empty", "plan": None}
                return {"status": "ok", "plan": json.loads(self.plan_json_path.read_text(encoding="utf-8"))}
            _atomic_write_json(self.plan_json_path, data)
            return {"status": "saved", "path": str(self.plan_json_path), "plan": data}


def _format_human(cmd: str, result: dict[str, Any]) -> str:
    if cmd == "status" or (cmd == "read" and "members" in result):
        lines = [
            f"Swarm: {result.get('swarm_id')} | Title: {result.get('title') or '(untitled)'} "
            f"| Head: #{result.get('head', 0)} | Live: {result.get('live_count', 0)} "
            f"| Killed: {result.get('killed_count', 0)}",
            f"{'MEMBER':<16} {'ROLE':<11} {'STATE':<9} {'READ':<6} {'POST':<6} {'UNREAD':<6} {'CHANNELS':<14} {'PARKED ON'}",
        ]
        for m in result.get("members", []):
            chs = ",".join(m.get("channels") or ["main"])
            lines.append(
                f"{m['name']:<16} {m['role']:<11} {m['state']:<9} "
                f"#{m['last_read_seq']:<5} #{m['last_post_seq']:<5} {m['unread']:<6} "
                f"{chs:<14} {m['parked_on']}"
            )
        return "\n".join(lines)
    if cmd == "read" and "messages" in result:
        lines = [f"Board head: #{result.get('head', 0)} ({len(result['messages'])} shown)"]
        for m in result["messages"]:
            ch = f" [#{m['channel']}]" if m.get("channel") and m["channel"] != MAIN else ""
            lines.append(f"#{m['seq']} [{m.get('time', '')}] {m.get('agent', '?')}{ch}: {m.get('text', '')}")
        return "\n".join(lines)
    return json.dumps(result, indent=2, ensure_ascii=False)


def _resolve_swarm_id(args: argparse.Namespace, allow_generate: bool = False) -> str:
    sid = (
        getattr(args, "swarm", None)
        or os.environ.get("SWARM_ID", "").strip()
        or os.environ.get("HERMES_SWARM_ID", "").strip()
    )
    if sid:
        return sid
    if allow_generate:
        return f"swarm-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    raise SystemExit("error: --swarm <id> (or SWARM_ID env var) is required")


def build_parser() -> argparse.ArgumentParser:
    top_common = argparse.ArgumentParser(add_help=False)
    top_common.add_argument("--swarm", default=None, help="Swarm ID (or set SWARM_ID)")
    top_common.add_argument("--json", action="store_true", default=False, help="Output structured JSON (default)")
    top_common.add_argument("--human", action="store_true", default=False, help="Output human-readable text")

    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument("--swarm", default=argparse.SUPPRESS, help="Swarm ID (or set SWARM_ID)")
    sub_common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON (default)")
    sub_common.add_argument("--human", action="store_true", default=argparse.SUPPRESS, help="Output human-readable text")

    parser = argparse.ArgumentParser(
        prog="swarm_board.py",
        description="Persistent shared message board CLI for parallel multi-agent swarms.",
        parents=[top_common],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", parents=[sub_common], help="Initialize a new swarm board")
    p_init.add_argument("--title", default="", help="Short swarm title")
    p_init.add_argument("--workdir", default="", help="Workspace directory path")

    p_title = sub.add_parser("title", parents=[sub_common], help="Set or update swarm title")
    p_title.add_argument("--title", required=True, help="Short swarm title")

    p_add = sub.add_parser("add", parents=[sub_common], help="Add worker(s) and post public brief(s)")
    p_add.add_argument("--name", required=True, help="Worker name (or group prefix with --n/--tasks)")
    p_add.add_argument("--brief", required=True, help="Public self-contained assignment brief")
    p_add.add_argument("--role", default="worker", choices=sorted(VALID_ROLES - {"coordinator"}))
    p_add.add_argument("--n", type=int, default=None, help="Spawn N homogeneous copies (<name>-1..N)")
    p_add.add_argument("--tasks", nargs="+", default=None, help="Per-worker task slices (<name>-1..K)")
    p_add.add_argument("--channels", default=None, help="Comma-separated channel names")
    p_add.add_argument("--workspace", default="inherit", choices=sorted(VALID_WORKSPACES))
    p_add.add_argument("--added-by", default="coordinator", help="Member adding this worker")
    p_add.add_argument("--subagent-id", default=None, help="Optional runtime subagent identifier")

    p_state = sub.add_parser("set-state", parents=[sub_common], help="Update a member's lifecycle state")
    p_state.add_argument("--name", required=True)
    p_state.add_argument("--state", required=True, choices=sorted(VALID_STATES))
    p_state.add_argument("--wake-mode", default=None, choices=sorted(VALID_WAKE_MODES))
    p_state.add_argument("--wait-since", type=int, default=None)
    p_state.add_argument("--subagent-id", default=None)

    p_kill = sub.add_parser("kill", parents=[sub_common], help="Permanently kill a worker or numbered group")
    p_kill.add_argument("--name", required=True, help="Worker name or numbered group prefix")
    p_kill.add_argument("--by", default="coordinator", help="Calling member (ownership enforced)")

    p_status = sub.add_parser("status", parents=[sub_common], help="Show roster and board status")
    p_status.add_argument("--include-killed", action="store_true")

    p_ch = sub.add_parser("channel", parents=[sub_common], help="Manage board channels")
    p_ch.add_argument("op", choices=["create", "subscribe", "unsubscribe", "list", "archive"])
    p_ch.add_argument("--channel", default=None, help="Channel name (without #)")
    p_ch.add_argument("--topic", default="", help="Channel topic (for create)")
    p_ch.add_argument("--name", default=None, help="Member name (for subscribe/unsubscribe)")
    p_ch.add_argument("--agent", default="coordinator", help="Acting member")

    p_post = sub.add_parser("post", parents=[sub_common], help="Post a message to the board")
    p_post.add_argument("--agent", required=True, help="Posting member name")
    p_post.add_argument("--text", required=True, help="Message body")
    p_post.add_argument("--channel", default=None, help="Target channel (default: member's primary)")
    p_post.add_argument("--kind", default=None, help="Optional message kind (e.g. brief, checkpoint)")

    p_read = sub.add_parser("read", parents=[sub_common], help="Read messages or live status table")
    p_read.add_argument("--agent", default=None, help="Reading member name (scopes view & advances cursor)")
    p_read.add_argument("--since", type=int, default=None, help="Read messages with seq > N")
    p_read.add_argument("--limit", type=int, default=20, help="Maximum messages to return (0 = all)")
    p_read.add_argument("--seqs", default=None, help="Comma-separated exact sequence numbers")
    p_read.add_argument("--channel", default=None, help="Specific channel or '*' for all channels")
    p_read.add_argument("--status", action="store_true", help="Return live member status table")
    p_read.add_argument("--no-advance", action="store_true", help="Do not advance member's last_read_seq")

    p_wait = sub.add_parser("wait", parents=[sub_common], help="Park and wait for matching board posts")
    p_wait.add_argument("--agent", required=True, help="Waiting member name")
    p_wait.add_argument("--since", type=int, required=True, help="Highest seq already read")
    wake_grp = p_wait.add_mutually_exclusive_group()
    wake_grp.add_argument("--mentions-only", dest="mentions_only", action="store_true", default=True)
    wake_grp.add_argument("--all-messages", dest="mentions_only", action="store_false")
    p_wait.add_argument("--timeout", type=float, default=30.0, help="Max wait seconds (0 = check once)")
    p_wait.add_argument("--poll-interval", type=float, default=0.25, help="Poll interval seconds")

    sub.add_parser("stall-check", parents=[sub_common], help="Run deterministic stall detection")

    p_plan = sub.add_parser("plan", parents=[sub_common], help="Read or write swarm plan.json")
    p_plan.add_argument("--set-json", default=None, help="Inline JSON string for plan.json")
    p_plan.add_argument("--file", default=None, help="Path to JSON file to store as plan.json")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.command

    try:
        swarm_id = _resolve_swarm_id(args, allow_generate=(cmd == "init"))
        board = SwarmBoard(get_swarm_dir(swarm_id))

        if cmd == "init":
            result = board.init(swarm_id, title=args.title, workdir=args.workdir)
        elif cmd == "title":
            result = board.set_title(args.title)
        elif cmd == "add":
            ch_list = [c.strip() for c in args.channels.split(",") if c.strip()] if args.channels else None
            result = board.add(
                args.name,
                args.brief,
                role=args.role,
                n=args.n,
                tasks=args.tasks,
                channels=ch_list,
                workspace=args.workspace,
                added_by=args.added_by,
                subagent_id=args.subagent_id,
            )
        elif cmd == "set-state":
            result = board.set_state(
                args.name,
                args.state,
                wake_mode=args.wake_mode,
                wait_since=args.wait_since,
                subagent_id=args.subagent_id,
            )
        elif cmd == "kill":
            result = board.kill(args.name, by=args.by)
        elif cmd == "status":
            result = board.status(include_killed=args.include_killed)
        elif cmd == "channel":
            result = board.channel_op(
                args.op,
                channel=args.channel,
                topic=args.topic,
                member_name=args.name,
                agent=args.agent,
            )
        elif cmd == "post":
            result = board.post(args.agent, args.text, channel=args.channel, kind=args.kind)
        elif cmd == "read":
            seq_list = [int(s.strip()) for s in args.seqs.split(",") if s.strip()] if args.seqs else None
            result = board.read(
                agent=args.agent,
                since=args.since,
                limit=args.limit,
                seqs=seq_list,
                channel=args.channel,
                status_only=args.status,
                advance_cursor=not args.no_advance,
            )
        elif cmd == "wait":
            result = board.wait(
                args.agent,
                args.since,
                mentions_only=args.mentions_only,
                timeout=args.timeout,
                poll_interval=args.poll_interval,
            )
        elif cmd == "stall-check":
            result = board.stall_check()
        elif cmd == "plan":
            if args.set_json:
                result = board.plan(json.loads(args.set_json))
            elif args.file:
                result = board.plan(json.loads(Path(args.file).read_text(encoding="utf-8")))
            else:
                result = board.plan(None)
        else:
            raise ValueError(f"Unhandled command: {cmd}")
    except Exception as exc:
        err = {"status": "error", "error": str(exc), "type": type(exc).__name__}
        print(json.dumps(err, ensure_ascii=False), file=sys.stderr)
        return 1

    if args.human and not args.json:
        print(_format_human(cmd, result))
    else:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Small, bounded JSON store shared by the bridge and the pairing CLI (Linux)."""

import fcntl
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .backend import ChatType
from .groups import MAX_AGE, GroupDecision, Groups, fingerprint

MAX_EVENTS = 1000
TICKET_TTL = 600


class TargetUnavailable(Exception):
    def __init__(self, code: str, message: str, status: int = 404):
        self.code = code
        self.message = message
        self.status = status
        super().__init__(message)


@dataclass(frozen=True)
class Route:
    chat_type: ChatType
    target: str
    msg_id: str

    @classmethod
    def from_record(cls, item: dict) -> "Route":
        target = item["group_openid"] if item["chat_type"] == "group" else item["user_openid"]
        return cls(item["chat_type"], target, item["msg_id"])


class Store:
    def __init__(self, directory: Path, app_id: str, owners: frozenset[str] | None = None):
        self.app_id = app_id
        self.owners = owners
        self.group_scope = fingerprint(app_id, *(sorted(owners) if owners else ["PAIR"]))
        self.directory = directory
        # Switching QQ applications must never carry a paired owner or routes across.
        namespace = hashlib.sha256(app_id.encode()).hexdigest()[:24]
        self.path = directory / f"state-{namespace}.json"

    @contextmanager
    def _state(self, *, write: bool = False):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Lock a stable inode. Atomic replacement changes the JSON file's inode.
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            try:
                state = json.loads(self.path.read_bytes())
            except FileNotFoundError:
                state = {"owner": None, "ticket": None, "events": {}}
            if write:
                self._preserve_group_openids(state)
            yield state
            if write:
                self._preserve_group_openids(state)
                self._recent(state)
                self._save(state)

    def _save(self, state: dict) -> None:
        with tempfile.NamedTemporaryFile(dir=self.directory, delete=False) as tmp:
            path = Path(tmp.name)
            try:
                tmp.write(json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode())
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(path, self.path)
            finally:
                path.unlink(missing_ok=True)
        fd = os.open(self.directory, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def issue_ticket(self) -> str:
        with self._state(write=True) as state:
            if state["owner"] is not None:
                raise ValueError("An owner is already paired")
            ticket = secrets.token_urlsafe(24)
            state["ticket"] = {
                "digest": hashlib.sha256(ticket.encode()).hexdigest(),
                "expires": time.time() + TICKET_TTL,
            }
            return ticket

    def consume_ticket(self, user: str, candidate: str) -> bool:
        with self._state(write=True) as state:
            ticket = state["ticket"]
            if not user or state["owner"] is not None or not ticket:
                return False
            if time.time() >= ticket["expires"]:
                state["ticket"] = None
                return False
            digest = hashlib.sha256(candidate.encode()).hexdigest()
            if not hmac.compare_digest(ticket["digest"], digest):
                return False
            state["owner"] = user
            state["ticket"] = None
            return True

    def is_owner(self, user: str, owners: frozenset[str] | None) -> bool:
        if owners is not None:
            return user in owners
        with self._state() as state:
            return bool(user) and state["owner"] == user

    @staticmethod
    def _recent(state: dict) -> dict:
        cutoff = time.time() - MAX_AGE
        events = state["events"]
        while events:
            first = next(iter(events))
            if events[first]["received_at"] > cutoff:
                break
            del events[first]
        return events

    @staticmethod
    def _find_or_add(events: dict, route: Route, user: str | None = None) -> tuple[str, dict]:
        for key, item in reversed(events.items()):
            if Route.from_record(item) == route:
                return key, item
        if len(events) >= MAX_EVENTS:
            del events[next(iter(events))]
        key = uuid4().hex
        item = events[key] = {
            "chat_type": route.chat_type,
            "user_openid": route.target if route.chat_type == "c2c" else user,
            "group_openid": route.target if route.chat_type == "group" else None,
            "msg_id": route.msg_id,
            "msg_seq": 0,
            "received_at": time.time(),
        }
        return key, item

    def _record(self, state: dict, route: Route, user: str) -> str | None:
        key, item = self._find_or_add(self._recent(state), route, user)
        if item.get("inbound"):
            return None
        item.update(user_openid=user, inbound=True)
        return key

    def record(self, route: Route, user: str) -> str | None:
        """Return a new event ID, or None for a redelivery."""
        with self._state(write=True) as state:
            return self._record(state, route, user)

    def _groups(self, state: dict, now: int) -> Groups:
        # Do not grant a previous owner's linked identity access after reconfiguration.
        groups = Groups(**state["groups"]) if state.get("scope") == self.group_scope else Groups()
        groups.prune(now)
        state.update(scope=self.group_scope, groups=vars(groups))
        return groups

    def _group_openid(self, state: dict, groups: dict, group: str) -> str | None:
        saved = groups.get("openids", {}).get(group)
        if saved and fingerprint(self.app_id, saved) == group:
            return saved
        # Older versions retained raw group IDs only in recent reply routes.
        for item in reversed(state["events"].values()):
            target = item.get("group_openid")
            if (
                item.get("chat_type") == "group"
                and target
                and fingerprint(self.app_id, target) == group
            ):
                return target
        return None

    def _preserve_group_openids(self, state: dict) -> None:
        if state.get("scope") != self.group_scope or not state.get("groups"):
            return
        groups = state["groups"]
        needed = {entry[1] for entry in groups.get("pending", {}).values()}
        if groups.get("bound"):
            needed.add(groups["bound"])
        known = {}
        for group in needed:
            target = self._group_openid(state, groups, group)
            if target:
                known[group] = target
        groups["openids"] = known

    def migrate_group_openids(self) -> None:
        """Persist legacy group destinations before temporary reply routes expire."""
        if not self.path.exists():
            return
        with self._state() as state:
            groups = state.get("groups") or {}
            before = dict(groups.get("openids", {}))
            self._preserve_group_openids(state)
            changed = before != groups.get("openids", {})
        if changed:
            with self._state(write=True):
                pass

    def default_target(self, chat_type: ChatType) -> str:
        with self._state() as state:
            if chat_type == "c2c":
                if self.owners is not None:
                    if len(self.owners) == 1:
                        return next(iter(self.owners))
                    if len(self.owners) > 1:
                        raise TargetUnavailable(
                            "ambiguous_owner",
                            "Multiple owners are configured; specify --target",
                            409,
                        )
                    owner = None
                else:
                    owner = state.get("owner")
                if not owner:
                    raise TargetUnavailable(
                        "owner_not_bound", "No owner is bound; pair an owner or specify --target"
                    )
                return owner

            groups = state.get("groups", {}) if state.get("scope") == self.group_scope else {}
            bound = groups.get("bound")
            if not bound:
                raise TargetUnavailable(
                    "group_not_bound",
                    "No group is bound; bind a group or specify --target",
                )
            target = self._group_openid(state, groups, bound)
            if not target:
                raise TargetUnavailable(
                    "group_openid_unavailable",
                    "The bound group's OpenID is unavailable; "
                    "send a message in that group or specify --target",
                    409,
                )
            return target

    def manage_group(self, route: Route, text: str) -> tuple[str, str] | None:
        """Atomically claim an authenticated C2C command and apply it once."""
        with self._state(write=True) as state:
            event_id = self._record(state, route, route.target)
            if not event_id:
                return None
            return event_id, self._groups(state, int(time.time())).manage(text)

    def group_message(
        self,
        route: Route,
        user: str,
        text: str,
        *,
        addressed: bool,
        mentions_others: bool,
        context_only: bool = False,
    ) -> tuple[str, GroupDecision] | None:
        with self._state(write=True) as state:
            now = int(time.time())
            groups = self._groups(state, now)
            decision = groups.receive(
                fingerprint(self.app_id, route.target),
                fingerprint(self.app_id, route.target, user),
                route.msg_id,
                text,
                now,
                addressed=addressed,
                mentions_others=mentions_others,
                context_only=context_only,
            )
            group_key = fingerprint(self.app_id, route.target)
            if groups.bound == group_key or any(
                entry[1] == group_key for entry in groups.pending.values()
            ):
                groups.openids[group_key] = route.target
            if not decision:
                return None
            event_id = self._record(state, route, user)
            return (event_id, decision) if event_id else None

    def reserve(self, destination: str | Route, count: int) -> tuple[Route, int]:
        """Reserve a contiguous sequence range before making any QQ requests."""
        if count < 1:
            raise ValueError("Empty reply")
        with self._state(write=True) as state:
            events = self._recent(state)
            if isinstance(destination, str):
                item = events[destination]
            else:
                _, item = self._find_or_add(events, destination)
            first = item["msg_seq"] + 1
            item["msg_seq"] += count
            return Route.from_record(item), first

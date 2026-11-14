"""Deterministic transaction controller for a single allowlisted mitigation write."""

from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import time
import uuid
from typing import Any, Protocol

from research.utils.artifacts import write_json


@dataclass(frozen=True)
class ReplaceServiceImage:
    service: str
    image_alias: str


@dataclass(frozen=True)
class HealthReport:
    suite: str
    observed_at: str
    checks: dict[str, bool | None]
    samples: int
    details: dict[str, Any]

    @property
    def valid(self) -> bool:
        return bool(self.checks) and self.samples > 0 and all(
            value is not None for value in self.checks.values()
        )

    @property
    def severity(self) -> int | None:
        return sum(value is False for value in self.checks.values()) if self.valid else None


@dataclass(frozen=True)
class TransactionResult:
    transaction_id: str
    status: str
    target_service: str
    severity_pre: int | None
    severity_post: int | None
    severity_after_undo: int | None
    new_failed_checks: list[str]
    undo_attempted: bool
    undo_verified: bool
    mitigation_success: bool
    fault_intervened: bool
    backend_command_count: int
    duration_seconds: float
    termination_reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"schema_version": 1, "action_type": "replace_service_image", **asdict(self)}


class Executor(Protocol):
    command_count: int
    def validate(self, action: ReplaceServiceImage) -> None: ...
    def checkpoint(self, action: ReplaceServiceImage, private_dir: Path) -> dict[str, Any]: ...
    def apply(self, action: ReplaceServiceImage, checkpoint: dict[str, Any]) -> None: ...
    def undo(self, checkpoint: dict[str, Any]) -> None: ...
    def restored(self, checkpoint: dict[str, Any]) -> bool: ...


class Oracle(Protocol):
    def observe(self, service: str) -> HealthReport: ...


class UncertainWrite(RuntimeError):
    """The backend command may still be changing Docker state."""


class TnrController:
    """Fail closed on uncertainty; caller owns the experiment-wide writer lock."""

    def __init__(self, executor: Executor, oracle: Oracle, run_dir: Path,
                 private_root: Path, *, enabled: bool = False,
                 max_attempts: int = 2, max_commands: int = 30,
                 action_seconds: float = 180, recovery_seconds: float = 120) -> None:
        self.executor, self.oracle = executor, oracle
        self.run_dir, self.private_root = run_dir, private_root
        self.enabled = enabled
        self.max_attempts, self.max_commands = max_attempts, max_commands
        self.action_seconds, self.recovery_seconds = action_seconds, recovery_seconds
        self.attempts = 0
        self.blocked = False

    @staticmethod
    def _journal(path: Path, event: str, **fields: Any) -> None:
        payload = {"timestamp": datetime.now(UTC).isoformat(), "event": event, **fields}
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def recover(self) -> None:
        """Reconcile nonterminal writes before admitting a new action."""
        self.blocked = False
        for path in sorted((self.run_dir / "tnr").glob("*/journal.jsonl")):
            directory = path.parent
            if (directory / "result.json").exists():
                if json.loads((directory / "result.json").read_text())["status"] == "recovery_failed":
                    self.blocked = True
                continue
            events = [json.loads(line)["event"] for line in path.read_text().splitlines() if line]
            if "committed" in events:
                write_json(directory / "result.json", {
                    "schema_version": 1, "transaction_id": directory.name,
                    "status": "committed", "mitigation_success": False,
                    "termination_reason": "startup_finalized_commit",
                })
                continue
            manifest = directory / "checkpoint-manifest.json"
            if not manifest.exists():
                self.blocked = True
                continue
            reference = json.loads(manifest.read_text())["private_checkpoint"]
            private = (self.private_root / reference).resolve()
            if not private.is_relative_to(self.private_root.resolve()) or not private.is_file():
                self.blocked = True
                continue
            checkpoint = json.loads(private.read_text())
            try:
                if not self.executor.restored(checkpoint):
                    self._journal(path, "recovery_undo_intent")
                    self.executor.undo(checkpoint)
                verified = self.executor.restored(checkpoint)
            except Exception:
                verified = False
            self._journal(path, "recovery_verified" if verified else "recovery_failed")
            if not verified:
                self.blocked = True
            else:
                write_json(directory / "result.json", {
                    "schema_version": 1, "transaction_id": directory.name,
                    "status": "aborted", "undo_attempted": True,
                    "undo_verified": True, "mitigation_success": False,
                    "termination_reason": "startup_reconciliation",
                })

    def execute(self, action: ReplaceServiceImage, *, lock_owned: bool,
                fault_intervened: bool = False) -> TransactionResult:
        if not lock_owned:
            raise ValueError("writer lock ownership is required")
        if not self.enabled or self.blocked or self.attempts >= self.max_attempts:
            raise ValueError("mitigation transaction unavailable")
        initial_commands = self.executor.command_count
        self.executor.validate(action)
        self.attempts += 1
        started = time.monotonic()
        tx = f"TX-{uuid.uuid4().hex[:12]}"
        directory = self.run_dir / "tnr" / tx
        directory.mkdir(parents=True, exist_ok=False)
        self.private_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.private_root.chmod(0o700)
        private = self.private_root / f"{tx}.json"
        journal = directory / "journal.jsonl"
        write_json(directory / "request.json", asdict(action))
        if fault_intervened:
            result = TransactionResult(tx, "rejected", action.service, None, None, None,
                                       [], False, False, False, True, 0,
                                       time.monotonic()-started, "fault_intervened")
            write_json(directory / "result.json", result.to_dict())
            return result
        pre = self.oracle.observe(action.service)
        write_json(directory / "health-pre.json", asdict(pre))
        if not pre.valid:
            result = TransactionResult(tx, "rejected", action.service, None, None, None,
                                       [], False, False, False, fault_intervened,
                                       self.executor.command_count-initial_commands, time.monotonic()-started,
                                       "invalid_pre_oracle")
            write_json(directory / "result.json", result.to_dict())
            return result
        checkpoint = self.executor.checkpoint(action, self.private_root)
        with private.open("x", encoding="utf-8") as handle:
            os.chmod(private, 0o600)
            json.dump(checkpoint, handle)
            handle.flush()
            os.fsync(handle.fileno())
        write_json(directory / "checkpoint-manifest.json", {
            "schema_version": 1, "service": action.service,
            "private_checkpoint": private.name, "container_id": checkpoint.get("container_id"),
        })
        self._journal(journal, "write_intent", undo="restore_checkpoint")
        post = None
        reason = "health_regression"
        try:
            if hasattr(self.executor, "command_ceiling"):
                self.executor.command_ceiling = initial_commands + self.max_commands
            if self.executor.command_count-initial_commands >= self.max_commands:
                raise RuntimeError("backend command budget exhausted")
            self.executor.apply(action, checkpoint)
            if hasattr(self.executor, "command_ceiling"):
                self.executor.command_ceiling = None
            self._journal(journal, "write_completed")
            if time.monotonic() - started > self.action_seconds:
                raise TimeoutError("action deadline exceeded")
            post = self.oracle.observe(action.service)
            write_json(directory / "health-post.json", asdict(post))
            if not post.valid or post.suite != pre.suite or set(post.checks) != set(pre.checks):
                reason = "invalid_post_oracle"
            else:
                new_failures = [key for key, passed in pre.checks.items()
                                if passed and not post.checks[key]]
                if (post.checks.get("runtime") is True and not new_failures
                        and post.severity <= pre.severity and not fault_intervened):
                    result = TransactionResult(tx, "committed", action.service,
                                               pre.severity, post.severity, None, [],
                                               False, False, all(post.checks.values()), False,
                                               self.executor.command_count-initial_commands,
                                               time.monotonic()-started, "health_accepted")
                    self._journal(journal, "committed")
                    write_json(directory / "result.json", result.to_dict())
                    return result
                if fault_intervened:
                    reason = "fault_intervened"
        except UncertainWrite as error:
            if hasattr(self.executor, "command_ceiling"):
                self.executor.command_ceiling = None
            self.blocked = True
            self._journal(journal, "write_uncertain", error_type=type(error).__name__)
            result = TransactionResult(tx, "recovery_failed", action.service,
                                       pre.severity, None, None, [], False, False,
                                       False, fault_intervened, self.executor.command_count-initial_commands,
                                       time.monotonic()-started, "write_completion_unknown")
            write_json(directory / "result.json", result.to_dict())
            return result
        except Exception as error:
            if hasattr(self.executor, "command_ceiling"):
                self.executor.command_ceiling = None
            reason = type(error).__name__
            self._journal(journal, "write_or_observation_uncertain", error_type=reason)
        self._journal(journal, "undo_intent")
        undo_started = time.monotonic()
        try:
            self.executor.undo(checkpoint)
            verified_config = self.executor.restored(checkpoint)
            after = self.oracle.observe(action.service)
            write_json(directory / "health-after-undo.json", asdict(after))
            verified = (verified_config and after.valid and after.suite == pre.suite
                        and after.checks == pre.checks and
                        time.monotonic()-undo_started <= self.recovery_seconds)
        except Exception as error:
            self._journal(journal, "undo_uncertain", error_type=type(error).__name__)
            after, verified = None, False
        status = "aborted" if verified else "recovery_failed"
        self.blocked = not verified
        self._journal(journal, status)
        result = TransactionResult(tx, status, action.service, pre.severity,
                                   post.severity if post else None,
                                   after.severity if after else None,
                                   [key for key in pre.checks if post and pre.checks[key]
                                    and post.checks.get(key) is False], True, verified,
                                   False, fault_intervened, self.executor.command_count-initial_commands,
                                   time.monotonic()-started, reason)
        write_json(directory / "result.json", result.to_dict())
        return result

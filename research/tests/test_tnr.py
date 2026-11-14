"""Transaction decisions with deterministic fake backends."""

from datetime import UTC, datetime
import json
from pathlib import Path
import tempfile
import unittest

from research.orchestrator.tnr import (
    HealthReport, ReplaceServiceImage, TnrController,
)


def report(**checks: bool | None) -> HealthReport:
    return HealthReport("suite-v1", datetime.now(UTC).isoformat(),
                        {"runtime": True, **checks}, 3, {})


class FakeExecutor:
    def __init__(self, fail_undo: bool = False) -> None:
        self.command_count = 0
        self.image = "old"
        self.fail_undo = fail_undo
        self.writes = 0

    def validate(self, action: ReplaceServiceImage) -> None:
        if action.image_alias != "baseline":
            raise ValueError("action unavailable")

    def checkpoint(self, action: ReplaceServiceImage, private_dir: Path) -> dict:
        return {"service": action.service, "image": self.image, "container_id": "old-id"}

    def apply(self, action: ReplaceServiceImage, checkpoint: dict) -> None:
        self.image = "new"
        self.writes += 1
        self.command_count += 1

    def undo(self, checkpoint: dict) -> None:
        if self.fail_undo:
            raise RuntimeError("undo failed")
        self.image = checkpoint["image"]
        self.command_count += 1

    def restored(self, checkpoint: dict) -> bool:
        return self.image == checkpoint["image"]


class FakeOracle:
    def __init__(self, *reports: HealthReport) -> None:
        self.reports = iter(reports)

    def observe(self, service: str) -> HealthReport:
        return next(self.reports)


class TnrTests(unittest.TestCase):
    def run_case(self, executor: FakeExecutor, *reports: HealthReport):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            controller = TnrController(executor, FakeOracle(*reports), root / "run",
                                       root / "private", enabled=True)
            result = controller.execute(ReplaceServiceImage("currencyservice", "baseline"),
                                        lock_owned=True)
            return result, controller, root

    def test_commit_success(self) -> None:
        result, _, _ = self.run_case(FakeExecutor(), report(price=False, checkout=True),
                                     report(price=True, checkout=True))
        self.assertEqual(result.status, "committed")
        self.assertTrue(result.mitigation_success)

    def test_commit_without_progress_is_not_success(self) -> None:
        result, _, _ = self.run_case(FakeExecutor(), report(price=False), report(price=False))
        self.assertEqual(result.status, "committed")
        self.assertFalse(result.mitigation_success)

    def test_new_failure_aborts_even_if_severity_equal(self) -> None:
        executor = FakeExecutor()
        result, _, _ = self.run_case(executor, report(price=False, checkout=True),
                                     report(price=True, checkout=False),
                                     report(price=False, checkout=True))
        self.assertEqual(result.status, "aborted")
        self.assertTrue(result.undo_verified)
        self.assertEqual(executor.image, "old")

    def test_invalid_post_undoes(self) -> None:
        result, _, _ = self.run_case(FakeExecutor(), report(price=False),
                                     report(price=None), report(price=False))
        self.assertEqual(result.status, "aborted")

    def test_unhealthy_runtime_cannot_commit_unchanged_severity(self) -> None:
        result, _, _ = self.run_case(FakeExecutor(),
                                     report(runtime=False, price=False),
                                     report(runtime=False, price=False),
                                     report(runtime=False, price=False))
        self.assertEqual(result.status, "aborted")

    def test_invalid_pre_rejects_without_write(self) -> None:
        executor = FakeExecutor()
        result, _, _ = self.run_case(executor, report(price=None))
        self.assertEqual(result.status, "rejected")
        self.assertEqual(executor.writes, 0)

    def test_failed_undo_blocks_next_action(self) -> None:
        executor = FakeExecutor(fail_undo=True)
        result, controller, _ = self.run_case(executor, report(price=False),
                                               report(price=True, checkout=False))
        self.assertEqual(result.status, "recovery_failed")
        self.assertTrue(controller.blocked)
        with self.assertRaises(ValueError):
            controller.execute(ReplaceServiceImage("currencyservice", "baseline"),
                               lock_owned=True)

    def test_invalid_alias_and_missing_lock_do_not_write(self) -> None:
        executor = FakeExecutor()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            controller = TnrController(executor, FakeOracle(), root / "run",
                                       root / "private", enabled=True)
            with self.assertRaises(ValueError):
                controller.execute(ReplaceServiceImage("currencyservice", "other"),
                                   lock_owned=True)
            with self.assertRaises(ValueError):
                controller.execute(ReplaceServiceImage("currencyservice", "baseline"),
                                   lock_owned=False)
            self.assertEqual(executor.writes, 0)

    def test_startup_reconciles_unknown_write_to_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transaction = root / "run" / "tnr" / "TX-crash"
            transaction.mkdir(parents=True)
            private = root / "private"
            private.mkdir()
            (private / "TX-crash.json").write_text(json.dumps({
                "service": "currencyservice", "image": "old",
            }))
            (transaction / "checkpoint-manifest.json").write_text(json.dumps({
                "private_checkpoint": "TX-crash.json",
            }))
            (transaction / "journal.jsonl").write_text(json.dumps({"event": "write_intent"}) + "\n")
            executor = FakeExecutor()
            executor.image = "new"
            controller = TnrController(executor, FakeOracle(), root / "run", private,
                                       enabled=True)
            controller.recover()
            self.assertFalse(controller.blocked)
            self.assertEqual(executor.image, "old")
            self.assertEqual(json.loads((transaction / "result.json").read_text())["status"], "aborted")

    def test_startup_does_not_undo_recorded_commit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transaction = root / "run" / "tnr" / "TX-commit"
            transaction.mkdir(parents=True)
            (transaction / "journal.jsonl").write_text(json.dumps({"event": "committed"}) + "\n")
            executor = FakeExecutor()
            executor.image = "new"
            controller = TnrController(executor, FakeOracle(), root / "run",
                                       root / "private", enabled=True)
            controller.recover()
            self.assertEqual(executor.image, "new")
            self.assertEqual(json.loads((transaction / "result.json").read_text())["status"], "committed")

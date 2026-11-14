"""Allowlisted Compose actions for an active mitigation problem."""

from __future__ import annotations

from typing import Any

from research.orchestrator.tnr import ReplaceServiceImage, TnrController


class MitigationActionError(ValueError):
    """The requested operation is outside the active problem's allowlist."""


class ComposeMitigationActions:
    """Expose one structured transaction action when explicitly enabled."""

    def __init__(
        self,
        controller: TnrController | None = None,
        fault_runtime: Any = None,
        running_fault: Any = None,
    ) -> None:
        self.controller = controller
        self.fault_runtime = fault_runtime
        self.running_fault = running_fault
        self.history: list[dict[str, Any]] = []

    @property
    def enabled(self) -> bool:
        return self.controller is not None and self.controller.enabled

    def replace_service_image(self, service: str, image_alias: str) -> dict[str, Any]:
        if not self.enabled:
            raise MitigationActionError("image mitigation is disabled")
        assert self.controller is not None
        intervened = bool(getattr(self.fault_runtime, "restored", False))
        intervened = intervened or getattr(self.running_fault, "ended_at", None) is not None
        result = self.controller.execute(ReplaceServiceImage(service, image_alias),
                                         lock_owned=True, fault_intervened=intervened)
        public = result.to_dict()
        self.history.append(public)
        return public

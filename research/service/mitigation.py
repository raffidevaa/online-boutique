"""Restricted Compose image replacement and checkpoint reconciliation."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import time
from typing import Any

import yaml

from research.orchestrator.tnr import ReplaceServiceImage, UncertainWrite
from research.service.compose import ComposeApplication, ServiceError


class ComposeImageExecutor:
    def __init__(self, application: ComposeApplication, candidates: Path) -> None:
        self.application = application
        self.command_count = 0
        self.command_ceiling: int | None = None
        catalog = yaml.safe_load(candidates.read_text(encoding="utf-8"))
        if catalog.get("schema_version") != 1:
            raise ValueError("invalid mitigation catalog")
        self.candidates: dict[str, dict[str, str]] = catalog["services"]

    def _run(self, argv: list[str]) -> str:
        if self.command_ceiling is not None and self.command_count >= self.command_ceiling:
            raise ServiceError("backend command budget exhausted")
        self.command_count += 1
        try:
            result = subprocess.run(argv, capture_output=True, text=True, check=False,
                                    timeout=180)
        except subprocess.TimeoutExpired as error:
            raise UncertainWrite("Docker command completion is unknown") from error
        if result.returncode:
            raise ServiceError(f"Docker command failed ({result.returncode})")
        return result.stdout

    def _inspect(self, service: str) -> dict[str, Any]:
        container_id = self._run(self.application._compose("ps", "-q", service)).strip()
        if not container_id:
            raise ServiceError("target container absent")
        payload = json.loads(self._run(["docker", "inspect", container_id]))[0]
        if payload["Config"]["Labels"].get("com.docker.compose.service") != service:
            raise ServiceError("target container is not owned by Compose")
        return payload

    @staticmethod
    def _state(payload: dict[str, Any]) -> dict[str, Any]:
        host = payload["HostConfig"]
        return {
            "container_id": payload["Id"], "image_id": payload["Image"],
            "environment": sorted(payload["Config"].get("Env") or []),
            "memory": host.get("Memory"), "nano_cpus": host.get("NanoCpus"),
            "mounts": sorted((m["Source"], m["Destination"], m["RW"])
                             for m in payload.get("Mounts") or []),
            "networks": sorted((payload["NetworkSettings"].get("Networks") or {}).keys()),
            "status": payload["State"]["Status"],
        }

    @staticmethod
    def _bytes(value: Any) -> int:
        if isinstance(value, int):
            return value
        raw = str(value).lower().strip()
        for suffix, power in (("g", 3), ("m", 2), ("k", 1)):
            if raw.endswith(suffix):
                return int(float(raw[:-1]) * 1024 ** power)
        return int(raw)

    def validate(self, action: ReplaceServiceImage) -> None:
        if not isinstance(action.service, str) or not isinstance(action.image_alias, str):
            raise ValueError("service and image_alias must be strings")
        if action.service not in self.candidates or action.image_alias not in self.candidates[action.service]:
            raise ValueError("action is unavailable")
        service = self.application.catalog.get(action.service)
        if not service.targetable or not service.deployed:
            raise ValueError("action is unavailable")
        self._run(["docker", "image", "inspect", self.candidates[action.service][action.image_alias]])

    def checkpoint(self, action: ReplaceServiceImage, private_dir: Path) -> dict[str, Any]:
        payload = self._inspect(action.service)
        state = self._state(payload)
        if state["status"] != "running":
            raise ServiceError("target is not running")
        if any(m[2] for m in state["mounts"]):
            raise ServiceError("writable mount is outside checkpoint scope")
        self._run(["docker", "image", "inspect", state["image_id"]])
        base = json.loads(self._run(self.application._compose("config", "--format", "json")))
        configured = base["services"][action.service]
        base_env = configured.get("environment") or {}
        actual_env = dict(item.split("=", 1) for item in state["environment"] if "=" in item)
        # Accept the one approved research trigger as drift. Other runtime drift may
        # require a restoration mechanism beyond an image-only Compose override.
        expected = {str(key): str(value) for key, value in base_env.items() if value is not None}
        if {k: actual_env.get(k) for k in expected} != expected:
            raise ServiceError("environment differs from Compose configuration")
        image_defaults = json.loads(self._run(["docker", "image", "inspect", state["image_id"]]))[0]
        default_env = {item.split("=", 1)[0] for item in
                       (image_defaults.get("Config", {}).get("Env") or []) if "=" in item}
        if set(actual_env) - set(expected) - default_env - {"RESEARCH_FAULT_TRIGGER"}:
            raise ServiceError("unreconstructable environment drift")
        if configured.get("mem_limit") is not None and state["memory"] != self._bytes(configured["mem_limit"]):
            raise ServiceError("memory limit differs from Compose configuration")
        nano_cpus = round(float(configured.get("cpus", 0)) * 1_000_000_000)
        if state["nano_cpus"] != nano_cpus:
            raise ServiceError("CPU limit differs from Compose configuration")
        expected_mounts = sorted((item["source"], item["target"],
                                  not item.get("read_only", False))
                                 for item in configured.get("volumes") or [])
        if state["mounts"] != expected_mounts:
            raise ServiceError("mounts differ from Compose configuration")
        project = base.get("name", self.application.config.compose_file.parent.name)
        expected_networks = sorted((base.get("networks", {}).get(name) or {}).get("name")
                                   or f"{project}_{name}" for name in
                                   (configured.get("networks") or {}))
        if state["networks"] != expected_networks:
            raise ServiceError("networks differ from Compose configuration")
        candidate_id = json.loads(self._run(["docker", "image", "inspect",
                                             self.candidates[action.service][action.image_alias]]))[0]["Id"]
        return {"service": action.service, **state, "base_environment": expected,
                "candidate_id": candidate_id}

    def _recreate(self, checkpoint: dict[str, Any], image_id: str,
                  environment: dict[str, str]) -> None:
        service = checkpoint["service"]
        # Temporary override is private, never added to model observations or run artifacts.
        import tempfile
        with tempfile.TemporaryDirectory(prefix="tnr-compose-") as temporary:
            override = Path(temporary) / "override.yml"
            override.write_text(yaml.safe_dump({"services": {service: {
                "image": image_id, "environment": environment,
            }}}), encoding="utf-8")
            self._run(self.application._compose_with_override(
                override, "config", "--quiet"))
            self._run(self.application._compose_with_override(
                override, "up", "-d", "--no-deps", "--pull", "never",
                "--force-recreate", service))

    def apply(self, action: ReplaceServiceImage, checkpoint: dict[str, Any]) -> None:
        self._recreate(checkpoint, checkpoint["candidate_id"], checkpoint["base_environment"])
        deadline = time.monotonic() + 90
        while True:
            payload = self._inspect(action.service)
            state = payload["State"]
            if state["Status"] == "running" and (state.get("Health") or {}).get("Status", "healthy") == "healthy":
                return
            if time.monotonic() >= deadline:
                raise ServiceError("candidate did not become healthy")
            time.sleep(2)

    def undo(self, checkpoint: dict[str, Any]) -> None:
        if self.restored(checkpoint):
            return
        old_env = dict(item.split("=", 1) for item in checkpoint["environment"] if "=" in item)
        self._recreate(checkpoint, checkpoint["image_id"], old_env)

    def restored(self, checkpoint: dict[str, Any]) -> bool:
        current = self._state(self._inspect(checkpoint["service"]))
        return all(current[key] == checkpoint[key] for key in (
            "image_id", "environment", "memory", "nano_cpus", "mounts", "networks", "status"
        ))

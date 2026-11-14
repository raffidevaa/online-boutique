"""Fixed, low-traffic functional oracle for image mitigation."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
import time
from typing import Any

from research.generators.semantic_probe import (
    _FrontendSession, _cart_size, _checkout_form, _is_order_success, _price_value,
)
from research.orchestrator.tnr import HealthReport
from research.service.compose import ComposeApplication
from research.utils.config import ResearchConfig


class ComposeHealthOracle:
    SUITE = "boutique-image-mitigation-v1"
    PRODUCT = "0PUK6V6EV0"

    def __init__(self, config: ResearchConfig, application: ComposeApplication) -> None:
        self.config, self.application = config, application

    def observe(self, service: str) -> HealthReport:
        started = time.monotonic()
        started_at = datetime.now(UTC).isoformat()
        checks: dict[str, bool | None] = {
            "runtime": None, "browse": None, "product": None,
            "currency_price": None, "cart": None, "checkout": None,
            "cart_empty_after_checkout": None, "request_error_rate": None,
            "request_latency": None,
        }
        details: dict[str, Any] = {
            "window_seconds": self.config.tnr_oracle_window_seconds,
            "started_at": started_at,
            "min_samples": self.config.tnr_oracle_min_samples,
        }
        try:
            state = self.application.get_service_state(service)
            checks["runtime"] = bool(state and state.status == "running" and
                                     state.health in (None, "healthy"))
            statuses: list[int] = []
            latencies: list[float] = []
            sampled: dict[str, list[bool]] = {key: [] for key in checks if key not in {
                "runtime", "request_error_rate", "request_latency"}}
            for _ in range(self.config.tnr_oracle_min_samples):
                session = _FrontendSession(self.config.frontend_url, 10)
                def request(method: str, path: str, form: dict[str, Any] | None = None) -> dict[str, Any]:
                    response = session.request(method, path, form)
                    statuses.append(response["status"])
                    latencies.append(response["latency_ms"])
                    return response
                browse = request("GET", "/")
                sampled["browse"].append(browse["status"] == 200)
                request("POST", "/setCurrency", {"currency_code": "EUR"})
                product = request("GET", f"/product/{self.PRODUCT}")
                sampled["product"].append(product["status"] == 200)
                try:
                    # Public fixture: $18.99 / 1.1305 USD per EUR, rounded to cents.
                    price = Decimal(_price_value(str(product["body"])))
                    sampled["currency_price"].append(abs(price - Decimal("16.80")) <= Decimal("0.02"))
                except Exception:
                    sampled["currency_price"].append(False)
                cart = request("POST", "/cart", {"product_id": self.PRODUCT, "quantity": 1})
                sampled["cart"].append(cart["status"] < 400)
                checkout = request("POST", "/cart/checkout", _checkout_form())
                sampled["checkout"].append(_is_order_success(str(checkout["body"]), checkout["status"]))
                after = request("GET", "/cart")
                try:
                    sampled["cart_empty_after_checkout"].append(_cart_size(str(after["body"])) == 0)
                except Exception:
                    sampled["cart_empty_after_checkout"].append(False)
                request("POST", "/cart/empty")
            for key, values in sampled.items():
                checks[key] = all(values)
            details["requests"] = len(statuses)
            details["max_latency_ms"] = max(latencies)
            details["error_rate"] = sum(status >= 400 for status in statuses) / len(statuses)
            checks["request_error_rate"] = details["error_rate"] <= self.config.tnr_max_error_rate
            checks["request_latency"] = details["max_latency_ms"] <= self.config.tnr_max_latency_ms
            samples = self.config.tnr_oracle_min_samples
            time.sleep(max(0.0, self.config.tnr_oracle_window_seconds -
                           (time.monotonic() - started)))
        except Exception as error:
            details["error_type"] = type(error).__name__
            samples = 0
        observed_at = datetime.now(UTC).isoformat()
        details["ended_at"] = observed_at
        return HealthReport(self.SUITE, observed_at, checks, samples, details)

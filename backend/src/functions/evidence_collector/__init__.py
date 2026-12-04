"""Evidence collector module conforming to spec 0002.

Uses PEP 562 lazy attribute loading so importing lightweight submodules
(e.g. ``functions.evidence_collector.models``) does not eagerly import
Scrapling, curl_cffi, or worker runtime dependencies.
"""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_ATTRS: dict[str, tuple[str, str]] = {
    "lambda_handler": ("functions.evidence_collector.consumer", "lambda_handler"),
    "process_batch": ("functions.evidence_collector.consumer", "process_batch"),
    "process_record": ("functions.evidence_collector.consumer", "process_record"),
    "FixtureSearchAdapter": ("functions.evidence_collector.fixtures", "FixtureSearchAdapter"),
    "FixtureWebExtractionAdapter": (
        "functions.evidence_collector.fixtures",
        "FixtureWebExtractionAdapter",
    ),
    "RawObservation": ("functions.evidence_collector.fixtures", "RawObservation"),
    "compute_content_hash": ("functions.evidence_collector.fixtures", "compute_content_hash"),
    "normalize_url": ("functions.evidence_collector.fixtures", "normalize_url"),
    "SourceObservationModel": ("functions.evidence_collector.models", "SourceObservationModel"),
    "ScraplingExtractionAdapter": (
        "functions.evidence_collector.scrape",
        "ScraplingExtractionAdapter",
    ),
    "ScraplingWebExtractionAdapter": (
        "functions.evidence_collector.scrape",
        "ScraplingExtractionAdapter",
    ),
    "WebExtractionPort": ("functions.evidence_collector.scrape", "WebExtractionPort"),
    "detect_dynamic_rendering_needed": (
        "functions.evidence_collector.scrape",
        "detect_dynamic_rendering_needed",
    ),
    "parse_inr_price": ("functions.evidence_collector.scrape", "parse_inr_price"),
    "SerpApiAdapter": ("functions.evidence_collector.serpapi_adapter", "SerpApiAdapter"),
    "SerpApiAdapterError": (
        "functions.evidence_collector.serpapi_adapter",
        "SerpApiAdapterError",
    ),
    "SerpApiRateLimitError": (
        "functions.evidence_collector.serpapi_adapter",
        "SerpApiRateLimitError",
    ),
    "SerpApiTimeoutError": (
        "functions.evidence_collector.serpapi_adapter",
        "SerpApiTimeoutError",
    ),
    "EvidenceCollectorService": (
        "functions.evidence_collector.service",
        "EvidenceCollectorService",
    ),
    "TaskDispatchEnvelope": ("functions.evidence_collector.service", "TaskDispatchEnvelope"),
    "parse_task_dispatch_envelope": (
        "functions.evidence_collector.service",
        "parse_task_dispatch_envelope",
    ),
    "SSRFPayloadSizeExceededError": (
        "functions.evidence_collector.ssrf",
        "SSRFPayloadSizeExceededError",
    ),
    "SSRFSecurityError": ("functions.evidence_collector.ssrf", "SSRFSecurityError"),
    "is_ip_allowed": ("functions.evidence_collector.ssrf", "is_ip_allowed"),
    "safe_fetch_page": ("functions.evidence_collector.ssrf", "safe_fetch_page"),
    "validate_hostname_or_ip": ("functions.evidence_collector.ssrf", "validate_hostname_or_ip"),
    "validate_url_ssrf": ("functions.evidence_collector.ssrf", "validate_url_ssrf"),
}

__all__ = sorted(_LAZY_ATTRS.keys())


def __getattr__(name: str) -> Any:
    target = _LAZY_ATTRS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name)
    val = getattr(mod, attr_name)
    globals()[name] = val
    return val

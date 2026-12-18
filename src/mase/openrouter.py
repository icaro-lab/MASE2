"""Resolve one OpenRouter endpoint from a caller-supplied catalog snapshot."""

from dataclasses import dataclass
from datetime import date
from typing import Literal

from mase.encoding import JsonValue, canonical_bytes, digest, parse_json
from mase.openrouter_protocol import catalog_rates
from mase.provider_types import (
    DEFAULT_REASONING_EFFORT,
    OpenRouterPrice,
    OpenRouterTarget,
    ReasoningEffort,
)
from mase.transport import OpenRouterTransport as OpenRouterTransport


@dataclass(frozen=True, slots=True)
class OpenRouterProfile:
    target: OpenRouterTarget
    price: OpenRouterPrice


MAX_CATALOG_BYTES = 2 * 1024 * 1024
DEFAULT_REQUEST_TIMEOUT = 400


def resolve_openrouter(
    catalog: bytes,
    *,
    model: str,
    backend: str,
    source_date: date,
    max_output_tokens: int,
    max_input_tokens: int | None = None,
    reasoning_effort: ReasoningEffort = DEFAULT_REASONING_EFFORT,
    timeout_seconds: int = DEFAULT_REQUEST_TIMEOUT,
    service_tier: Literal["default", "flex", "priority"] | None = None,
    max_request_bytes: int = 1_048_576,
    max_response_bytes: int = 262_144,
) -> OpenRouterProfile:
    """Retain the selected endpoint and its prices without making a network call.

    Supply the bytes from GET /api/v1/models/{model}/endpoints. Set
    `max_input_tokens` to cap each request's input below the endpoint's context
    length; omit it to use the full context length. Each request reserves its
    local byte bound, which must fit this cap. The target excludes catalog
    tags that extend `backend` with another path segment, because OpenRouter
    routing treats a tag as a prefix.
    """
    raw = parse_json(catalog, max_bytes=MAX_CATALOG_BYTES)
    data = raw.get("data") if isinstance(raw, dict) else None
    if not isinstance(data, dict) or data.get("id") != model:
        raise ValueError("Catalog does not identify the requested model")
    endpoints = data.get("endpoints")
    if not isinstance(endpoints, list):
        raise ValueError("Catalog endpoint list is unavailable")
    tags: set[str] = set()
    selected: list[dict[str, JsonValue]] = []
    for item in endpoints:
        if not isinstance(item, dict):
            raise ValueError("Catalog endpoint must be an object")
        tag = item.get("tag")
        if not isinstance(tag, str) or not tag:
            raise ValueError("Catalog endpoint tag is unavailable")
        tags.add(tag)
        if tag == backend:
            selected.append(item)
    if (
        len(selected) != 1
        or type(selected[0].get("status")) is not int
        or selected[0].get("status") != 0
    ):
        raise ValueError("Requested catalog endpoint is unavailable or ambiguous")
    record = selected[0]
    endpoint_tier = record.get("service_tier") or "default"
    if endpoint_tier == "fast":
        endpoint_tier = "priority"
    target = OpenRouterTarget.model_validate_json(
        canonical_bytes(
            {
                "model": model,
                "backend": backend,
                # Routing slugs match their descendants, including regions.
                # Keep even inactive descendants excluded if they return online.
                "excluded_backends": sorted(
                    tag for tag in tags if tag.startswith(backend + "/")
                ),
                "backend_name": record.get("provider_name"),
                "catalog_digest": digest(record),
                "catalog_record": record,
                "supported_parameters": record.get("supported_parameters"),
                "max_input_tokens": record.get("context_length")
                if max_input_tokens is None
                else max_input_tokens,
                "max_output_tokens": max_output_tokens,
                "reasoning_effort": reasoning_effort,
                "service_tier": endpoint_tier if service_tier is None else service_tier,
                "timeout_seconds": timeout_seconds,
                "max_request_bytes": max_request_bytes,
                "max_response_bytes": max_response_bytes,
            }
        )
    )
    rates = catalog_rates(record, target.max_input_tokens)
    price = OpenRouterPrice(
        version="openrouter-catalog",
        source_date=source_date,
        source_url=f"https://openrouter.ai/api/v1/models/{model}/endpoints",
        catalog_digest=target.catalog_digest,
        model=model,
        maximum_input_tokens=target.max_input_tokens,
        input_nanodollars_per_million_tokens=rates["prompt"],
        cache_read_nanodollars_per_million_tokens=rates["input_cache_read"],
        cache_write_nanodollars_per_million_tokens=rates["input_cache_write"],
        output_nanodollars_per_million_tokens=rates["completion"],
        request_nanodollars=rates["request"],
    )
    return OpenRouterProfile(target, price)

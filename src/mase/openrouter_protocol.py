"""Check the selected OpenRouter endpoint, estimated input and reported charges."""

import json
from decimal import ROUND_CEILING, Decimal, InvalidOperation

from mase.encoding import JsonValue, parse_json
from mase.provider_errors import ProtocolCode, ProtocolError
from mase.provider_types import OpenRouterTarget, OpenRouterUsage


def request_options(target: OpenRouterTarget) -> dict[str, JsonValue]:
    """Disable implicit fallback and request transformations."""
    return {
        "provider": {
            "only": [target.backend],
            "order": [target.backend],
            **(
                {"ignore": list(target.excluded_backends)}
                if target.excluded_backends
                else {}
            ),
            "allow_fallbacks": False,
            "require_parameters": True,
        },
        "transforms": [],
        "plugins": [],
    }


# Chat templates add role and separator tokens that are absent from request bytes.
BOUND_TOKENS_PER_ITEM = 16
BOUND_BASE_TOKENS = 64


def input_token_bound(request: bytes) -> int:
    """Return a local upper bound on the input tokens of one request.

    Each token of a byte-level tokenizer covers at least one byte of text, and
    the JSON request holds every text byte that the model reads. Encrypted
    reasoning items count by their serialized bytes. Usage above this bound is
    recorded as an accounting overrun and closes further admission.
    """
    body = parse_json(request, max_bytes=len(request) + 1)
    items = body.get("input") if isinstance(body, dict) else None
    count = len(items) if isinstance(items, list) else 0
    return len(request) + BOUND_BASE_TOKENS + BOUND_TOKENS_PER_ITEM * count


def validate_routing(body: dict[str, JsonValue], target: OpenRouterTarget) -> None:
    """Require one reported backend attempt with an unchanged request pipeline."""
    metadata = body.get("openrouter_metadata")
    if not isinstance(metadata, dict):
        raise ProtocolError(
            "OpenRouter routing metadata is unavailable",
            code=ProtocolCode.ROUTING_MISSING,
            path="/openrouter_metadata",
        )
    if metadata.get("pipeline", []) != []:
        raise ProtocolError(
            "OpenRouter transformations differ from the profile",
            code=ProtocolCode.ROUTING_PIPELINE,
            path="/openrouter_metadata/pipeline",
        )
    if type(metadata.get("attempt")) is not int or metadata.get("attempt") != 1:
        raise ProtocolError(
            "OpenRouter reports additional upstream attempts",
            code=ProtocolCode.ROUTING_ATTEMPTS,
            path="/openrouter_metadata/attempt",
        )
    if (
        metadata.get("requested") != target.model
        or metadata.get("strategy") != "direct"
        or metadata.get("is_byok") is not False
    ):
        raise ProtocolError(
            "OpenRouter routing differs from the profile",
            code=ProtocolCode.ROUTING_PROFILE,
            path="/openrouter_metadata",
        )
    reported_tier = body.get("service_tier")
    if reported_tier == "fast":
        reported_tier = "priority"
    if reported_tier not in (None, "auto", target.service_tier):
        raise ProtocolError(
            "OpenRouter service tier differs from the profile",
            code=ProtocolCode.ROUTING_TIER,
            path="/service_tier",
        )
    endpoints = metadata.get("endpoints")
    available = endpoints.get("available") if isinstance(endpoints, dict) else None
    if not isinstance(available, list):
        raise ProtocolError(
            "OpenRouter backend evidence is unavailable",
            code=ProtocolCode.ROUTING_MISSING,
            path="/openrouter_metadata/endpoints",
        )
    if not 1 <= len(available) <= 256 or any(
        not isinstance(item, dict) or type(item.get("selected")) is not bool
        for item in available
    ):
        raise ProtocolError(
            "OpenRouter candidate list is invalid",
            code=ProtocolCode.ROUTING_SELECTED,
            path="/openrouter_metadata/endpoints/available",
        )
    selected = [
        item
        for item in available
        if isinstance(item, dict) and item.get("selected") is True
    ]
    if (
        len(selected) != 1
        or selected[0].get("provider") != target.backend_name
        or selected[0].get("model") != target.upstream_model
    ):
        raise ProtocolError(
            "OpenRouter selected a different backend or model",
            code=ProtocolCode.ROUTING_SELECTED,
            path="/openrouter_metadata/endpoints/available",
        )
    attempts = metadata.get("attempts")
    if attempts is not None:
        if not isinstance(attempts, list) or len(attempts) != 1:
            raise ProtocolError(
                "OpenRouter reports additional upstream attempts",
                code=ProtocolCode.ROUTING_ATTEMPTS,
                path="/openrouter_metadata/attempts",
            )
        attempt = attempts[0]
        if (
            not isinstance(attempt, dict)
            or attempt.get("provider") != target.backend_name
            or attempt.get("model") != target.upstream_model
            or attempt.get("status") != 200
        ):
            raise ProtocolError(
                "OpenRouter attempt differs from the selected backend",
                code=ProtocolCode.ROUTING_ATTEMPTS,
                path="/openrouter_metadata/attempts",
            )


def nanodollars(value: JsonValue, *, multiplier: int = 1_000_000_000) -> int:
    """Round a nonnegative decimal USD value upward into integer accounting units."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError("Provider price must be a decimal number")
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0:
            raise ValueError("Provider price must be finite and nonnegative")
        return int((amount * multiplier).to_integral_value(rounding=ROUND_CEILING))
    except InvalidOperation as error:
        raise ValueError("Provider price is invalid") from error


def response_usage(
    body: dict[str, JsonValue], *, raw_response: bytes | None = None
) -> OpenRouterUsage | None:
    raw = body.get("usage")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("OpenRouter usage must be an object")
    inputs = raw.get("input_tokens_details")
    outputs = raw.get("output_tokens_details")
    if inputs is not None and not isinstance(inputs, dict):
        raise ValueError("Input token details must be an object")
    if outputs is not None and not isinstance(outputs, dict):
        raise ValueError("Output token details must be an object")
    inputs = inputs or {}
    outputs = outputs or {}
    cost = raw.get("cost")
    if raw_response is not None:
        # Keep the charge's decimal digits before conversion to integer currency.
        precise: JsonValue = json.loads(raw_response, parse_float=str)
        precise_usage = precise.get("usage") if isinstance(precise, dict) else None
        if not isinstance(precise_usage, dict):
            raise ValueError("OpenRouter usage must be an object")
        cost = precise_usage.get("cost")
    usage = OpenRouterUsage.model_validate(
        {
            "input_tokens": raw.get("input_tokens"),
            "output_tokens": raw.get("output_tokens"),
            "cache_read_tokens": inputs.get("cached_tokens"),
            "cache_write_tokens": inputs.get("cache_write_tokens"),
            "reasoning_tokens": outputs.get("reasoning_tokens"),
            "reported_cost_nanodollars": None if cost is None else nanodollars(cost),
        }
    )
    if "total_tokens" in raw and (
        type(raw["total_tokens"]) is not int
        or raw["total_tokens"] != usage.input_tokens + usage.output_tokens
    ):
        raise ValueError("OpenRouter total token count is inconsistent")
    return usage


def catalog_rates(
    record: dict[str, JsonValue], max_input_tokens: int | None = None
) -> dict[str, int]:
    """Take the highest published rate that a request can meet.

    An override for prompts longer than `max_input_tokens` cannot apply, because
    MASE refuses a larger request. Without `max_input_tokens`, every override
    counts. Overrides without a prompt-length condition always count.
    """
    pricing = record.get("pricing")
    if not isinstance(pricing, dict):
        raise ValueError("Catalog endpoint has no price record")
    overrides = pricing.get("overrides", [])
    if not isinstance(overrides, list) or any(
        not isinstance(item, dict) for item in overrides
    ):
        raise ValueError("Catalog price overrides are invalid")
    variants = [pricing]
    for item in (entry for entry in overrides if isinstance(entry, dict)):
        threshold = item.get("min_prompt_tokens")
        if threshold is not None and (type(threshold) is not int or threshold < 0):
            raise ValueError("Catalog price override threshold is invalid")
        if (
            max_input_tokens is None
            or threshold is None
            or threshold <= max_input_tokens
        ):
            variants.append(item)
    if "prompt" not in pricing or "completion" not in pricing:
        raise ValueError("Catalog token rates are unavailable")
    result: dict[str, int] = {}
    for key in (
        "prompt",
        "completion",
        "input_cache_read",
        "input_cache_write",
        "request",
    ):
        default = pricing.get(
            key, pricing["prompt"] if key.startswith("input_cache") else "0"
        )
        result[key] = max(
            nanodollars(
                item.get(key, default),
                multiplier=1_000_000_000 if key == "request" else 1_000_000_000_000_000,
            )
            for item in variants
        )
    return result

"""Describe provider failures with fixed codes and schema locations."""

import re
from enum import StrEnum

from mase.encoding import InvalidJSON, JsonValue, parse_json


class ProtocolCode(StrEnum):
    RESPONSE_JSON = "response_invalid_json"
    RESPONSE_SHAPE = "response_shape_invalid"
    RESPONSE_MODEL = "response_model_mismatch"
    RESPONSE_STATUS = "response_status_invalid"
    PROVIDER_ID = "provider_id_invalid"
    DUPLICATE_CALL = "provider_call_id_duplicate"
    OUTPUT_ITEM = "output_item_unsupported"
    PROVIDER_REFUSAL = "provider_refusal"
    PROVIDER_ERROR = "provider_error"
    ROUTING_MISSING = "routing_evidence_missing"
    ROUTING_PROFILE = "routing_profile_mismatch"
    ROUTING_SELECTED = "selected_backend_mismatch"
    ROUTING_ATTEMPTS = "unexpected_upstream_attempts"
    ROUTING_PIPELINE = "unexpected_pipeline"
    ROUTING_TIER = "service_tier_mismatch"
    CONTROLLED_ENVELOPE = "controlled_envelope_invalid"
    CONTROLLED_MISSING = "controlled_label_missing"
    CONTROLLED_DUPLICATE = "controlled_label_duplicate"
    CONTROLLED_UNKNOWN = "controlled_label_unknown"
    CONTROLLED_TEXT = "controlled_text_invalid"
    CONTROLLED_CHECK = "controlled_check_failed"


_PATH = re.compile(
    r"(?:/(?:output|content|summary|id|call_id|model|status|error|code|"
    r"openrouter_metadata|requested|strategy|attempt|attempts|pipeline|"
    r"endpoints|available|service_tier|messages|label|text|[0-9]{1,6}))*\Z"
)


class ProtocolError(ValueError):
    """Report a fixed failure code without retaining provider values."""

    def __init__(
        self,
        message: str,
        *,
        code: ProtocolCode = ProtocolCode.RESPONSE_SHAPE,
        path: str = "",
    ) -> None:
        if len(path) > 256 or _PATH.fullmatch(path) is None:
            raise ValueError("Provider diagnostic path is invalid")
        super().__init__(message)
        self.code = code
        self.path = path

    def diagnostic(self) -> dict[str, JsonValue]:
        """Return only the fixed code and a bounded schema location."""
        return {"code": self.code.value, "path": self.path}


def http_error(body: bytes) -> ProtocolError:
    """Classify an HTTP error without copying its message or unknown fields."""
    try:
        value = parse_json(body, max_bytes=len(body) + 1)
    except InvalidJSON:
        value = None
    error = value.get("error") if isinstance(value, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    refusal = code in (
        "bio_policy",
        "content_filter",
        "data_inspection_failed",
        "content_policy_violation",
    )
    return ProtocolError(
        "Provider returned an error",
        code=ProtocolCode.PROVIDER_REFUSAL if refusal else ProtocolCode.PROVIDER_ERROR,
        path="/error",
    )


class ProviderAccountUnavailable(RuntimeError):
    """Report that the provider account cannot pay for requests.

    The provider answered HTTP 402, or HTTP 403 for a used-up key limit. A
    resumable run suspends before the round's actions apply; after the account
    has funds or the key a higher limit, resume sends the refused requests
    again. Another run stops with `provider_account`.
    """


class BudgetPaused(ProviderAccountUnavailable):
    """Report that the transport withheld a request under a local spending limit."""


def _error_metadata(body: bytes | None) -> dict[str, JsonValue] | None:
    try:
        value = parse_json(body or b"")
    except InvalidJSON:
        return None
    error = value.get("error") if isinstance(value, dict) else None
    metadata = error.get("metadata") if isinstance(error, dict) else None
    return metadata if isinstance(metadata, dict) else None


def in_flight_wait(body: bytes | None) -> bool:
    """Return whether an HTTP 402 body asks only to wait for in-flight requests.

    OpenRouter answers so when running requests fill the account's in-flight
    spending budget; the request can be sent again after its Retry-After.
    """
    metadata = _error_metadata(body)
    return (
        metadata is not None
        and metadata.get("limit_source") == "openrouter_in_flight_budget"
        and metadata.get("reason") != "weight_exceeds_budget"
    )


def key_limit(body: bytes | None) -> bool:
    """Return whether an HTTP 403 body reports a used-up key spending limit.

    OpenRouter answers so when a key reaches the usage limit set on it. After
    the limit is raised or removed, the same request can be sent again.
    """
    metadata = _error_metadata(body)
    return (
        metadata is not None and metadata.get("limit_source") == "openrouter_key_limit"
    )

"""Read provider reasoning from retained responses without changing model input."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Literal

from mase.analysis.requests import RequestRecord, iter_requests
from mase.analysis.response_json import decode_response
from mase.application import RunResult
from mase.encoding import InvalidJSON, JsonValue
from mase.run_layout import RunPath

type _IssueCode = Literal[
    "invalid_json", "invalid_type", "invalid_value", "unsupported_type"
]

_PROVIDER_ERROR = "Provider returned an error response"
_READ_ERROR = "Response reasoning could not be fully read; inspect raw bytes"


@dataclass(frozen=True, slots=True)
class ReasoningIssue:
    """Identify an unreadable field with a JSON Pointer and a fixed code.

    The root pointer is the empty string. Paths and codes exclude provider
    values, including unsupported text and encrypted content.
    """

    path: str
    code: _IssueCode


@dataclass(frozen=True, slots=True)
class ReasoningItem:
    """Hold one reasoning item in its original output position.

    Text and summary keep their provider order and exact strings. The
    encrypted content stays in the raw response; its length is in characters.
    A missing status or format remains None.
    """

    output_index: int
    item_id: str | None
    status: str | None
    format: str | None
    text: tuple[str, ...]
    summary: tuple[str, ...]
    encrypted_characters: int | None


@dataclass(frozen=True, slots=True)
class ReasoningRecord:
    """Describe reasoning coverage for one dispatch, including failed attempts.

    `request` links the items to the exact bytes and dispatch identity.
    A missing response has `request.response is None`. With a response,
    `error` reports provider errors or shapes this reader cannot interpret.
    `issues` locates unreadable fields. Valid fields and items remain
    available throughout the response. An empty item list alone says nothing
    about whether the model reasoned. Reported tokens can be unavailable.
    """

    request: RequestRecord = field(repr=False)
    response_status: str | None
    incomplete_reason: str | None
    reasoning_tokens: int | None
    items: tuple[ReasoningItem, ...]
    error: str | None
    issues: tuple[ReasoningIssue, ...] = ()

    @property
    def availability(
        self,
    ) -> Literal[
        "missing_response",
        "provider_error",
        "unreadable",
        "text",
        "summary",
        "encrypted",
        "empty",
        "not_returned",
    ]:
        """Name the most readable content exposed by this response.

        The individual items retain every content kind when several occur.
        Empty strings do not count as readable text or encrypted content.
        """
        if self.error == _PROVIDER_ERROR:
            return "provider_error"
        if self.request.response is None:
            return "missing_response"
        if any(text for item in self.items for text in item.text):
            return "text"
        if any(text for item in self.items for text in item.summary):
            return "summary"
        if any(item.encrypted_characters for item in self.items):
            return "encrypted"
        if self.error is not None:
            return "unreadable"
        return "empty" if self.items else "not_returned"

    @classmethod
    def from_request(cls, request: RequestRecord) -> "ReasoningRecord":
        """Read a retained request record; verification belongs to its reader."""
        status: str | None = None
        incomplete: str | None = None
        tokens: int | None = None
        items: list[ReasoningItem] = []
        reader = _Reader()
        body: dict[str, JsonValue] | None = None
        provider_error = request.state == "rejected"
        if request.response is not None:
            try:
                value, number_paths = decode_response(request.response)
            except InvalidJSON:
                reader.issue("", "invalid_json")
            else:
                for path in number_paths:
                    reader.issue(path, "invalid_value")
                provider_error = provider_error or "/error" in number_paths
                body = reader.object(value, "")
        if body is not None:
            status = reader.text(body.get("status"), "/status")
            provider_error = provider_error or body.get("error") is not None
            details = reader.optional_object(
                body.get("incomplete_details"), "/incomplete_details"
            )
            if details is not None:
                incomplete = reader.text(
                    details.get("reason"), "/incomplete_details/reason"
                )
            tokens = reader.tokens(body.get("usage"))
            output = body.get("output", [] if provider_error else None)
            if isinstance(output, list):
                for index, raw in enumerate(output):
                    item = reader.item(raw, index)
                    if item is not None:
                        items.append(item)
            else:
                reader.issue("/output", "invalid_type")
        error: str | None = None
        if provider_error:
            error = _PROVIDER_ERROR
        elif reader.issues:
            error = _READ_ERROR
        return cls(
            request,
            status,
            incomplete,
            tokens,
            tuple(items),
            error,
            tuple(reader.issues),
        )

    def to_markdown(self) -> str:
        """Return one Markdown section that people can read.

        The heading names the participant, round, step, and attempt. Readable
        text and summaries follow as block quotes, in output order. Encrypted
        content shows only as its length in characters. The JSON form and the
        raw response keep the exact strings.
        """
        request = self.request
        tokens = (
            "not reported"
            if self.reasoning_tokens is None
            else f"{self.reasoning_tokens:,}"
        )
        facts = (
            f"Dispatch `{request.dispatch_id}`. State: {request.state}. "
            f"Reasoning tokens: {tokens}."
        )
        if self.incomplete_reason is not None:
            facts += f" Incomplete: {self.incomplete_reason}."
        blocks = [
            f"## {request.participant}, round {request.round}, "
            f"step {request.step}, attempt {request.attempt}",
            facts,
        ]
        availability = self.availability
        if availability == "provider_error":
            blocks.append("The provider returned an error.")
        if availability in {"text", "summary", "provider_error"}:
            for item in self.items:
                blocks.extend(_item_blocks(item))
        elif availability == "encrypted":
            characters = sum(item.encrypted_characters or 0 for item in self.items)
            blocks.append(f"Encrypted reasoning only: {characters:,} characters.")
        else:
            blocks.append(_ABSENT[availability])
        if self.issues:
            fields = ", ".join(
                f"`{issue.path}` ({issue.code})" for issue in self.issues
            )
            blocks.append(f"Unreadable fields: {fields}.")
        return "\n\n".join(blocks) + "\n"


_ABSENT = {
    "missing_response": "No response was retained.",
    "unreadable": "The reasoning could not be read.",
    "empty": "The response has reasoning items without content.",
    "not_returned": "The response has no reasoning items.",
}


def _item_blocks(item: ReasoningItem) -> list[str]:
    """Return the readable parts of one item and the length of its encryption."""
    blocks: list[str] = []
    for label, parts in (("Reasoning text", item.text), ("Summary", item.summary)):
        readable = [part for part in parts if part]
        if readable:
            blocks.append(f"{label}, output item {item.output_index}:")
            blocks.append("\n>\n".join(map(_quote, readable)))
    if item.encrypted_characters:
        blocks.append(
            f"Encrypted content, output item {item.output_index}: "
            f"{item.encrypted_characters:,} characters."
        )
    return blocks


def _quote(text: str) -> str:
    """Quote every line, so provider text cannot end the section."""
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


@dataclass(slots=True)
class _Reader:
    """Collect field issues while reading independent response parts."""

    issues: list[ReasoningIssue] = field(default_factory=list[ReasoningIssue])
    _issue_paths: set[str] = field(default_factory=set[str])

    def issue(self, path: str, code: _IssueCode) -> None:
        if path not in self._issue_paths:
            self.issues.append(ReasoningIssue(path, code))
            self._issue_paths.add(path)

    def object(self, value: JsonValue, path: str) -> dict[str, JsonValue] | None:
        if isinstance(value, dict):
            return value
        self.issue(path, "invalid_type")
        return None

    def optional_object(
        self, value: JsonValue, path: str
    ) -> dict[str, JsonValue] | None:
        return None if value is None else self.object(value, path)

    def text(self, value: JsonValue, path: str) -> str | None:
        if value is None or isinstance(value, str):
            return value
        self.issue(path, "invalid_type")
        return None

    def tokens(self, value: JsonValue) -> int | None:
        usage = self.optional_object(value, "/usage")
        if usage is None:
            return None
        details = self.optional_object(
            usage.get("output_tokens_details"), "/usage/output_tokens_details"
        )
        if details is None:
            return None
        count = details.get("reasoning_tokens")
        path = "/usage/output_tokens_details/reasoning_tokens"
        if count is None:
            return None
        if type(count) is not int:
            self.issue(path, "invalid_type")
        elif count < 0:
            self.issue(path, "invalid_value")
        else:
            return count
        return None

    def item(self, value: JsonValue, index: int) -> ReasoningItem | None:
        path = f"/output/{index}"
        item = self.object(value, path)
        if item is None:
            return None
        kind = item.get("type")
        if not isinstance(kind, str):
            self.issue(f"{path}/type", "invalid_type")
            return None
        if kind in {"message", "function_call"}:
            return None
        if kind != "reasoning":
            self.issue(f"{path}/type", "unsupported_type")
            return None
        identity = self.text(item.get("id"), f"{path}/id")
        status = self.text(item.get("status"), f"{path}/status")
        format_name = self.text(item.get("format"), f"{path}/format")
        text = self.texts(item.get("content", []), f"{path}/content", "reasoning_text")
        summary = self.texts(item.get("summary", []), f"{path}/summary", "summary_text")
        encrypted = self.text(
            item.get("encrypted_content"), f"{path}/encrypted_content"
        )
        return ReasoningItem(
            index,
            identity,
            status,
            format_name,
            text,
            summary,
            None if encrypted is None else len(encrypted),
        )

    def texts(self, value: JsonValue, path: str, kind: str) -> tuple[str, ...]:
        if not isinstance(value, list):
            self.issue(path, "invalid_type")
            return ()
        result: list[str] = []
        for index, raw in enumerate(value):
            part_path = f"{path}/{index}"
            part = self.object(raw, part_path)
            if part is None:
                continue
            part_type = part.get("type")
            if part_type != kind:
                self.issue(
                    f"{part_path}/type",
                    "unsupported_type"
                    if isinstance(part_type, str)
                    else "invalid_type",
                )
                continue
            text = part.get("text")
            if isinstance(text, str):
                result.append(text)
            else:
                self.issue(f"{part_path}/text", "invalid_type")
        return tuple(result)


def iter_reasoning(
    run: RunPath | RunResult,
    *,
    accounting: RunPath | None = None,
    verification: Literal["full", "evidence"] = "full",
) -> Iterator[ReasoningRecord]:
    """Verify evidence, then yield reasoning coverage for every dispatch.

    Read each response once, including unfinished items and retry attempts.
    Repeated reasoning in later request inputs is excluded. The verification,
    build, and accounting rules are the same as for `iter_requests`.
    """
    for request in iter_requests(run, accounting=accounting, verification=verification):
        yield ReasoningRecord.from_request(request)

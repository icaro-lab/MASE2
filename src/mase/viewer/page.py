"""Write the run viewer as one HTML file that needs no network."""

from __future__ import annotations

import html
import re
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING

from mase.analysis.load import Verification
from mase.encoding import JsonValue
from mase.run_artifacts import replace_private
from mase.run_layout import RunPath, require_external_output, run_directory
from mase.viewer.data import DEFAULT_DETAIL_BYTES, embedded_json, view_data

if TYPE_CHECKING:
    from mase.application import RunResult

_SLOTS = re.compile(r"__(TITLE|CSS|JS|DATA)__")


def _asset(name: str) -> str:
    return files("mase.viewer").joinpath("assets", name).read_text(encoding="utf-8")


def page(data: JsonValue | None) -> str:
    """Return the viewer page; without `data`, the page reads `api/run`."""
    title = "MASE run"
    embedded = ""
    if isinstance(data, dict):
        run = data.get("run")
        if isinstance(run, dict):
            title = " · ".join(
                str(run[key])
                for key in ("project", "condition", "replicate")
                if run.get(key)
            )
        embedded = (
            '<script type="application/json" id="run-data">'
            + embedded_json(data)
            + "</script>"
        )
    values = {
        "TITLE": html.escape(title),
        "CSS": _asset("view.css"),
        "JS": _asset("view.js"),
        "DATA": embedded,
    }
    return _SLOTS.sub(lambda match: values[match.group(1)], _asset("view.html"))


def write_view(
    run: RunPath | RunResult,
    output: Path,
    *,
    verification: Verification = "full",
    detail_bytes: int = DEFAULT_DETAIL_BYTES,
) -> Path:
    """Write the viewer page of a verified run to `output` and return the path.

    The page embeds the run's tables and, within `detail_bytes`, the input,
    calls, and reply of each model turn. Write it outside the run folder: the
    run's checksums cover every file in that folder, so MASE refuses an
    output path inside it.
    """
    output = Path(output)
    require_external_output(run_directory(run), output)
    data = view_data(run, verification=verification, detail_bytes=detail_bytes)
    output.parent.mkdir(parents=True, exist_ok=True)
    replace_private(output, page(data).encode())
    return output

"""Separate simulated amounts from provider charges in saved reports."""

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from mase.analysis.io import stream_table
from mase.analysis.rows import TurnRow
from mase.encoding import JsonValue, parse_json
from mase.run_artifacts import read_private
from mase.run_manifest import MAX_RUN_MANIFEST_BYTES
from mase.run_outcomes import RunStatus


def response_sources(agents: JsonValue) -> dict[str, str]:
    """Return each model participant's declared source of responses."""
    sources: dict[str, str] = {}
    if isinstance(agents, list):
        for agent in agents:
            definition = agent.get("definition") if isinstance(agent, dict) else None
            account = (
                definition.get("account") if isinstance(definition, dict) else None
            )
            if isinstance(account, dict):
                budget = account.get("budget")
                source = account.get("source")
                if isinstance(budget, dict) and isinstance(
                    budget.get("participant_id"), str
                ):
                    sources[str(budget["participant_id"])] = (
                        str(source)
                        if source in ("network", "fixture", "manual")
                        else "unknown"
                    )
    return sources


@dataclass(frozen=True, slots=True)
class RunCosts:
    """Give amounts in nanodollars. A missing amount means the split is unknown."""

    response_source: str
    simulated_nanodollars: int | None = None
    known_charges_nanodollars: int | None = None
    pending_charges_nanodollars: int | None = None


def cost_breakdown(
    sources: dict[str, str], status: RunStatus, turns: Iterable[TurnRow]
) -> RunCosts:
    """Use per-turn totals only when both kinds of responses share a run."""
    kinds = set(sources.values())
    cost = status.cost_nanodollars
    pending = status.unresolved_cost_nanodollars
    if not kinds:
        return RunCosts("none", 0, 0, 0) if cost == 0 else RunCosts("unknown")
    if kinds == {"fixture"}:
        return RunCosts("fixture", cost, 0, 0)
    if kinds == {"network"}:
        return RunCosts("network", 0, cost - pending, pending)
    if kinds != {"network", "fixture"}:
        return RunCosts("manual" if kinds == {"manual"} else "unknown")
    simulated = charged = unresolved = total_pending = 0
    for row in turns:
        if row.unresolved_cost_nanodollars is None:
            return RunCosts("mixed")
        total_pending += row.unresolved_cost_nanodollars
        if sources.get(row.participant_id) == "fixture":
            simulated += row.cost_nanodollars
        elif sources.get(row.participant_id) == "network":
            charged += row.cost_nanodollars
            unresolved += row.unresolved_cost_nanodollars
        elif row.cost_nanodollars:
            return RunCosts("mixed")
    if simulated + charged != cost or total_pending != pending:
        return RunCosts("mixed")
    return RunCosts("mixed", simulated, charged - unresolved, unresolved)


def saved_costs(
    directory: Path, status: RunStatus, sources: dict[str, str] | None = None
) -> RunCosts:
    """Read the response sources without assuming the current manifest format."""
    if sources is None:
        path = directory / "run.json"
        if not path.is_file():
            return RunCosts("unknown")
        raw = parse_json(
            read_private(path, limit=MAX_RUN_MANIFEST_BYTES),
            max_bytes=MAX_RUN_MANIFEST_BYTES,
        )
        sources = response_sources(raw.get("agents") if isinstance(raw, dict) else None)
    if (
        status.analysis != "completed"
        or not (directory / "tables/manifest.json").is_file()
    ):
        return cost_breakdown(sources, status, ())
    return cost_breakdown(
        sources,
        status,
        (
            r
            for r in stream_table(directory / "tables", "turns")
            if isinstance(r, TurnRow)
        ),
    )


def cost_text(costs: RunCosts) -> str:
    """Describe the source and distinguish charges from reservations."""
    if costs.response_source == "none":
        return "This run used no model requests."
    if costs.response_source == "fixture":
        return f"A Python script supplied the model replies. The simulated cost was USD {(costs.simulated_nanodollars or 0) / 1e9:.9f}. MASE sent no requests to a provider."
    if costs.known_charges_nanodollars is None:
        return "The records do not separate provider charges from other amounts. Check the accounting log."
    text = (
        f"Known provider charges were USD {costs.known_charges_nanodollars / 1e9:.9f}."
    )
    if costs.pending_charges_nanodollars:
        text += f" MASE reserved USD {costs.pending_charges_nanodollars / 1e9:.9f} for requests whose charges remain unknown."
    if costs.response_source == "mixed":
        text += f" The separate simulated cost was USD {(costs.simulated_nanodollars or 0) / 1e9:.9f}."
    return text

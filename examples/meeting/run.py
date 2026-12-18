"""Record a meeting announcement in the next round."""

import argparse
from pathlib import Path
from uuid import uuid4

from mase import (
    Action,
    ChannelSpec,
    ExecutionId,
    Project,
    RecordSpec,
    View,
    experiment,
    load,
    run_scripted,
    scripted,
)


class Announcer:
    def decide(self, view: View) -> tuple[Action, ...]:
        if view.round == 0:
            return (view.act("send_message", "square", text="Meeting at 10."),)
        return ()


class Listener:
    def decide(self, view: View) -> tuple[Action, ...]:
        heard = [message.text for message in view.messages if message.sender == "Ada"]
        if heard:
            return (view.act("set_record", "notes", value={"heard": heard[0]}),)
        return ()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    request = experiment(
        ExecutionId(uuid4()),
        project=Project(path=Path(__file__).parent, id="first-experiment", version="1"),
        participants=(scripted("Ada", Announcer()), scripted("Bo", Listener())),
        rounds=2,
        channels=(ChannelSpec(channel_id="square", public=True),),
        records=(
            RecordSpec(
                record_id="notes",
                value={},
                access={"read": ("@all",), "write": ("Bo",)},
            ),
        ),
    )
    result = run_scripted(request, args.output)
    print(result.status.execution)
    for row in load(args.output).actions:
        print(row.round, row.participant, row.action, row.target, row.outcome)


if __name__ == "__main__":
    main()

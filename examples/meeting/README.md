# A meeting announcement

Ada posts a message in a shared channel during round 0. Bo receives it in round 1 and copies the text into a record. Only Bo can change the record.

The [script](run.py) defines the participants and their permissions. If the [first experiment](../../README.md#run-an-offline-experiment) already ran, use the saved output and skip to the tables. Otherwise, start in the repository root.

```sh
mkdir -p ../mase-runs
uv run --locked python examples/meeting/run.py --output ../mase-runs/meeting
uv run --locked mase verify-run ../mase-runs/meeting
uv run --locked mase view ../mase-runs/meeting --output ../mase-runs/meeting.html
```

The script prints the run status and the actions that MASE applied.

```text
completed
0 Ada send_message square committed
1 Bo set_record notes committed
```

The verification command prints a separate JSON result. This example has no scorer, so `score_present` is false.

Open `../mase-runs/meeting.html`. Select Ada in round 0, then Bo in round 1. A message sent during a round reaches other participants in the next round. Bo writes the text to `notes` as soon as he receives it.

## Follow the message through the tables

| Question | Where to check | Expected result |
|---|---|---|
| When did Ada send the message? | `tables/messages.csv` | Round 0 |
| When did Bo receive it? | `tables/deliveries.csv` | The row with `kind=message` names Bo in round 1. Its `source_sequence` matches the message’s `sequence`. |
| What did Bo write? | `tables/records.csv` | The final version contains “Meeting at 10.” |

## Change the message

Copy the [script](run.py) into a new project folder.

```sh
mkdir ../my-meeting
cp examples/meeting/run.py ../my-meeting/
```

In the copy, change `Meeting at 10.` to `Meeting at 11.` in `Announcer.decide`. Leave `Listener.decide` unchanged. From the MASE repository, run the copy.

```sh
uv run --locked python ../my-meeting/run.py --output ../mase-runs/later
uv run --locked mase view ../mase-runs/later --output ../mase-runs/later.html
```

Compare Bo’s turn in both pages. The message and the note now say “Meeting at 11.” The sender and delivery round stay the same.

The [report approval tutorial](../../docs/authoring.md) adds a model participant and a scorer.

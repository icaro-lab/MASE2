# Invitation channels

Owner creates the private channel `Owner/private` and invites Peer. After Peer accepts, Observer and Peer both try to send a message. In round 3, Owner closes the channel before MASE processes Peer’s next message.

## Run

From the repository root, run the example offline. Choose a new output folder for each run.

```sh
mkdir -p ../mase-runs
uv run --locked python examples/channels/run.py --output ../mase-runs/channels
uv run --locked mase verify-run ../mase-runs/channels
```

## Check the result

Only Peer’s message in round 2 reaches the channel. The [membership rules](../../docs/concepts.md#6-channels-and-membership) explain why the other attempts fail.

| File | Expected result |
|---|---|
| `tables/actions.csv` | MASE denies Observer’s attempt with `unknown_target` because Observer cannot see the channel. Peer’s last attempt fails with `closed`. |
| `tables/notices.csv` | The notices include `invited` and `channel_closed`. |
| `tables/messages.csv`, `tables/deliveries.csv` | Match the message to its recipients using `sequence` and `source_sequence`. |

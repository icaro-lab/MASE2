"""Define the platform ceilings that every declared execution must fit.

The participant and round ceilings bound the representation only. A run's
own declaration, its budgets, and the preflight checks bound its real size.
"""

MAX_PARTICIPANTS = 1_000_000
MAX_ROUNDS = 10_000_000
MAX_ACTIONS_PER_ROUND = 8
# Members of a channel that a factory creates, unless the factory sets a limit.
DEFAULT_CHANNEL_MEMBERS = 200

MAX_EVENT_BYTES = 4 * 1024 * 1024
# A world event whose effects need more bytes than this keeps the rest in
# `effects.part` events that follow it. Readers join them into one event.
EFFECT_PART_BYTES = 3 * 1024 * 1024
EFFECT_PART_KIND = "effects.part"
# A stop closes at most one decision per participant, then writes a few status
# events. Reserve room so a full log can still close.
TERMINAL_EVENT_RESERVE_BYTES = 2 * 1024 * 1024
MIN_EVIDENCE_BYTES = 4 * TERMINAL_EVENT_RESERVE_BYTES
# Without a declared capacity, the two evidence logs share the free disk space
# of the run folder, less this margin, at the start of the run.
FREE_DISK_MARGIN_PERCENT = 10

# A provider body takes at most its base64 size inside one event with identity
# metadata: the journal keeps JSON or text only when that is not larger.
MAX_PROVIDER_BODY_BYTES = (MAX_EVENT_BYTES - 16 * 1024) * 3 // 4

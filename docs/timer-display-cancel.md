# Countdown display and cancellation

The mouth displays the nearest relative timer while Bender listens, thinks,
and speaks. Eyes still show his current expression. Explicit volume/battery
overlays and game screens retain priority. Periodic MAX7219 recovery also
uses the composed countdown frame. One blank column separates the colon from
each pair of digits; the hour format still fits within the 24-pixel mouth.

Voice cancellation:

- `Отмени таймер` / `Скасуй таймер`: cancel the nearest relative timer.
- `Отмени все таймеры` / `Скасуй усі таймери`: cancel all relative timers.
- Other phrasing is handled by the planner model's `cancel` intent. A named
  timer must resolve to exactly one task in the device snapshot; ambiguity
  asks for clarification rather than deleting multiple entries.

The snapshot now includes IDs. The server selects IDs from that snapshot;
the language model cannot supply arbitrary IDs. Firmware `timer.cancel`
removes only relative timers. Daily reminders are preserved. Older snapshots
without IDs request a firmware update. Cancellation is sent before TTS.

Validation: planner tests include nearest/all/named selection and negations;
the speech pipeline checks that cancellation reaches the device before TTS
without an LLM request for an exact command; countdown static assertions cover
all digits and hour/minute boundaries with equal colon spacing.

Both firmware update and voice-server restart are required.

# Temporary unresponsiveness: bounded AI audio waits

Code inspection found an AI output retry loop with 81 writes of up to 80 ms
each before giving up. It held the shared audio mutex during speaker writes;
the encoder's PTT preparation could wait on that same mutex. A 12-block silence
flush on release repeated the retry policy. This is a possible cause of a
multi-second freeze, not a diagnosis confirmed by a device log.

Changes:

- AI output retries share an 80 ms budget, with driver timeouts at most 20 ms.
  Partial progress does not renew the budget; zero is never passed as a timeout
  (the Audio library treats zero as an unlimited wait). Budget checks occur
  between driver calls, so a driver call itself must still honor its timeout.
- Silence flushes stop at the first failed block and share a 250 ms budget.
- Output failure mutes the amplifier and pauses the speaker worker. The main
  loop recovers the response and requests WebSocket closure. Its log reports
  `[AI] recover I2S output stalled`, making recurrence identifiable.
- Ordinary microphone reads use a 50 ms timeout instead of 1000 ms. The flush
  stops at the first incomplete read rather than attempting eight timed-out
  reads while holding the microphone/audio locks. Dataset/wake acquisition
  retains its existing 100 ms setting where explicitly configured.

`tests/audio_write_budget_test.cpp` exercises normal partial writes, stopped
output, intermittent progress, exhausted budget, and `millis()` rollover.
The firmware build validates integration. Real-world freeze frequency and
audio quality require checking the updated device during conversation.

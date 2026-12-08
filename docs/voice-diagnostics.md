# Voice capture diagnostics

Server console lines now include wall-clock time. Each WebSocket connection
has a short ID; each response.create has a connection/turn ID, received PCM
duration, wake-validation flag, and server elapsed time. Audio payloads and
credentials are never included in these diagnostic lines.

The firmware sends device.voice_diagnostic over the existing authenticated
local WebSocket (wsTask only). States: preparing, listening, speech_started,
speech_ended, commit/discard, cancel, closed, wake_buffered. During follow-up
capture a level snapshot is sent at most once per second. It reports RMS,
threshold, noise estimate, speech/silence durations, recording duration, peak,
listening window and device uptime. No extra ASR/LLM requests are made.

- `listening`: microphone is ready; another wake phrase is unnecessary.
- `cancel / no question`: the endpoint never detected enough speech before
  the window expired, so the server never received a question.
- `commit` then server `COMMIT`: distinguish device capture from successful
  reception. `START wake_validation=False` is a normal subsequent turn.
- `[ASR/decision] REJECT`: shows the text and the exact quality filter that
  rejected it; empty/short audio and filtered hallucinations have their own logs.
- `[Wake/reject]`: distinguishes an untrusted transcript from a transcript
  that has no valid invocation. Wake-name checking remains strict.
- Server completion means transmission finished, not that the microphone is
  ready. Wait for the device's listening event to establish that transition.

Between wake turns the endpoint now preserves its calibrated room noise floor
and clears only phrase state/timers. Previously 750 ms were discarded after
playback: 250 ms settling and 500 ms recalibration. Immediate user speech could
be thrown away and classified as background. Only the 250 ms settling remains.
This is a verified code-path issue, not proof of every reported missed phrase.
Audio during playback/settling is still not accepted (no barge-in).

Device events are available only while the socket is connected. They cannot
show ambient words that never triggered the local wake detector, and may not
arrive after a network failure. A socket close is logged with pending buffer size.
No continuous ambient audio upload was introduced.

Validation: 13 ASR tests, 40 speech-pipeline tests, 2 diagnostic/transport tests,
and executable WakeVoice endpoint tests (including immediate follow-up and
preserved noise floor). Firmware compiles for ESP32-S3.

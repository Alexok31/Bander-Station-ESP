# Nonverbal habits

Three local clips are embedded in flash: recorded burp, whistle and catchphrase
supplied by the user. Procedural yawn and hum have been removed from playback,
the web UI and embedded audio; their legacy slots 2/3 remain empty.
`assets/habit-sounds/burp.wav` and `whistle.wav` contain mono PCM16/24k audio
extracted from `отрыжка.mov` and `свист.mp4` on 2026-11-26. Video is not embedded.
`agent-tools/build_habit_sounds.py` removes DC offset, adds 5 ms edge fades and
matches the recordings to the existing peak level (11500/32768). It recreates
`HabitAudio.h` and listening WAVs in `artifacts/habit-sounds` without needing
the original Downloads files. Durations remain 0.900 and 4.474 seconds.
`catchphrase.wav` comes from `поцілуй мій блискучій металевій зад.mp4` and adds
2.696 seconds / 129,406 bytes. It uses the same level and edge processing.
Total audio: 387,358 flash bytes (8.070 seconds), using the existing PCM ring;
135,358 bytes more than the original sketches. Each clip fits the ring and
the local playback watchdog. The builder checks clip length and flash budget.
Slot 0 retains its internal `raspberry`/`Raspberry` identifier for compatibility;
the web button and help text now say «Отрыжка».

Settings → behavior contains off/rare (10–20 min)/frequent (3–5 min), three
automatic habits and three audition buttons. Burp (slot 0), whistle (slot 1)
and catchphrase (slot 4) all participate in the random idle schedule regardless
of character roughness. Consecutive repeats are avoided.
Rare is the initial default. Intervals are opportunities:
busy or sleeping devices skip them with no backlog. One of the same three
recordings occurs once just before the configured calm period; there is no
synthetic pre-sleep yawn. All automatic habits require idle
Wi-Fi audio mode, no music, dialogue, game, connection animation or due reminder.
They do not extend the calm or deep-sleep inactivity clocks.

Playback uses the local physical-reaction path. No voice-server connection is
opened, wake input is suspended during the clip, and the existing output and
12-second local playback watchdogs apply. Manual auditions may return busy
until the current dialog/socket has fully closed. Setting changes use the
existing save-and-restart behavior; sound previews do not change settings.

The scheduler test covers the recorded-only pool, no consecutive repeats,
single pre-calm playback, sleep, skipped busy intervals, disabled mode and
millis rollover. Audio quality is subjective; use the three preview buttons
to check the volume and recordings on the speaker.

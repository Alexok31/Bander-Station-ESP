# Quiet eye habits

`IdleEyes.h` is a small allocation-free visual state machine. It does not call
AI, audio, microphone or power APIs and does not change activity timestamps.
The existing 150 ms eye render cadence is unchanged.

Two independent persistent switches are in Settings → display:

- Sleep motion: in the last 20 seconds before the configured calm time, lids
  gradually lower and blinks become slower. Calm keeps the existing half-closed
  eyes. Returning from calm (or first idle drawing after boot) opens the left
  eye then the right over 1.2 seconds.
- Idle scenes: occasional sideways inspection, following an imaginary fly,
  or a skeptical glance. Each lasts at most 4.2 seconds, with roughly 60–140
  seconds between opportunities after a quiet period. No consecutive identical
  scene; interrupted scenes are discarded. Natural blinks accompany idle time.

Both switches default on; old forms without `eye_life_settings` preserve them.
No sound is added. These visual habits are silent at every hour, including night.
Existing nonverbal sound settings remain separate.

AI/listening, game, connection and interaction faces take priority immediately.
Music suppresses idle scenes. Tilt tracking keeps priority over an idle frame.
Wake opening is skipped when an AI/listening face takes over: it never delays
capture to finish an animation. The mouth, countdown, battery/volume overlays,
calm duration, charging sleep policy and wake runtime are unchanged.

Validation: host executable covers eyelid transitions, priority/preemption,
scenes, music/off settings and clock wrap; WebUI template tests check tokens,
forms and generated page. On-device checks must include wake runtime counters
after upload to catch performance regressions.

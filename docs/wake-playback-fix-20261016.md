# Wake verification and completed audio

- First voice-invoked turns now pass `verify_wake=True` through transcription.
  Whisper receives no Bender hotwords or example greetings for this pass, and
  `_fix_asr` cannot turn similar words into an accepted name. The existing
  `validated_wake_question` checks the recognized text. Manual/follow-up turns
  retain their ordinary ASR corrections. No extra model inference is added.
- PCM can set `s_need_speaker` while `takeSpeaker` is opening I2S. Previously
  that stale request could keep the thinking face and block follow-up/release
  even after `response.done`. Successful acquisition clears the request; face
  and playback completion also ignore requests whose ownership is fulfilled.
- Wake inference is already suspended during AI output. Follow-up recording
  starts only after playback drains and the microphone settles. No wake-model
  weights, threshold, or follow-up preference changed.

Offline checks cover raw wake text vs corrected names, absence of wake hints,
normal ASR behavior, rejection without LLM/TTS, and drained playback with a
stale acquisition request. Acoustic false-positive rates still need a live
sample/log; these changes do not prove that every thinking stall is resolved.

Deploy both rebuilt firmware and a restarted voice server.

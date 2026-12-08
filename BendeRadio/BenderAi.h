#pragma once

#include <Arduino.h>
#include "BenderFace.h"
#include "BenderLife.h"
#include "CharacterSettings.h"
#include "CharacterPreview.h"
#include "WakeSample.h"

// Бендер realtime (локальний WS / xAI / OpenAI) всередині радіо.
// Утримання кнопки енкодера — PTT; I2S0 на час відповіді забирається в PCM.

void bender_ai_begin();
void bender_ai_tick();
void bender_ai_wake();
void bender_ai_sleep();
bool bender_ai_awake();
uint8_t bender_ai_wake_voice_state(); // 0 idle, 1 connecting, 2 question, 3 answer
struct BenderAiDiagnostic {
    bool socketConnected;
    bool sessionReady;
    bool connecting;
    bool microphoneOn;
    uint8_t conversationState;
    uint32_t waitSeconds;
    uint32_t lastErrorAgoSeconds;
    char lastError[48];
};
void bender_ai_diagnostic(BenderAiDiagnostic& out);

bool bender_ai_busy();
bool bender_ai_recording();
bool bender_ai_owns_speaker();
bool bender_ai_tts_playing();
bool bender_ai_habit_playing();
uint8_t bender_ai_child_game(); // 0 off; 1 peekaboo, 2 animals, 3 clap
bool bender_ai_child_start(uint8_t game);
void bender_ai_child_stop();
BenderFaceState bender_ai_child_face();
BenderFaceState bender_ai_face_state();
bool bender_ai_favorite_station(int station);
bool bender_ai_event_voice_enabled();
// Shake/charging play flash clips offline; other events use the server.
// Busy events are dropped, never queued for later.
bool bender_ai_event(BenderEvent event, int station);
// Preview never persists traits. Status: 0 idle, 1 connecting, 2 generating,
// 3 draining playback, 4 done, 5 failed/cancelled. Called from WebUI/core0.
const char* bender_ai_preview_character(const BenderCharacter::Settings& settings, const char* question);
uint8_t bender_ai_preview_status();

// Explicit local dataset capture; no ASR, WS upload or automatic AI response.
const char* bender_ai_sample_start(const char* label, const char* split);
WakeSample::Status bender_ai_sample_status();
size_t bender_ai_sample_list(WakeSample::Status* out, size_t capacity);
bool bender_ai_sample_clear();
bool bender_ai_sample_cancel(uint32_t id);
// Lease protects the immutable WAV while the web server sends it.
const uint8_t* bender_ai_sample_audio(uint32_t id, size_t& size);
void bender_ai_sample_audio_release();

// Чисте утримання (без кліків і повороту). EncButton тримає той самий GPIO6.
void bender_ai_ptt_arm();
void bender_ai_ptt_down();
void bender_ai_ptt_up();
void bender_ai_ptt_cancel();
void bender_ai_yield_radio();

void bender_ai_set_debug(bool on);
bool bender_ai_debug();

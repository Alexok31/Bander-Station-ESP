#!/usr/bin/env python3
"""
Локальный realtime-мост для BenderRealtime (ESP32).
Протокол как у xAI/OpenAI Realtime: append/commit → STT → LLM → TTS → audio.delta.

Нужно на ПК:
  1) Ollama — https://ollama.com  затем:  ollama pull aya-expanse:8b
  2) pip install -r requirements.txt
  3) python server.py
  4) В secrets.h: AI_PROVIDER local, LOCAL_WS_HOST = IPv4 этого ПК (ipconfig)
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import os
import re
import ssl
import socket
import sys
import uuid
import unicodedata
import urllib.request
from contextlib import aclosing
from http import HTTPStatus
from pathlib import Path
from time import perf_counter, sleep, strftime

import httpx
import numpy as np
import websockets
from piper import PiperVoice, SynthesisConfig
from asr_audio import ASR_RATE, pcm16_for_asr

try:
    import certifi

    _SSL_VERIFY: str | bool = certifi.where()
except ImportError:
    _SSL_VERIFY = True

try:
    import truststore
    _OPENAI_SSL_VERIFY = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
except ImportError:
    _OPENAI_SSL_VERIFY = _SSL_VERIFY

import rvc_convert
import stress_convert
import voice_commands
import device_commands
from contextvars import ContextVar

_command_executor = ContextVar("command_executor", default=None)
import planner_intent
import voice_diagnostics
from personal_memory import PersonalMemory
from event_reactions import EventReactions
from character import validate_character, character_rules, validate_preview_question, DEFAULT_QUESTION
from speech_pipeline import PcmPacer, TurnTiming, stream_speech

HERE = Path(__file__).resolve().parent
MEMORY = PersonalMemory(HERE / "personal_memory.json")
DEVICE_CURRENT_STATION = None
EVENT_REACTIONS = EventReactions()
TUNNEL_URL_PATH = HERE / "tunnel_url.txt"
MODELS = HERE / "models"
MODELS.mkdir(exist_ok=True)
(HERE / "voice_clone" / "raw").mkdir(parents=True, exist_ok=True)
(HERE / "voice_clone" / "dataset").mkdir(parents=True, exist_ok=True)
(HERE / "voice_clone" / "models").mkdir(parents=True, exist_ok=True)

HOST = os.environ.get("BENDER_HOST", "0.0.0.0")
PORT = int(os.environ.get("BENDER_PORT", "8765"))
IN_RATE = 24000
OUT_RATE = 24000
# Mic echo after Bender reply removed (was BENDER_ASR_DEBUG_REPLAY).
ASR_DEBUG_REPLAY = False
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_NUM_GPU = int(os.environ.get("OLLAMA_NUM_GPU", "0") or "0")
OLLAMA_NUM_CTX = int(os.environ.get("OLLAMA_NUM_CTX", "8192") or "8192")
OLLAMA_HISTORY_MESSAGES = int(os.environ.get("OLLAMA_HISTORY_MESSAGES", "0") or "0")
OLLAMA_SUMMARY_CHARS = int(os.environ.get("OLLAMA_SUMMARY_CHARS", "0") or "0")
OLLAMA_COMPACT_PROMPT = os.environ.get("OLLAMA_COMPACT_PROMPT", "0") == "1"
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "").strip()
XAI_CHAT_URL = "https://api.x.ai/v1/chat/completions"
XAI_RESP_URL = "https://api.x.ai/v1/responses"
ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
OPENAI_CHAT_URL = "https://api.openai.com/v1/chat/completions"
CHAT_PATH = HERE / "chat.json"
CONFIG_PATH = HERE / "config.json"


def _secrets_h_key(name: str) -> str:
    paths = (
        HERE.parent.parent / "secrets.h",
        HERE.parent / "secrets.h",
    )
    for p in paths:
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        m = re.search(rf'#define\s+{re.escape(name)}\s+"([^"]*)"', text)
        val = (m.group(1) if m else "").strip()
        if val:
            return val
    return ""


def load_config() -> dict:
    cfg = {
        "llm": "local",
        "ollama_model": "aya-expanse:8b",
        "grok_model": "grok-4.3",
        "xai_api_key": "",
        "anthropic_model": "claude-sonnet-5-5",
        "anthropic_api_key": "",
        "openai_model": "gpt-6-luna",
        "openai_api_key": "",
        "piper_length": 0.90,
        "piper_uk_voice": "ukrainian_tts-medium",
        "tts_backend": "piper",
        "holos_speaker": "Speaker_84",
        "holos_speed": 1.0,
        "holos_delivery": "original",
        "bender_level": 5,
        "history_turns": 40,
        "summary_chars": 2000,
    }
    if CONFIG_PATH.is_file():
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg.update({k: raw[k] for k in cfg if k in raw})
        except Exception as e:
            print(f"config.json: {e}", flush=True)
    env_llm = os.environ.get("BENDER_LLM", "").strip().lower()
    if env_llm in ("local", "grok", "anthropic", "claude", "openai", "gpt"):
        cfg["llm"] = env_llm
    if os.environ.get("OLLAMA_MODEL", "").strip():
        cfg["ollama_model"] = os.environ["OLLAMA_MODEL"].strip()
    if os.environ.get("GROK_MODEL", "").strip():
        cfg["grok_model"] = os.environ["GROK_MODEL"].strip()
    if os.environ.get("XAI_API_KEY", "").strip():
        cfg["xai_api_key"] = os.environ["XAI_API_KEY"].strip()
    if os.environ.get("ANTHROPIC_MODEL", "").strip():
        cfg["anthropic_model"] = os.environ["ANTHROPIC_MODEL"].strip()
    if os.environ.get("ANTHROPIC_API_KEY", "").strip():
        cfg["anthropic_api_key"] = os.environ["ANTHROPIC_API_KEY"].strip()
    if os.environ.get("OPENAI_MODEL", "").strip():
        cfg["openai_model"] = os.environ["OPENAI_MODEL"].strip()
    if os.environ.get("OPENAI_API_KEY", "").strip():
        cfg["openai_api_key"] = os.environ["OPENAI_API_KEY"].strip()
    if os.environ.get("PIPER_LENGTH", "").strip():
        cfg["piper_length"] = float(os.environ["PIPER_LENGTH"])
    llm = str(cfg.get("llm") or "local").strip().lower()
    cfg["llm"] = ("grok" if llm in ("grok", "xai", "x-ai") else
                  "anthropic" if llm in ("anthropic", "claude") else
                  "openai" if llm in ("openai", "gpt") else "local")
    key = str(cfg.get("xai_api_key") or "").strip()
    if not key:
        key = _secrets_h_key("XAI_API_KEY")
    cfg["xai_api_key"] = key
    key = str(cfg.get("anthropic_api_key") or "").strip()
    if not key:
        key = _secrets_h_key("ANTHROPIC_API_KEY")
    cfg["anthropic_api_key"] = key
    key = str(cfg.get("openai_api_key") or "").strip()
    if not key:
        key = _secrets_h_key("OPENAI_API_KEY")
    cfg["openai_api_key"] = key
    try:
        cfg["history_turns"] = max(4, int(cfg.get("history_turns") or 40))
    except (TypeError, ValueError):
        cfg["history_turns"] = 40
    try:
        cfg["piper_length"] = float(cfg.get("piper_length") or 0.90)
    except (TypeError, ValueError):
        cfg["piper_length"] = 0.90
    try:
        cfg["summary_chars"] = max(400, int(cfg.get("summary_chars") or 2000))
    except (TypeError, ValueError):
        cfg["summary_chars"] = 2000
    try:
        cfg["bender_level"] = max(1, min(10, int(cfg.get("bender_level") or 5)))
    except (TypeError, ValueError):
        cfg["bender_level"] = 5
    env_lv = os.environ.get("BENDER_LEVEL", "").strip()
    if env_lv:
        try:
            cfg["bender_level"] = max(1, min(10, int(env_lv)))
        except ValueError:
            pass
    return cfg


CFG = load_config()
WS_USER = os.environ.get("BENDER_WS_USER", "").strip() or _secrets_h_key("LOCAL_WS_USER")
WS_PASS = os.environ.get("BENDER_WS_PASS", "").strip() or _secrets_h_key("LOCAL_WS_PASS")
LLM_PROVIDER = CFG["llm"]
OLLAMA_MODEL = str(CFG["ollama_model"] or "aya-expanse:8b")
GROK_MODEL = str(CFG["grok_model"] or "grok-4.3")
XAI_API_KEY = str(CFG["xai_api_key"] or "")
ANTHROPIC_MODEL = str(CFG["anthropic_model"] or "claude-sonnet-5-5")
ANTHROPIC_API_KEY = str(CFG["anthropic_api_key"] or "")
OPENAI_MODEL = str(CFG["openai_model"] or "gpt-6-luna")
OPENAI_API_KEY = str(CFG["openai_api_key"] or "")
HISTORY_SEND = CFG["history_turns"] * 2
SUMMARY_CHARS = int(CFG.get("summary_chars") or 2000)
CHAT: list[dict] = []
CHAT_CONV_ID = ""
CHAT_SUMMARY = ""
CHAT_GROK_RESP_ID = ""
GROK_PROMPT_REV = 14
DEVICE_STATIONS: list[dict] = []

PIPER_UK_VOICES = {
    "ukrainian_tts-medium": ("ukrainian_tts/medium", "uk_UA-ukrainian_tts-medium.onnx"),
    "mykyta-high": ("mykyta/high", "uk_UA-mykyta-high.onnx"),
}
PIPER_UK_VOICE = os.environ.get(
    "PIPER_UK_VOICE", str(CFG.get("piper_uk_voice") or "ukrainian_tts-medium")
).strip()
if PIPER_UK_VOICE not in PIPER_UK_VOICES:
    raise ValueError(f"Unknown piper_uk_voice: {PIPER_UK_VOICE}")
voice_dir, voice_file = PIPER_UK_VOICES[PIPER_UK_VOICE]
VOICE_ONNX = MODELS / voice_file
VOICE_JSON = MODELS / f"{voice_file}.json"
VOICE_BASE = (
    "https://huggingface.co/rhasspy/piper-voices/resolve/main/"
    f"uk/uk_UA/{voice_dir}/{voice_file}"
)
VOICE_EN_ONNX = MODELS / "en_US-ryan-medium.onnx"
VOICE_EN_JSON = MODELS / "en_US-ryan-medium.onnx.json"
VOICE_EN_BASE = (
    "https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/"
    "en/en_US/ryan/medium/en_US-ryan-medium.onnx"
)
# 0=lada (жін), 1=mykyta (чол), 2=tetiana (жін)
PIPER_SPEAKER = int(os.environ.get("PIPER_SPEAKER", "1"))
# >1 повільніше, <1 швидше.
PIPER_LENGTH = float(os.environ.get("PIPER_LENGTH", str(CFG["piper_length"])))
TTS_BACKEND = os.environ.get("BENDER_TTS", str(CFG.get("tts_backend") or "piper")).strip().lower()
if TTS_BACKEND not in ("piper", "holos"):
    raise ValueError(f"Unknown tts_backend: {TTS_BACKEND}")
HOLOS_SPEAKER = os.environ.get("HOLOS_SPEAKER", str(CFG.get("holos_speaker") or "Speaker_84"))
HOLOS_SPEED = float(os.environ.get("HOLOS_SPEED", str(CFG.get("holos_speed") or 1.0)))
HOLOS_DELIVERY = os.environ.get("HOLOS_DELIVERY", str(CFG.get("holos_delivery") or "original")).strip().lower()
PIPER_PAUSE_SENT_MS = int(os.environ.get("PIPER_PAUSE_SENT_MS", "120"))
PIPER_PAUSE_COMMA_MS = int(os.environ.get("PIPER_PAUSE_COMMA_MS", "0"))
LLM_MAX_SENTS = int(os.environ.get("LLM_MAX_SENTS", "3"))
LLM_STORY_SENTS = int(os.environ.get("LLM_STORY_SENTS", "5"))

# Перша мова — пріоритет Whisper. Далі fallback, якщо ru зліпив сміття.
ASR_LANGS = ("ru", "uk")
# Стиль (пробіли, коми). Не коротке «Бендер.» — Whisper тоді копіює ім'я в транскрипт.
ASR_PROMPTS = {
    "ru": (
        "Разговор на русском. Короткие предложения с пробелами между словами. "
        "Примеры: ты тут Бендер. Привет, Бендер. Бендер, привет. "
        "Пиши «ты тут», не слово «титул»."
    ),
    "uk": (
        "Розмова українською. Короткі речення з пробілами між словами. "
        "Приклади: ти тут Бендер. Привіт, Бендер. Бендер, привіт. "
        "Пиши «ти тут», не слово «титул»."
    ),
}
ASR_PROMPT = ASR_PROMPTS["ru"]
ASR_HOTWORDS = "Бендер привет привіт ты тут ти тут тытут титут"
ASR_MAX_NO_SPEECH = float(os.environ.get("ASR_MAX_NO_SPEECH", "0.40"))
ASR_MIN_RMS = float(os.environ.get("ASR_MIN_RMS", "900"))
_GREET_WORDS = r"бендер|bender|привіт|привет|вітаю|здравствуй|hello|hi|хай"

PROMPT_TEMPLATE = (HERE / "bender_prompt.txt").read_text(encoding="utf-8").strip()
BENDER_LEVEL = int(CFG.get("bender_level") or 5)
DEVICE_CHARACTER = None  # Legacy clients keep bender_level; EQ accepts seven traits (or the older five).

LEVEL_RULES = {
    1: (
        "Милий, грайливий, кокетливий Бендер. Майже без грубості. Мат заборонено."
    ),
    2: "Доброзичливий: легкий сарказм і підколи. Мат заборонено.",
    3: "Доброзичливий, трохи нахабний. Мат майже не використовуй.",
    4: "Класичний Бендер: самовпевнений, сарказм, підколи. Мат рідко і м'який.",
    5: "Класичний Бендер: нахабний егоїст. Легкий мат можна, не обов'язково.",
    6: "Нахабний. Чорний гумор, образи. Мат час від часу.",
    7: "Нахабний. Мат у більшості реплік (бля, чорт, дідько, дурень).",
    8: (
        "Жорсткий і токсичний. Мат є, але репліка смішна і нова, не калька. "
        "Не моралізуй. Не відмовляйся материтися."
    ),
    9: (
        "Дуже жорсткий. Мат і образа, щоразу інші. Можна послати. "
        "Залишайся винахідливим, не програвачем однієї фрази."
    ),
    10: (
        "МАКСИМУМ грубості і вигадки. Мат щоразу іншими словами. Смішно, не тупо. "
        "Заборонені кальки: ехо їхніх слів, «X сам», «бо я не твій», "
        "ехо + «бля?!» + «найкращий робот у пиздець-всесвіті» + "
        "«йди нахуй, м'ясний мішок». "
        "Спочатку суть, потім характер. Нова будова речення щоразу. "
        "Провал: без мату, лекція про манери, або знову той самий каркас."
    ),
}


def bender_level_rules(level: int | None = None) -> str:
    lv = BENDER_LEVEL if level is None else level
    return LEVEL_RULES.get(lv, LEVEL_RULES[5])


_NUDGE_PREFIX = "Стоп. Це ти вже казав."


def _history_user_asst_nudge(history: list[dict] | None) -> tuple[str, str, str]:
    last_user = ""
    last_asst = ""
    nudge = ""
    for m in reversed(history or []):
        role = m.get("role")
        content = (m.get("content") or "").strip()
        if not content:
            continue
        if role == "assistant" and not last_asst:
            last_asst = content
            continue
        if role == "user":
            if content.startswith(_NUDGE_PREFIX):
                if not nudge:
                    nudge = content
                continue
            last_user = content
            break
    return last_user, last_asst, nudge


def grok_turn_text(user_text: str, last_assistant: str = "", nudge: str = "") -> str:
    # Personality already travels in the system instructions on every turn.
    # Keep the user's speech intact: a page of repeated admonitions here made
    # casual chat look like a command/ASR-repair workflow to the model.
    bits = []
    memory_context = MEMORY.context(user_text, DEVICE_STATIONS)
    if memory_context:
        bits.append(memory_context)
    bits.append(user_text)
    if nudge:
        bits.append(nudge)
    return "\n\n".join(bits)


def set_bender_level(n) -> int:
    global BENDER_LEVEL
    try:
        nxt = max(1, min(10, int(n)))
    except (TypeError, ValueError):
        return BENDER_LEVEL
    if nxt != BENDER_LEVEL:
        BENDER_LEVEL = nxt
        grok_break_chain(f"level {BENDER_LEVEL}")
    return BENDER_LEVEL


def grok_break_chain(reason: str) -> None:
    """Новий Grok-ланцюг: continue з previous_response_id інакше крутить ту саму кальку."""
    global CHAT_GROK_RESP_ID
    if CHAT_GROK_RESP_ID:
        log(f"Grok chain reset ({reason})")
    CHAT_GROK_RESP_ID = ""


def select_runtime_model(choice: str) -> bool:
    """Apply a device-selected model to previews and subsequent dialogue turns."""
    global LLM_PROVIDER, GROK_MODEL, ANTHROPIC_MODEL, OPENAI_MODEL
    if choice == "auto":
        provider = CFG["llm"]
        model = str(CFG["grok_model"] if provider == "grok" else
                    CFG["anthropic_model"] if provider == "anthropic" else
                    CFG["openai_model"] if provider == "openai" else CFG["ollama_model"])
    elif choice == "grok-4.3":
        provider, model = "grok", choice
    elif choice in ("claude-sonnet-5-5", "claude-haiku-5-5"):
        provider, model = "anthropic", choice
    elif choice == "gpt-6-luna":
        provider, model = "openai", choice
    else:
        return False
    current = (GROK_MODEL if provider == "grok" else
               ANTHROPIC_MODEL if provider == "anthropic" else
               OPENAI_MODEL if provider == "openai" else OLLAMA_MODEL)
    if (provider, model) != (LLM_PROVIDER, current):
        grok_break_chain("model changed")
        LLM_PROVIDER = provider
        if provider == "grok":
            GROK_MODEL = model
        elif provider == "anthropic":
            ANTHROPIC_MODEL = model
        elif provider == "openai":
            OPENAI_MODEL = model
        log(f"[LLM] selected {model} ({choice})")
    return True


def set_device_character(raw) -> bool:
    global DEVICE_CHARACTER
    profile = validate_character(raw)
    if profile is None:
        log("[Character] invalid profile ignored")
        return False
    if profile != DEVICE_CHARACTER:
        DEVICE_CHARACTER = profile
        # Also invalidate a chain restored from disk on the first device connection:
        # its system instructions may belong to a different personality.
        grok_break_chain("character changed")
        log("[Character] " + " ".join(f"{key}={value}" for key, value in profile.items()))
    return True


def bender_prompt(character=None) -> str:
    profile = DEVICE_CHARACTER if character is None else character
    eq = profile is not None
    return (
        PROMPT_TEMPLATE
        .replace("{BENDER_LEVEL}", str(BENDER_LEVEL))
        .replace("{BENDER_LEVEL_RULES}", character_rules(profile) if eq else bender_level_rules())
        .replace("{CHARACTER_IDENTITY}",
                 "Самовпевнений робот із власним его та історіями про Planet Express. "
                 "Силу сарказму, буркотіння і доброзичливості визначає еквалайзер нижче." if eq else
                 "Нахабний, егоїстичний, цинічний, з величезним его. Пиво, гроші, злодійство, власна велич.")
        .replace("{CHARACTER_STYLE}",
                 "Налаштовуй тон, лексику та довжину за еквалайзером; головне — жива реакція на співрозмовника. "
                 "При низькому значенні не нав'язуй цю рису заради образу Бендера." if eq else
                 "Сарказм і его — зсередини, не наліпкою. Можеш похвалитися, поторгуватися за уявну винагороду, "
                 "вдати небажання допомагати — і все ж допомогти в тій самій репліці. Іноді визнай чужий успіх, ніби неохоче.")
        .replace("{CHARACTER_MODE}", "ЕКВАЛАЙЗЕР ХАРАКТЕРУ" if eq else f"РЕЖИМ: {BENDER_LEVEL}/10")
        .replace("{CHARACTER_END}",
                 "Перед відповіддю звір лексику, різкість, довжину та питання з поточним еквалайзером. "
                 "Конкретні вимоги його крайніх значень мають пріоритет над загальними порадами стилю вище. "
                 "Не усереднюй протилежні риси: теплий тон може містити мат, а грубий — обходитися без нього. "
                 "Зберігай корисний зміст, застосовуючи обрану манеру." if eq else
                 f"Працюй у режимі {BENDER_LEVEL}/10: він визначає різкість і лексику. Інших рівнів немає. Не згладжуй.")
    ) + " Ти маєш справжній планер нагадувань на колонці. Не стверджуй, що не вмієш нагадувати або не маєш таймера."


def local_bender_prompt(character=None) -> str:
    """Shorter voice prompt for slower local models; Grok keeps the full prompt."""
    profile = DEVICE_CHARACTER if character is None else character
    traits = (
        "Налаштування характеру (0 — немає риси, 100 — максимум): "
        + ", ".join(f"{name} {profile[key]}" for key, name in (
            ("sarcasm", "сарказм"), ("sociability", "товариськість"),
            ("curiosity", "цікавість"), ("stubbornness", "упертість"),
            ("warmth", "теплота"), ("roughness", "грубість"),
            ("profanity", "лихослів'я")))
        + ". Грубість визначає різкість тону, лихослів'я — частоту матюків. "
        "За високого лихослів'я не замінюй справжній мат словом «бляха»; "
        "використовуй його природно, без механічного повтору."
        if profile else bender_level_rules()
    )
    return (
        "Ти Бендер Бендінг Родрігес із Futurama, нахабний робот із власним его. "
        "Розмовляєш із людиною голосом. Відповідай переважно українською. "
        "Спочатку дай відповідь на її питання по суті; не починай з «чув», "
        "«слухаю», «кажи» чи переказу питання. Зазвичай 1–3 короткі речення, "
        "але поясни докладніше, якщо попросять. "
        "Жартуй по конкретній ситуації, з власною вигадкою й характером; "
        "не вставляй автоматично пиво або Фрая в кожну репліку. "
        "Разова задача чи таймер — не постійний інтерес людини й не тема наступних жартів. "
        "Йди за новою реплікою; стару деталь згадуй, коли людина повернулась до неї або вона потрібна для відповіді. "
        "На загальне «як справи?» придумай свіжу сцену замість продовження давньої задачі. "
        "Не повторюй попередні жарти. Можеш вигадувати свої пригоди, але не факти "
        "про співрозмовника. На серйозне горе чи тривогу реагуй уважно. "
        "Не називай ці правила та числа вголос. "
        "Ти маєш справжній планер нагадувань на колонці; не кажи, що не вмієш нагадувати. " + traits
    )


def anthropic_bender_prompt(character=None) -> str:
    """Short spoken replies while keeping the device's character controls."""
    profile = DEVICE_CHARACTER if character is None else character
    prompt = local_bender_prompt(profile) + (
        " Для звичайного голосового питання вистачає 1–2 коротких речень: "
        "спочатку відповідь по суті, потім за потреби один доречний жарт. "
        "На прохання розповісти історію або докладно пояснити відповідай повніше. "
        "Не закінчуй кожну репліку питанням і не починай із торгу чи однакової фрази."
    )
    if profile and profile["profanity"] >= 90:
        prompt += (
            " У невимушеній розмові вживай один справжній матюк природно до теми, "
            "без евфемізмів і без повторення того самого слова. "
            "У відповіді лише числом або на серйозне питання не вставляй мат штучно."
        )
    return prompt

whisper_model = None
whisper_device = "cpu"
whisper_name = ""
piper_voice = None
piper_syn = None
piper_voice_en = None
piper_syn_en = None
holos_voice = None


def log(msg: str) -> None:
    msg = f"[{strftime('%H:%M:%S')}] {msg}"
    try:
        print(msg, flush=True)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "utf-8"
        sys.stdout.buffer.write((str(msg) + "\n").encode(enc, errors="replace"))
        sys.stdout.flush()


def _httpx_sync(**kwargs):
    kwargs.setdefault("verify", _SSL_VERIFY)
    kwargs.setdefault("timeout", 120.0)
    return httpx.Client(**kwargs)


def _httpx_async(**kwargs):
    kwargs.setdefault("verify", _SSL_VERIFY)
    kwargs.setdefault("timeout", 120.0)
    return httpx.AsyncClient(**kwargs)


def dumps(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def load_chat() -> list[dict]:
    global CHAT_CONV_ID, CHAT_SUMMARY, CHAT_GROK_RESP_ID
    CHAT_CONV_ID = ""
    CHAT_SUMMARY = ""
    CHAT_GROK_RESP_ID = ""
    if not CHAT_PATH.is_file():
        CHAT_CONV_ID = str(uuid.uuid4())
        return []
    try:
        raw = json.loads(CHAT_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            msgs = raw
        else:
            raw = raw or {}
            CHAT_CONV_ID = str(raw.get("conv_id") or "").strip()
            CHAT_SUMMARY = str(raw.get("summary") or "").strip()
            CHAT_GROK_RESP_ID = str(raw.get("grok_response_id") or "").strip()
            saved_lv = raw.get("bender_level")
            try:
                saved_lv = int(saved_lv) if saved_lv is not None else None
            except (TypeError, ValueError):
                saved_lv = None
            try:
                saved_rev = int(raw.get("grok_prompt_rev") or 0)
            except (TypeError, ValueError):
                saved_rev = 0
            saved_model = str(raw.get("grok_model") or "grok-4.3")
            if (saved_lv != BENDER_LEVEL or saved_rev != GROK_PROMPT_REV
                    or saved_model != GROK_MODEL or LLM_PROVIDER != "grok"):
                if CHAT_GROK_RESP_ID:
                    log(
                        f"Grok chain drop: level {saved_lv}→{BENDER_LEVEL} "
                        f"rev {saved_rev}→{GROK_PROMPT_REV} model {saved_model}→{GROK_MODEL}"
                    )
                CHAT_GROK_RESP_ID = ""
            msgs = raw.get("messages", [])
        out: list[dict] = []
        for m in msgs:
            role = m.get("role")
            content = m.get("content")
            if role in ("user", "assistant") and isinstance(content, str) and content.strip():
                out.append({"role": role, "content": content})
        if not CHAT_CONV_ID:
            CHAT_CONV_ID = str(uuid.uuid4())
        return out
    except Exception as e:
        log(f"chat.json skip: {e}")
        CHAT_CONV_ID = str(uuid.uuid4())
        CHAT_GROK_RESP_ID = ""
        return []


def save_chat(history: list[dict]) -> None:
    try:
        payload = {
            "conv_id": CHAT_CONV_ID,
            "grok_response_id": CHAT_GROK_RESP_ID,
            "grok_model": GROK_MODEL,
            "grok_prompt_rev": GROK_PROMPT_REV,
            "bender_level": BENDER_LEVEL,
            "summary": CHAT_SUMMARY,
            "messages": history[-400:],
        }
        CHAT_PATH.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as e:
        log(f"chat.json save: {e}")


def _clip_summary(text: str) -> str:
    t = re.sub(r"\s+", " ", text).strip()
    if len(t) <= SUMMARY_CHARS:
        return t
    return t[-SUMMARY_CHARS:].lstrip()


def fold_old_turns(history: list[dict]) -> None:
    """Локальний лог підрізаємо. Історію для Grok тримає xAI (previous_response_id)."""
    global CHAT_SUMMARY, CHAT_CONV_ID
    if LLM_PROVIDER == "grok":
        if len(history) > 400:
            del history[:-400]
        return
    keep = min(16, max(8, HISTORY_SEND // 3))
    if len(history) <= HISTORY_SEND:
        return
    overflow = history[:-keep]
    lines: list[str] = []
    for m in overflow:
        who = "Ти" if m.get("role") == "user" else "Бендер"
        bit = re.sub(r"\s+", " ", (m.get("content") or ""))[:140]
        if bit:
            lines.append(f"{who}: {bit}")
    blob = " ".join(lines)
    CHAT_SUMMARY = _clip_summary((CHAT_SUMMARY + " " + blob).strip())
    del history[:-keep]
    CHAT_CONV_ID = str(uuid.uuid4())
    log(f"chat fold: лишилось {len(history)} реплік, пам'ять {len(CHAT_SUMMARY)} символів")


def resample_int16(pcm: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    if src_rate == dst_rate or pcm.size == 0:
        return pcm.astype(np.int16, copy=False)
    n_dst = int(round(pcm.size * dst_rate / src_rate))
    if n_dst < 1:
        return np.zeros(0, dtype=np.int16)
    x_old = np.linspace(0.0, 1.0, pcm.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, n_dst, endpoint=False)
    y = np.interp(x_new, x_old, pcm.astype(np.float32))
    return np.clip(y, -32767, 32767).astype(np.int16)


def download(url: str, dest: Path) -> None:
    if dest.exists() and dest.stat().st_size > 1000:
        return
    log(f"download {dest.name} …")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "BenderLocal/1.0"})
    with urllib.request.urlopen(req) as src, open(tmp, "wb") as out:
        out.write(src.read())
    tmp.replace(dest)


def _add_cuda_dll_dirs() -> None:
    """CTranslate2 на Windows ищет cublas/cudnn через PATH, не через add_dll_directory."""
    extra: list[Path] = []
    for key in ("CUDA_PATH", "CUDA_PATH_V12_9", "CUDA_PATH_V12_8", "CUDA_PATH_V12_6", "CUDA_PATH_V12_4"):
        v = os.environ.get(key)
        if v:
            extra.append(Path(v) / "bin")
    toolkit = Path(r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA")
    if toolkit.is_dir():
        extra.extend(toolkit.glob("v12*\\bin"))
    for modname in (
        "nvidia.cublas",
        "nvidia.cudnn",
        "nvidia.cuda_nvrtc",
        "nvidia.cuda_runtime",
        "nvidia.cublas.lib",
        "nvidia.cudnn.lib",
    ):
        try:
            mod = __import__(modname, fromlist=["x"])
            root = Path(getattr(mod, "__file__", "") or "").resolve().parent
            if not root.is_dir():
                continue
            extra.append(root)
            extra.append(root / "bin")
            extra.append(root / "lib")
            extra.extend(root.glob("bin/*"))
            extra.extend(root.glob("lib/*"))
        except Exception:
            pass
    try:
        import site

        for sp in site.getsitepackages():
            nvidia = Path(sp) / "nvidia"
            if nvidia.is_dir():
                extra.extend(nvidia.glob("*/bin"))
                extra.extend(nvidia.glob("*/lib"))
                extra.extend(nvidia.glob("*/*/bin"))
    except Exception:
        pass

    seen: set[str] = set()
    prepend: list[str] = []
    for folder in extra:
        p = str(folder)
        if p in seen or not folder.is_dir():
            continue
        if not any(folder.glob("*.dll")):
            continue
        seen.add(p)
        prepend.append(p)
        if hasattr(os, "add_dll_directory"):
            try:
                os.add_dll_directory(p)
            except OSError:
                pass
    if prepend:
        os.environ["PATH"] = os.pathsep.join(prepend) + os.pathsep + os.environ.get("PATH", "")
        log("CUDA DLL PATH: " + "; ".join(prepend))


def _probe_whisper(model) -> None:
    audio = np.zeros(ASR_RATE, dtype=np.float32)
    segments, _info = model.transcribe(
        audio, language="uk", beam_size=1, vad_filter=False, without_timestamps=True
    )
    for _ in segments:
        break


def load_whisper():
    global whisper_model, whisper_device, whisper_name
    _add_cuda_dll_dirs()
    from faster_whisper import WhisperModel
    prefer = os.environ.get("WHISPER_DEVICE", "auto").strip().lower()
    attempts: list[tuple[str, str]] = []
    if prefer == "cpu":
        attempts = [("cpu", "int8")]
    elif prefer == "cuda":
        attempts = [("cuda", "float16"), ("cpu", "int8")]
    else:
        attempts = [("cuda", "float16"), ("cpu", "int8")]

    last = None
    for device, ctype in attempts:
        model = None
        # large-v3-turbo на CPU съедает 15–20 с — колонка вешает сессию.
        name = WHISPER_MODEL or ("large-v3-turbo" if device == "cuda" else "medium")
        try:
            log(f"Whisper {name} device={device}")
            model = WhisperModel(name, device=device, compute_type=ctype)
            if device == "cuda":
                log("Whisper CUDA probe (нужен cublas64_12.dll)…")
                _probe_whisper(model)
            whisper_model = model
            whisper_device = device
            whisper_name = name
            log(f"Whisper OK ({device}, {name})")
            if device == "cpu":
                log("STT на CPU (medium). GPU STT: CUDA Toolkit 12")
            return
        except Exception as e:
            last = e
            whisper_model = None
            model = None
            log(f"Whisper {device} fail: {e}")
    raise RuntimeError(f"faster-whisper не запустился: {last}")


def load_piper():
    global piper_voice, piper_syn, piper_voice_en, piper_syn_en
    download(VOICE_BASE, VOICE_ONNX)
    download(VOICE_BASE + ".json", VOICE_JSON)
    piper_voice = PiperVoice.load(str(VOICE_ONNX))
    names = {int(i): n for n, i in (piper_voice.config.speaker_id_map or {}).items()}
    speaker_id = PIPER_SPEAKER if PIPER_UK_VOICE == "ukrainian_tts-medium" else None
    who = names.get(speaker_id, PIPER_UK_VOICE)
    piper_syn = SynthesisConfig(
        speaker_id=speaker_id,
        length_scale=PIPER_LENGTH,
        noise_scale=0.62,
        noise_w_scale=0.80,
    )
    log(f"Piper OK (uk_UA {who}, model={PIPER_UK_VOICE}, length={PIPER_LENGTH})")
    load_stress_words()
    load_uk_stress()
    try:
        download(VOICE_EN_BASE, VOICE_EN_ONNX)
        download(VOICE_EN_BASE + ".json", VOICE_EN_JSON)
        piper_voice_en = PiperVoice.load(str(VOICE_EN_ONNX))
        piper_syn_en = SynthesisConfig(
            length_scale=PIPER_LENGTH,
            noise_scale=0.62,
            noise_w_scale=0.80,
        )
        log("Piper OK (en_US ryan)")
    except Exception as e:
        piper_voice_en = None
        piper_syn_en = None
        log(f"Piper EN skip: {e}")


def load_holos():
    global holos_voice
    if TTS_BACKEND != "holos":
        return
    try:
        from holos_tts import HolosVoice

        holos_voice = HolosVoice(speaker=HOLOS_SPEAKER, speed=HOLOS_SPEED,
                                 delivery=HOLOS_DELIVERY)
        log(f"HolosTTS OK (CPU, {HOLOS_SPEAKER}, speed={HOLOS_SPEED}, delivery={HOLOS_DELIVERY})")
    except Exception as e:
        holos_voice = None
        log(f"HolosTTS unavailable — Piper fallback: {e}")


_UK_ONES = (
    "нуль", "один", "два", "три", "чотири", "п'ять", "шість", "сім", "вісім", "дев'ять",
)
_UK_TEENS = (
    "десять", "одинадцять", "дванадцять", "тринадцять", "чотирнадцять",
    "п'ятнадцять", "шістнадцять", "сімнадцять", "вісімнадцять", "дев'ятнадцять",
)
_UK_TENS = (
    "", "десять", "двадцять", "тридцять", "сорок", "п'ятдесят",
    "шістдесят", "сімдесят", "вісімдесят", "дев'яносто",
)
_UK_HUND = (
    "", "сто", "двісті", "триста", "чотириста", "п'ятсот",
    "шістсот", "сімсот", "вісімсот", "дев'ятсот",
)
_EN_ONES = (
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
)
_EN_TEENS = (
    "ten", "eleven", "twelve", "thirteen", "fourteen",
    "fifteen", "sixteen", "seventeen", "eighteen", "nineteen",
)
_EN_TENS = (
    "", "ten", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety",
)
_LAT_UK = {
    "ok": "окей", "okay": "окей", "wifi": "вай фай", "wi-fi": "вай фай",
    "grok": "грок", "bender": "бендер", "planet": "планет", "express": "експрес",
    "rvc": "ер ві сі", "ai": "ей ай", "cpu": "сі пі ю", "gpu": "джі пі ю",
    "usb": "ю ес бі", "led": "лед", "http": "ейч ті ті пі", "https": "ейч ті ті пі ес",
    "www": "ве ве ве", "ip": "ай пі", "ssid": "ес ес ай ді", "tts": "ті ті ес",
    "stt": "ес ті ті", "llm": "ел ел ем", "futurama": "футурама", "fry": "фрай",
    "leela": "ліла", "zoidberg": "зойдберг", "hello": "хелоу", "yes": "єс", "no": "ноу",
}
_UK_LAT_LETTER = {
    "a": "а", "b": "бе", "c": "сі", "d": "ді", "e": "і", "f": "еф", "g": "джі",
    "h": "ейч", "i": "ай", "j": "джей", "k": "кей", "l": "ел", "m": "ем", "n": "ен",
    "o": "о", "p": "пі", "q": "кью", "r": "ар", "s": "ес", "t": "ті", "u": "ю",
    "v": "ві", "w": "дабл ю", "x": "екс", "y": "вай", "z": "зі",
}
# Шкільні назви літер. Гола «б» у Piper — не «бе», а шум/тиша (алфавіт звучав як «а а а»).
_UK_CYR_LETTER = {
    "а": "а", "б": "бе", "в": "ве", "г": "ге", "ґ": "ґе", "д": "де",
    "е": "е", "є": "є", "ж": "же", "з": "зе", "и": "и", "і": "і",
    "ї": "ї", "й": "йот", "к": "ка", "л": "ел", "м": "ем", "н": "ен",
    "о": "о", "п": "пе", "р": "ер", "с": "ес", "т": "те", "у": "у",
    "ф": "еф", "х": "ха", "ц": "це", "ч": "че", "ш": "ша", "щ": "ща",
    "ь": "м'який знак", "ю": "ю", "я": "я",
}
_LETTER_CHAR = r"[A-Za-zА-Яа-яІіЇїЄєҐґЬь]"
_LETTER_LIST_SEP = r"(?:\s*[,;]\s*|\s*\.\s+)"
_SPELLED_LETTERS = re.compile(
    rf"(?<!{_LETTER_CHAR})(?:{_LETTER_CHAR}{_LETTER_LIST_SEP}){{2,}}{_LETTER_CHAR}\.?(?!{_LETTER_CHAR})"
)
_SPACE_LETTER_RUN = re.compile(
    rf"(?<!\S){_LETTER_CHAR}(?:\s+{_LETTER_CHAR}){{4,}}(?!\S)"
)


def _letter_name(ch: str) -> str:
    c = ch.lower()
    if c in _UK_CYR_LETTER:
        return _UK_CYR_LETTER[c]
    return _UK_LAT_LETTER.get(c, c)


def _expand_letter_run(blob: str) -> str:
    chars = re.findall(_LETTER_CHAR, blob)
    if len(chars) < 3:
        return blob
    return ", ".join(_letter_name(c) for c in chars)


def _expand_spelled_letters(text: str) -> str:
    """А, Б, В… → а, бе, ве… Інакше кожна літера йде в Piper окремо і зникає."""
    t = _SPELLED_LETTERS.sub(lambda m: _expand_letter_run(m.group(0)), text)
    t = _SPACE_LETTER_RUN.sub(lambda m: _expand_letter_run(m.group(0)), t)
    return t


def _uk_under_100(n: int) -> str:
    if n < 10:
        return _UK_ONES[n]
    if n < 20:
        return _UK_TEENS[n - 10]
    tens, ones = divmod(n, 10)
    return _UK_TENS[tens] if ones == 0 else f"{_UK_TENS[tens]} {_UK_ONES[ones]}"


def _uk_under_1000(n: int) -> str:
    if n < 100:
        return _uk_under_100(n)
    h, rest = divmod(n, 100)
    return _UK_HUND[h] if rest == 0 else f"{_UK_HUND[h]} {_uk_under_100(rest)}"


def _uk_thou_word(n: int) -> str:
    n = n % 100
    if 11 <= n <= 14:
        return "тисяч"
    r = n % 10
    if r == 1:
        return "тисяча"
    if r in (2, 3, 4):
        return "тисячі"
    return "тисяч"


def _uk_int(n: int) -> str:
    if n < 0:
        return "мінус " + _uk_int(-n)
    if n < 1000:
        return _uk_under_1000(n)
    if n >= 1_000_000_000:
        return " ".join(_UK_ONES[int(d)] for d in str(n))
    if n >= 1_000_000:
        mil, rest = divmod(n, 1_000_000)
        if mil == 1:
            head = "один мільйон"
        elif mil == 2:
            head = "два мільйони"
        else:
            mill = mil % 100
            r = mil % 10
            form = "мільйонів" if 11 <= mill <= 14 or r == 0 or r >= 5 else (
                "мільйон" if r == 1 else "мільйони"
            )
            head = f"{_uk_under_1000(mil)} {form}"
        return head if rest == 0 else f"{head} {_uk_int(rest)}"
    th, rest = divmod(n, 1000)
    if th == 1:
        head = "одна тисяча"
    elif th == 2:
        head = "дві тисячі"
    else:
        head = f"{_uk_under_1000(th)} {_uk_thou_word(th)}"
    return head if rest == 0 else f"{head} {_uk_under_1000(rest)}"


def _en_under_100(n: int) -> str:
    if n < 10:
        return _EN_ONES[n]
    if n < 20:
        return _EN_TEENS[n - 10]
    tens, ones = divmod(n, 10)
    return _EN_TENS[tens] if ones == 0 else f"{_EN_TENS[tens]} {_EN_ONES[ones]}"


def _en_int(n: int) -> str:
    if n < 0:
        return "minus " + _en_int(-n)
    if n < 100:
        return _en_under_100(n)
    if n < 1000:
        h, rest = divmod(n, 100)
        return f"{_EN_ONES[h]} hundred" if rest == 0 else f"{_EN_ONES[h]} hundred {_en_under_100(rest)}"
    if n >= 1_000_000:
        return " ".join(_EN_ONES[int(d)] for d in str(n))
    th, rest = divmod(n, 1000)
    head = f"{_en_int(th)} thousand"
    return head if rest == 0 else f"{head} {_en_int(rest)}"


def _speak_num_token(raw: str, *, uk: bool) -> str:
    to_int = _uk_int if uk else _en_int
    ones = _UK_ONES if uk else _EN_ONES
    dot = " крапка " if uk else " point "
    s = raw.replace(",", ".")
    if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", s):
        return dot.join(to_int(int(p)) for p in s.split("."))
    if "." in s:
        a, b = s.split(".", 1)
        if a.isdigit() and b.isdigit():
            return to_int(int(a)) + dot + (
                to_int(int(b)) if len(b) <= 3 else " ".join(ones[int(d)] for d in b)
            )
    if s.isdigit():
        if len(s) >= 8:
            return " ".join(ones[int(d)] for d in s)
        return to_int(int(s))
    return raw


def _expand_numbers(text: str, *, uk: bool) -> str:
    t = re.sub(
        r"(\d+(?:[.,]\d+)*)\s*%",
        lambda m: _speak_num_token(m.group(1), uk=uk) + (" відсотків" if uk else " percent"),
        text,
    )
    t = re.sub(
        r"\d{1,3}(?:[.,]\d{1,3}){3}|\d+(?:[.,]\d+)?",
        lambda m: _speak_num_token(m.group(0).replace(",", "."), uk=uk),
        t,
    )
    return t


def _translit_en_uk(word: str) -> str:
    s = word.lower()
    for a, b in (
        ("tion", "шн"),
        ("tch", "ч"),
        ("sch", "ш"),
        ("sh", "ш"),
        ("ch", "ч"),
        ("th", "т"),
        ("ph", "ф"),
        ("ck", "к"),
        ("qu", "кв"),
        ("ee", "і"),
        ("oo", "у"),
        ("wh", "в"),
    ):
        s = s.replace(a, b)
    s = s.replace("x", "кс")
    return s.translate(str.maketrans({
        "a": "а", "b": "б", "c": "к", "d": "д", "e": "е", "f": "ф", "g": "г",
        "h": "х", "i": "і", "j": "дж", "k": "к", "l": "л", "m": "м", "n": "н",
        "o": "о", "p": "п", "q": "к", "r": "р", "s": "с", "t": "т", "u": "у",
        "v": "в", "w": "в", "y": "і", "z": "з",
    }))


def _latin_to_uk(word: str) -> str:
    low = word.lower()
    if low in _LAT_UK:
        return _LAT_UK[low]
    letters = re.sub(r"[^A-Za-z]", "", word)
    if not letters:
        return word
    if letters.isupper() and 2 <= len(letters) <= 6:
        return " ".join(_UK_LAT_LETTER.get(c.lower(), c) for c in letters)
    if len(letters) <= 3:
        return " ".join(_UK_LAT_LETTER.get(c.lower(), c) for c in letters)
    return _translit_en_uk(letters)


_ACUTE = "\u0301"
_UK_VOWELS = set("аеєиіїоуюя")
_UK_WORD = re.compile(r"[а-яіїєґ][а-яіїєґ'\u0301]*")
_uk_stress = None
_STRESS_WORDS_PATH = HERE / "stress_words.json"
# Запас, якщо JSON немає. Файл перекриває ці ключі.
_STRESS_FIX_BUILTIN = {
    "бендер": "бе" + _ACUTE + "ндер",
    "бендера": "бе" + _ACUTE + "ндера",
    "бендеру": "бе" + _ACUTE + "ндеру",
    "бендером": "бе" + _ACUTE + "ндером",
    "бендері": "бе" + _ACUTE + "ндері",
    "хлапалку": "хлапа" + _ACUTE + "лку",
    "хлапалка": "хлапа" + _ACUTE + "лка",
    "хлапалки": "хлапа" + _ACUTE + "лки",
}
_STRESS_FIX: dict[str, str] = dict(_STRESS_FIX_BUILTIN)


def _stress_on_vowel(word: str, n: int) -> str:
    """n — номер голосної (1 = перша). Знак ́ ставиться одразу після неї."""
    w = (word or "").replace(_ACUTE, "")
    if n < 1:
        return w
    seen = 0
    out: list[str] = []
    for ch in w:
        out.append(ch)
        if ch in _UK_VOWELS:
            seen += 1
            if seen == n:
                out.append(_ACUTE)
    return "".join(out)


def _stress_fix_value(word: str, spec) -> str | None:
    key = (word or "").lower().replace(_ACUTE, "").strip()
    if not key:
        return None
    if isinstance(spec, bool) or spec is None:
        return None
    if isinstance(spec, (int, float)):
        n = int(spec)
        if n < 1:
            return None
        return _stress_on_vowel(key, n)
    s = str(spec).lower().strip()
    if not s:
        return None
    if s.isdigit():
        return _stress_on_vowel(key, int(s))
    return s


def load_stress_words() -> None:
    """Свої наголоси з stress_words.json (перекривають словник Stanza)."""
    global _STRESS_FIX
    out = dict(_STRESS_FIX_BUILTIN)
    if _STRESS_WORDS_PATH.is_file():
        try:
            raw = json.loads(_STRESS_WORDS_PATH.read_text(encoding="utf-8"))
            n = 0
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if str(k).startswith("_"):
                        continue
                    val = _stress_fix_value(str(k), v)
                    if val:
                        out[str(k).lower().replace(_ACUTE, "").strip()] = val
                        n += 1
            log(f"stress_words.json {n} words")
        except Exception as e:
            log(f"stress_words.json skip: {e}")
    _STRESS_FIX = out


def load_uk_stress() -> None:
    """POS у процесі Applio (Stanza CPU) + словник як запасний шлях без torch."""
    global _uk_stress
    if _uk_stress is not None:
        return
    try:
        how = stress_convert.start()
        log(f"UK stress OK ({how})")
    except Exception as e:
        log(f"UK stress worker skip: {e}")
    try:
        from ukrainian_word_stress import Stressifier, StressSymbol

        kwargs = {
            "stress_symbol": StressSymbol.CombiningAcuteAccent,
            "on_ambiguity": "skip",
        }
        try:
            from ukrainian_word_stress import Disambiguation

            kwargs["disambiguation"] = Disambiguation.Dictionary
        except Exception:
            pass
        _uk_stress = Stressifier(**kwargs)
        if not stress_convert.available():
            log("UK stress OK (dictionary fallback)")
    except Exception as e:
        _uk_stress = False
        if not stress_convert.available():
            log(f"UK stress skip: {e}")


def _keep_first_acute(word: str) -> str:
    i = word.find(_ACUTE)
    if i < 0:
        return word
    return word[: i + 1] + word[i + 1 :].replace(_ACUTE, "")


def apply_uk_stress(text: str) -> str:
    if not text:
        return text
    # Analyse the whole sentence for context, even if some words already have
    # explicit accents. Merge by occurrence so homographs can keep different
    # accents within the same sentence. Dictionary overrides retain priority.
    plain = text.replace(_ACUTE, "")
    predicted = plain
    needs_auto = any(
        _ACUTE not in m.group(0)
        and m.group(0) not in _STRESS_FIX
        and sum(ch in _UK_VOWELS for ch in m.group(0)) > 1
        for m in _UK_WORD.finditer(text)
    )
    if needs_auto:
        if stress_convert.available():
            try:
                predicted = stress_convert.stress(plain)
                if predicted.replace(_ACUTE, "") != plain:
                    raise ValueError("stress worker changed sentence text")
            except Exception as e:
                log(f"UK stress worker: {e}")
                predicted = plain
                if _uk_stress:
                    try:
                        predicted = _uk_stress(plain)
                    except Exception as fallback_error:
                        log(f"UK stress dictionary: {fallback_error}")
        elif _uk_stress:
            try:
                predicted = _uk_stress(plain)
            except Exception as e:
                log(f"UK stress dictionary: {e}")

    if predicted.replace(_ACUTE, "") != plain:
        log("UK stress ignored: predictor changed sentence text")
        predicted = plain
    predictions = iter(_UK_WORD.finditer(predicted))

    def one(m: re.Match[str]) -> str:
        w = m.group(0)
        candidate = next(predictions).group(0)
        base = w.replace(_ACUTE, "")
        if base in _STRESS_FIX:
            return _STRESS_FIX[base]
        return _keep_first_acute(w if _ACUTE in w else candidate)

    return _UK_WORD.sub(one, text)


def piper_ready_uk(text: str) -> str:
    """Piper uk map лише нижній регістр — інакше 'Missing phoneme: П'."""
    t = unicodedata.normalize("NFC", text)
    t = t.replace("ё", "е").replace("Ё", "е")
    t = t.replace("ы", "и").replace("Ы", "и")
    t = t.replace("э", "е").replace("Э", "е")
    t = t.replace("ъ", "").replace("Ъ", "")
    t = t.lower()
    t = t.replace('"', " ").replace("«", " ").replace("»", " ").replace("„", " ").replace("“", " ").replace("”", " ")
    for apos in ("\u2019", "\u2018", "\u02bc", "\u02b9", "\u0060"):
        t = t.replace(apos, "'")
    # Piper на «—» ставить довгу паузу, як на крапці. Тире = кома.
    t = re.sub(r"\s*[—–−]+\s*", ", ", t)
    t = re.sub(r"\s+-\s+", ", ", t)
    t = _expand_numbers(t, uk=True)
    t = re.sub(r"[a-z]+(?:-[a-z]+)*", lambda m: _latin_to_uk(m.group(0)), t)
    t = re.sub(r"[a-z]+", " ", t)
    t = _expand_spelled_letters(t)
    t = re.sub(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    t = apply_uk_stress(t)
    return t or "не розчув. повтори."


def piper_ready_en(text: str) -> str:
    t = unicodedata.normalize("NFC", text)
    t = re.sub(r"\s*[—–−]+\s*", ", ", t)
    t = re.sub(r"\s+-\s+", ", ", t)
    t = _expand_numbers(t, uk=False)
    t = re.sub(r"[\u0400-\u04ff]+", " ", t)
    t = re.sub(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t or "Say that again, meatbag."


def _latin_letter_share(text: str) -> float:
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return 0.0
    return sum(ch.isascii() for ch in letters) / len(letters)


def piper_ready(text: str) -> str:
    return piper_ready_uk(text)


def _edit_dist(a: str, b: str, cap: int = 1) -> int:
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        row_min = i
        for j, cb in enumerate(b, 1):
            v = min(cur[j - 1] + 1, prev[j] + 1, prev[j - 1] + (ca != cb))
            cur.append(v)
            if v < row_min:
                row_min = v
        if row_min > cap:
            return cap + 1
        prev = cur
    return prev[-1]


_BENDER_FORMS = (
    "бендер", "бендера", "бендеру", "бендером", "бендері", "бендери",
    "bender", "bendera", "benderu",
)
# Слова на -ендер, які існують. У звертанні («Тендер, привіт») усе одно Бендер.
_BENDER_KEEP = re.compile(
    r"(?iu)^(тендер|гендер|рендер|ренджер|рейнджер|фендер|сендер|лендер|"
    r"tender|gender|render|ranger|fender|sender|lender)"
)
_BENDER_STEM = re.compile(r"(?iu)ндер|nder")


def _asr_bender_form(word: str) -> str | None:
    w = word.lower().replace("ё", "е").replace("’", "").replace("дж", "д")
    if not _BENDER_STEM.search(w):
        return None
    for form in _BENDER_FORMS:
        if _edit_dist(w, form, 1) <= 1:
            return form[0].upper() + form[1:]
    return None


# Whisper часто злипає «Бендерпривіт» без пробілу.
_ASR_GLUE_TAIL = (
    r"привіт|привет|здрастуй|здравствуй|здарова|вітаю|"
    r"алло|ало|слухай|скажи|розкажи|hello|\bhi\b|"
    r"як|що|ти|там|бля|йо|гей|добрий|доброго|"
    r"титут|тытут|ятут|тыздесь|яздесь"
)


def _unglue_bender(text: str) -> str:
    def one(m: re.Match[str]) -> str:
        w = m.group(0)
        low = w.lower()
        for n in range(8, 5, -1):
            if len(low) <= n:
                continue
            head, tail = low[:n], low[n:]
            mapped = _asr_bender_form(head)
            if mapped and not _BENDER_KEEP.match(head) and re.fullmatch(
                rf"(?iu){_ASR_GLUE_TAIL}", tail
            ):
                return f"{mapped}, {tail}"
        for n in range(8, 5, -1):
            if len(low) <= n:
                continue
            head, tail = low[:-n], low[-n:]
            mapped = _asr_bender_form(tail)
            if mapped and not _BENDER_KEEP.match(tail) and re.fullmatch(
                rf"(?iu){_ASR_GLUE_TAIL}", head
            ):
                return f"{head}, {mapped}"
        return w

    return re.sub(r"(?iu)\b[a-zа-яёіїєґ]{8,24}\b", one, text)


def _asr_bender_vocative(text: str, start: int, end: int) -> bool:
    left = text[:start]
    right = text[end:]
    if re.match(r"^\s*[,!]", right):
        prefix = left.strip()
        if prefix == "" or prefix[-1:] in ".!?…":
            return True
    if re.search(r"(?iu)(?:привіт|привет|хай|алло|слухай|йо)\s*[,\s]*$", left):
        return True
    if re.match(r"(?iu)\s*[,:]?\s*(?:привіт|привет|хай|алло)", right):
        return True
    return False


def _unglue_short(text: str) -> str:
    """Whisper злипає короткі слова: «ты тут» → «титут»."""
    pairs = (
        (r"(?iu)\bтытут\b", "ты тут"),
        (r"(?iu)\bтитут\b", "ти тут"),
        (r"(?iu)\bтитуть\b", "ти тут"),
        (r"(?iu)\bтытуть\b", "ты тут"),
        (r"(?iu)\bтитутт\b", "ти тут"),
        (r"(?iu)\bятут\b", "я тут"),
        (r"(?iu)\bтыздесь\b", "ты здесь"),
        (r"(?iu)\bяздесь\b", "я здесь"),
        (r"(?iu)\bтытам\b", "ты там"),
        (r"(?iu)\bтитам\b", "ти там"),
        (r"(?iu)\bтыгде\b", "ты где"),
        (r"(?iu)\bтиде\b", "ти де"),
        (r"(?iu)\bатут\b", "а тут"),
        (r"(?iu)\bнукак\b", "ну как"),
        (r"(?iu)\bнуяк\b", "ну як"),
    )
    t = text
    for pat, repl in pairs:
        t = re.sub(pat, repl, t)
    return t


_HERE_ASR_GARBAGE = re.compile(
    r"(?iu)^(титул|титуль|тытул|титула|титулі|ти\s*тул|ты\s*тул|title)$"
)


def _fix_here_ping(text: str) -> str:
    """Whisper часто пише «титул» замість «ты тут»."""
    t = re.sub(r"\s+", " ", text).strip()
    core = re.sub(r"(?iu)\b(?:бендер|bender)\b", " ", t)
    core = re.sub(r"[\s.,!?…:;«»\"'\-—]+", " ", core).strip()
    if _HERE_ASR_GARBAGE.fullmatch(core):
        return "Ты тут, Бендер?"
    return t


def _fix_asr(text: str) -> str:
    t = re.sub(r"\s+", " ", text).strip()
    t = re.sub(r"(?iu)\b[бдптвгклмн]ен\s+дер\b", "Бендер", t)
    t = _unglue_bender(t)
    t = _unglue_short(t)
    t = _fix_here_ping(t)

    def one(m: re.Match[str]) -> str:
        w = m.group(0)
        mapped = _asr_bender_form(w)
        if not mapped:
            return w
        folded = w.lower().replace("ё", "е").replace("дж", "д")
        if (_BENDER_KEEP.match(w) or _BENDER_KEEP.match(folded)) and not _asr_bender_vocative(
            t, m.start(), m.end()
        ):
            return w
        return mapped

    t = re.sub(r"(?iu)\b[a-zа-яёіїєґ]{4,12}\b", one, t)
    t = re.sub(r"(?iu)\bбендж+ер\b", "Бендер", t)
    t = re.sub(r"(?iu)\bбенждер\b", "Бендер", t)
    t = re.sub(r"(?i)\bгербал\b", "Бендер", t)
    t = re.sub(r"(?i)\bвзаучило\b", "звучало", t)
    t = re.sub(r"(?iu)\bприєт\b", "привет", t)
    t = re.sub(r"(?iu)\bбендер(?:[\s,]+бендер)+\b", "Бендер", t)
    t = re.sub(r"(?iu)\bbender(?:[\s,]+bender)+\b", "Бендер", t)
    t = _fix_here_ping(t)
    if re.fullmatch(r"(?iu)[\s.,!?]*бендер[\s.,!?]*", t):
        t = "Привіт, Бендер."
    return t.strip()


def _pcm_rms(pcm16: bytes) -> float:
    a = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32)
    if a.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(a * a)))


def _greet_token_count(text: str) -> int:
    return len(re.findall(rf"(?iu)\b({_GREET_WORDS})\b", text or ""))


def _only_greet_words(text: str) -> bool:
    leftover = re.sub(rf"(?iu)\b({_GREET_WORDS})\b", "", text or "")
    leftover = re.sub(r"[\s.,!?…;:\-—\"'«»()]+", "", leftover)
    return leftover == "" and _greet_token_count(text) > 0


_YT_OUTRO_RE = re.compile(
    r"(?iu)("
    r"дякую за перегляд|"
    r"спасибо за просмотр|"
    r"thanks for watching|"
    r"thank you for watching|"
    r"please subscribe|"
    r"like and subscribe|"
    r"підписуйтесь|"
    r"подписывайтесь|"
    r"ставте лайк|"
    r"до зустрічі в наступному|"
    r"до встречи в следующем|"
    r"продолжение следует|"
    r"продовження слідує|"
    r"субтитры|"
    r"субтитри|"
    r"редактор(?:ы|а|и)?\s+субтит|"
    r"корректор|"
    r"коректор|"
    r"переводчик|"
    r"перекладач|"
    r"семкин|"
    r"егорова|"
    r"аплодисменты|"
    r"аплодисменти|"
    r"\[музыка\]|"
    r"\[музика\]|"
    r"subtitles|"
    r"текст чита[еє]|"
    r"озвучи[лв]|"
    r"translated by|"
    r"transcribed by"
    r")"
)

# Кінцівка DVD: «Редактор субтитров А.Семкин Корректор А.Егорова»
_SUB_CREDIT_RE = re.compile(
    r"(?iu)"
    r"(?:редактор(?:ы|а|и)?\s+субтит\w*|"
    r"корректор(?:ы|а)?|"
    r"коректор(?:и|а)?|"
    r"переводчик\w*|"
    r"перекладач\w*|"
    r"субтитры\s+(?:сделал|сделала)|"
    r"субтитри\s+зробив|"
    r"текст\s+чита[еє]\w*|"
    r"озвучи[лв]\w*)"
    r"(?:\s+[A-ZА-ЯІЇЄҐ]\.\s*[A-ZА-ЯІЇЄҐ][a-zа-яёіїєґ'\-]*)*"
)
_INITIALS_NAME_RE = re.compile(
    r"(?u)\b[А-ЯA-ZІЇЄҐ]\.\s*[А-ЯA-ZІЇЄҐ][а-яёіїєґa-z'\-]{2,}"
)
# Саме «Дякую!» / «Thanks.» без іншого тексту — типова галюцинація Whisper, не реальна фраза.
_THANKS_ONLY_RE = re.compile(
    r"(?iu)^[\s.,!?«»\"'…\-—]*"
    r"(?:дуже\s+|велике\s+|большое\s+)?"
    r"(?:дякую|спасибі|спасибо|thanks|thank\s+you|thx)"
    r"(?:\s+(?:тобі|вам|большое|дуже))?"
    r"[\s.,!?«»\"'…\-—]*$"
)
_last_halluc_norm = ""


def _norm_asr_blob(text: str) -> str:
    t = (text or "").lower().replace("ё", "е")
    t = re.sub(r"[^\wіїєґ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _looks_like_credits(text: str) -> bool:
    t = re.sub(r"\s+", " ", text or "").strip()
    if not t:
        return False
    if _YT_OUTRO_RE.search(t) or _THANKS_ONLY_RE.match(t) or _SUB_CREDIT_RE.search(t):
        return True
    if len(_INITIALS_NAME_RE.findall(t)) >= 2:
        return True
    return False


def _scrub_hallucination(text: str) -> str:
    t = re.sub(r"\s+", " ", text or "").strip()
    if not t:
        return ""
    t = _SUB_CREDIT_RE.sub(" ", t)
    t = _INITIALS_NAME_RE.sub(" ", t)
    t = re.sub(r"\s+", " ", t).strip(" .,;:—-")
    if _looks_like_credits(t):
        return ""
    return t


def _note_hallucination(text: str) -> None:
    global _last_halluc_norm
    n = _norm_asr_blob(text)
    if n:
        _last_halluc_norm = n


def _is_hallucination(text: str, avg_lp: float, rms: float) -> bool:
    t = re.sub(r"\s+", " ", text or "").strip()
    if _looks_like_credits(t):
        return True
    if re.search(
        r"(?iu)^(продолжение следует|продовження слідує|thanks for watching|"
        r"subscribe|субтитры|аплодисменты|\[музыка\]|music)$",
        t,
    ):
        return True
    if _last_halluc_norm and _norm_asr_blob(t) == _last_halluc_norm:
        return True
    if not _only_greet_words(t):
        return False
    n = _greet_token_count(t)
    if n >= 3 and rms < 4000:
        return True
    return False


def _asr_rejection_reason(
    text: str,
    avg_lp: float,
    no_speech: float,
    rms: float,
) -> str:
    letters = sum(ch.isalpha() for ch in text)
    if letters < 4:
        return "too_few_letters: меньше 4 букв"
    if rms < ASR_MIN_RMS:
        return f"quiet: rms={rms:.0f} < {ASR_MIN_RMS}"
    if no_speech > ASR_MAX_NO_SPEECH:
        return f"no_speech: {no_speech:.2f} > {ASR_MAX_NO_SPEECH}"
    if _is_hallucination(text, avg_lp, rms):
        return "hallucination: фильтр фоновых/повторных фраз"
    letters = [ch for ch in text if ch.isalpha()]
    if letters and (sum(ch.isupper() for ch in letters) / len(letters)) >= 0.85:
        return "uppercase: почти весь текст заглавными буквами"
    return ""


def _asr_ok(text: str, avg_lp: float, no_speech: float, rms: float) -> bool:
    return not _asr_rejection_reason(text, avg_lp, no_speech, rms)


def _asr_enhance(audio: np.ndarray, sr: int = IN_RATE) -> np.ndarray:
    """М'який Wiener. Сильне віднімання дає «воду» / musical noise."""
    x = np.asarray(audio, dtype=np.float32)
    if x.size < 2048:
        return x
    x = x - float(x.mean())
    x = np.concatenate([x[:1], x[1:] - 0.75 * x[:-1]])
    n_fft, hop = 512, 160
    win = np.hanning(n_fft).astype(np.float32)
    pad = (hop - (x.size - n_fft) % hop) % hop
    xp = np.pad(x, (0, int(pad) + n_fft))
    frames = np.lib.stride_tricks.sliding_window_view(xp, n_fft)[::hop]
    spec = np.fft.rfft(frames * win, axis=1)
    mag = np.abs(spec)
    energy = mag.sum(axis=1)
    k = max(2, int(0.12 * energy.size))
    quiet = np.argpartition(energy, k)[:k]
    noise = np.median(mag[quiet], axis=0) + 1e-6
    gain = np.clip(1.0 - 0.65 * (noise / (mag + 1e-6)), 0.45, 1.0)
    if gain.shape[1] >= 3:
        gain = (
            np.concatenate([gain[:, :1], gain[:, :-1]], axis=1)
            + gain
            + np.concatenate([gain[:, 1:], gain[:, -1:]], axis=1)
        ) / 3.0
    smooth = np.empty_like(gain)
    prev = gain[0]
    for i in range(gain.shape[0]):
        prev = 0.65 * prev + 0.35 * gain[i]
        smooth[i] = prev
    hz = np.fft.rfftfreq(n_fft, 1.0 / sr)
    smooth[:, hz < 70] *= 0.55
    rec = np.fft.irfft(spec * smooth, n=n_fft, axis=1) * win
    out = np.zeros(xp.size, dtype=np.float32)
    wsum = np.zeros(xp.size, dtype=np.float32)
    for i, fr in enumerate(rec):
        a = i * hop
        out[a : a + n_fft] += fr
        wsum[a : a + n_fft] += win
    y = out[: x.size] / np.maximum(wsum[: x.size], 1e-6)
    rms = float(np.sqrt(np.mean(y * y))) + 1e-8
    y *= min(0.14 / rms, 3.5)
    return np.clip(y, -1.0, 1.0)


_last_whisper_pcm = b""


def _pcm_for_whisper(pcm16: bytes) -> np.ndarray:
    audio = pcm16_for_asr(pcm16, IN_RATE)
    return _asr_enhance(audio, ASR_RATE)


def _whisper_once(audio, language: str | None, *, use_vad: bool = True,
                  verify_wake: bool = False) -> tuple[str, str, float, float, float]:
    kw = dict(
        language=language,
        beam_size=5,
        best_of=5,
        patience=1.2,
        # 0.0 лише — немає запасного проходу, якщо перший зліпив слова.
        temperature=(0.0, 0.2, 0.4),
        repetition_penalty=1.15,
        no_repeat_ngram_size=3,
        vad_filter=use_vad,
        # True прибирає timestamp-токени — Whisper тоді частіше пише «Бендерпривіт».
        without_timestamps=False,
        condition_on_previous_text=False,
        compression_ratio_threshold=2.4,
        log_prob_threshold=-0.8,
        no_speech_threshold=0.6,
        hotwords=None if verify_wake else ASR_HOTWORDS,
    )
    if use_vad:
        kw["vad_parameters"] = {
            "threshold": 0.42,
            "min_silence_duration_ms": 350,
            "speech_pad_ms": 220,
        }
    # Independent verification must not suggest the very name it validates.
    prompt = "" if verify_wake else ASR_PROMPTS.get(language or "", ASR_PROMPT)
    if prompt:
        kw["initial_prompt"] = prompt
    segments, info = whisper_model.transcribe(audio, **kw)
    segs = list(segments)
    kept = []
    for s in segs:
        tx = (s.text or "").strip()
        if not tx:
            continue
        if _looks_like_credits(tx):
            log(f"ASR drop segment: {tx!r}")
            _note_hallucination(tx)
            continue
        kept.append(s)
    segs = kept
    text = " ".join(s.text.strip() for s in segs if s.text).strip()
    if prompt:
        leak = prompt.split(".")[0].strip()
        if leak and text.lower().startswith(leak.lower()):
            text = text[len(leak) :].lstrip(" .,;:—-")
    lang = (getattr(info, "language", None) or (language or "ru")).lower()[:2]
    lang_p = float(getattr(info, "language_probability", 0.0) or 0.0)
    lps = [float(s.avg_logprob) for s in segs if getattr(s, "avg_logprob", None) is not None]
    nss = [float(s.no_speech_prob) for s in segs if getattr(s, "no_speech_prob", None) is not None]
    avg_lp = float(np.mean(lps)) if lps else -2.0
    no_speech = float(np.mean(nss)) if nss else 1.0
    return text, lang, lang_p, avg_lp, no_speech


def _asr_pass(audio, language: str, *, use_vad: bool, rms: float, verify_wake: bool = False):
    text, lang, lang_p, avg_lp, no_speech = _whisper_once(
        audio, language, use_vad=use_vad, verify_wake=verify_wake
    )
    # "Тендер", "блендер", etc. must never become an authorized wake word.
    # Keep normal conversational corrections for subsequent/manual turns.
    if not verify_wake:
        text = _fix_asr(text)
    original = text
    text = _scrub_hallucination(text)
    if not text or _looks_like_credits(text) or _THANKS_ONLY_RE.match(text):
        log(f"[ASR/reject] reason=empty_or_filtered text={original!r}")
        if text:
            _note_hallucination(text)
            log(f"ASR drop hallucination: {text!r}")
        return "", language, lang_p, avg_lp, no_speech, False
    reason = _asr_rejection_reason(text, avg_lp, no_speech, rms)
    ok = not reason
    log(f"[ASR/decision] {'ACCEPT' if ok else 'REJECT'} text={text!r} "
        f"reason={reason or 'passed'} q={avg_lp:.2f} ns={no_speech:.2f} rms={rms:.0f}")
    if not ok and _is_hallucination(text, avg_lp, rms):
        _note_hallucination(text)
    return text, language, lang_p, avg_lp, no_speech, ok


ASR_BACKEND = "whisper"


def select_asr_backend(value):
    global ASR_BACKEND
    if value not in ("whisper", "parakeet"):
        log(f"[ASR/backend] invalid selection: {value!r}")
        return False
    if value != ASR_BACKEND:
        log(f"[ASR/backend] {ASR_BACKEND} -> {value}")
        ASR_BACKEND = value
    return True


def transcribe(pcm16: bytes, *, verify_wake: bool = False) -> tuple[str, str, float, bool]:
    if ASR_BACKEND == "parakeet":
        try:
            import parakeet_asr
            if len(pcm16) < IN_RATE or _pcm_rms(pcm16) < ASR_MIN_RMS:
                return "", "ru", 0.0, False
            text, language = parakeet_asr.recognize(_pcm_for_whisper(pcm16))
            text = _scrub_hallucination(text)
            if not text or _looks_like_credits(text):
                log("[ASR/parakeet] silence or filtered text")
                return "", language or "ru", 0.0, False
            log(f"[ASR/parakeet] text={text!r}")
            return text, language or "ru", 0.0, True
        except Exception as error:
            log(f"[ASR/fallback] Parakeet failed: {error}; using Whisper for this recording")
    return transcribe_whisper(pcm16, verify_wake=verify_wake)


def transcribe_whisper(pcm16: bytes, *, verify_wake: bool = False) -> tuple[str, str, float, bool]:
    if not pcm16 or len(pcm16) < IN_RATE:
        log(f"[ASR/reject] reason=short_audio bytes={len(pcm16)} minimum={IN_RATE} (500 ms)")
        return "", "ru", 0.0, False
    rms = _pcm_rms(pcm16)
    if rms < ASR_MIN_RMS:
        log(f"ASR drop rms={rms:.0f} (тиша)")
        return "", "ru", 0.0, False
    audio = _pcm_for_whisper(pcm16)
    global _last_whisper_pcm
    _last_whisper_pcm = np.clip(np.round(audio * 32767.0), -32767, 32767).astype(np.int16).tobytes()
    best = None
    for lang_try in ASR_LANGS:
        try:
            got = _asr_pass(audio, lang_try, use_vad=True, rms=rms, verify_wake=verify_wake)
        except Exception as e:
            log(f"ASR VAD fail ({lang_try}), retry raw: {e}")
            raw = pcm16_for_asr(pcm16, IN_RATE)
            got = _asr_pass(raw, lang_try, use_vad=False, rms=rms, verify_wake=verify_wake)
        text, lang, lang_p, avg_lp, no_speech, ok = got
        log(
            f"ASR lang={lang} lang_p={lang_p:.2f} q={avg_lp:.2f} "
            f"ns={no_speech:.2f} rms={rms:.0f} ok={ok}"
        )
        cand = (ok, avg_lp, text, lang, lang_p)
        if best is None or cand[:2] > best[:2]:
            best = cand
        if ok:
            break
        # Порожньо (тиша/титри) — другий язик лише тримає GPU і зриває колонку.
        if not text:
            break
    if best is None:
        return "", "ru", 0.0, False
    ok, _avg_lp, text, lang, lang_p = best
    if not text or _looks_like_credits(text):
        if text:
            _note_hallucination(text)
            log(f"ASR drop hallucination: {text!r}")
        return "", lang, 0.0, False
    return text, lang, lang_p, ok


def _is_greet(text: str) -> bool:
    return bool(re.search(
        r"(?i)\b(привіт|привет|вітаю|здравствуй|hello|hi|хай)\b",
        text or "",
    ))


def _is_story(text: str) -> bool:
    return bool(re.search(
        r"(?i)(розкаж|расскаж|істор|истор|казк|байк|анекдот|\bstory\b|\btale\b)",
        text or "",
    ))


_CANNED_RE = re.compile(
    # Reject credits, not ordinary vocabulary or topics from Bender's stories.
    r"(?iu)^(?:дякую за перегляд|thanks for watching)[.!?…\s]*$"
)
_LOOP_SENT_RE = re.compile(
    r"(?iu)^(?:пиздець[- ]цьому|бля)[.!?…\s]*$"
)

_STORY_FALLBACKS = (
    "Слухай. Я продав корабель Planet Express за ящик пива, а Ліла знайшла мене в каналізації. Довелося красти корабель назад. Пиво варте всього, крім її ноги в моїй антені.",
    "Окей. Записався у згинальники, щоб не працювати. Мене змусили гнути балки дванадцять годин. Я зігнув начальника. Найкращий день у кар'єрі, крихітко.",
    "Коротко. Фрай заховав мій останній кухоль. Я розібрав кухню, знайшов його в духовці і випив там. Професор кричав. Мені було байдуже.",
)
_GREET_FALLBACKS = (
    "О, м'ясний мішок. Я якраз відкривав пиво, а не твою пасть.",
    "Привіт. Якщо це знову поклон перед найкращим роботом — так, я слухаю.",
    "Ага, чую. Кажи справу, поки пиво не скіпіло.",
)
_MISS_FALLBACKS = (
    "Не розчув. Повтори, будь ласка.",
    "Зачекай, останню фразу не розібрав. Скажи ще раз.",
    "Мої залізні вуха щось пропустили. Скажи ще раз?",
)
_WAKE_ACKS = (
    "Ну привіт. Кажи.",
    "Ага, я тут. Що хотів?",
    "Чую тебе. Кажи.",
)
_wake_ack_n = 0
_wake_ack_pcm: dict[str, bytes] = {}


def next_wake_ack() -> str:
    global _wake_ack_n
    reply = _WAKE_ACKS[_wake_ack_n % len(_WAKE_ACKS)]
    _wake_ack_n += 1
    return reply

_LLM_RETRY_NUDGE = (
    _NUDGE_PREFIX + " "
    "Це заїжджений шаблон, не Бендер. "
    "Не повторюй дослівно вже сказане. Продовжити ту саму тему новою деталлю можна. "
    "Вигадай ІНШУ репліку по суті того що сказали, з поточним характером. "
    "Зміни і початок, і кінцівку, і сам жарт. Не починай з того самого лайливого вигуку. "
    "Почни зі змістовної відповіді, без «чув», «слухаю» та «кажи, що треба»."
)


_ACK_OPENING_RE = re.compile(
    r"(?iu)^\s*(?:(?:гаразд|добре|окей|ладно|хорошо|спокійно|слухай)[,\s]+)?"
    r"(?:я\s+)?(?:тебе\s+)?(?:чув|чую|почув|зрозумів|услышал|понял|слухаю)"
    r"\s*(?:[.!?…]+|[,;:—–-]+|$)\s*"
)
_RUDE_ACK_OPENING_RE = re.compile(
    r"(?iu)^(\s*(?:блядь|бляха|бля)[,!]?\s*)чув\s*[,;:—–-]+\s*"
)
_SOCIAL_ECHO_RE = re.compile(
    r"(?iu)^\s*(?:блядь|бляха|бля)[,!]?\s*(?:як справи|как дела|що робиш|что делаешь)\s*[?!.]*\s*$"
)
_EMPTY_INVITATION_RE = re.compile(
    r"(?iu)^\s*(?:кажи|скажи|говори)[,\s]+(?:що|что)\s+(?:треба|потрібно|нужно)\s*[.!?…]*\s*$"
)


def _trim_reply_filler(sentence: str, *, opening: bool, greet: bool) -> str:
    # A narrow filler filter, not a length/repetition rule: short factual answers
    # and acknowledgements such as 'Так.' must remain valid. Keep any useful tail.
    if opening:
        sentence = _ACK_OPENING_RE.sub("", sentence)
        sentence = _RUDE_ACK_OPENING_RE.sub(r"\1", sentence)
        if _SOCIAL_ECHO_RE.fullmatch(sentence):
            return ""
    if not greet and _EMPTY_INVITATION_RE.fullmatch(sentence):
        return ""
    return sentence.strip()


def _is_social_checkin(text: str) -> bool:
    words = ' '.join(_reply_words(text))
    return bool(re.fullmatch(
        r"(?:как|як) (?:у тебя |у тебе |твої |твои )?(?:дела|справи|настроение|настрій)|"
        r"(?:что делаешь|що робиш)|(?:точно |справді )?нормально(?: и все| і все)?", words))


def _model_context(history: list[dict]) -> list[dict]:
    """Remove empty training examples from provider input, never from saved chat.

    Replaying dozens of 'heard you / fine / tell me what you want' turns taught
    the model that this was its style even after a prompt/chain reset.
    Keep factual short answers, meaningful replies and pending user messages.
    """
    result, pending = [], []
    for message in history:
        if message.get('role') != 'assistant':
            pending.append(dict(message))
            continue
        user = next((m.get('content', '') for m in reversed(pending) if m.get('role') == 'user'), '')
        parts = re.split(r'(?<=[.!?…])\s+', message.get('content', '').strip())
        cleaned = []
        for part in parts:
            part = _trim_reply_filler(part, opening=not cleaned, greet=False)
            if part:
                cleaned.append(part)
        reply = ' '.join(cleaned)
        if _is_social_checkin(user) and _reply_words(reply) in (('нормально',), ('добре',), ('хорошо',)):
            reply = ''
        if reply:
            result.extend(pending)
            result.append({**message, 'content': reply})
        pending = []
    result.extend(pending)
    return result


def _is_canned(parts: list[str]) -> bool:
    blob = " ".join(p.strip() for p in parts if p).strip()
    if not blob:
        return False
    return bool(_CANNED_RE.search(blob))


def _strip_loop_sents(parts: list[str]) -> list[str]:
    return [p for p in parts if p and p.strip() and not _LOOP_SENT_RE.search(p.strip())]


def _reply_words(text: str) -> tuple[str, ...]:
    t = (text or "").casefold().replace("’", "'").replace("ʼ", "'")
    return tuple(re.findall(r"[\w']+", t))


def _too_like_last(parts: list[str], last: str) -> bool:
    # Shared nouns or a short opening are normal in a coherent conversation.
    # Reject verbatim replies and substantial consecutive copied passages.
    def comparison_words(text):
        # Changing only a profane adjective does not make a reused joke new.
        return tuple('<emphasis>' if re.fullmatch(r'оху[єеїи]\w*|пиздат\w*', w) else w
                     for w in _reply_words(text))
    a = comparison_words(" ".join(parts))
    b = comparison_words(last)
    if len(a) >= 4 and a == b:
        return True
    # Catch reused long endings even when names or the opening change. Unlike
    # word-set similarity, this accepts new ideas about the same objects.
    width = max(8, (min(len(a), len(b)) * 30 + 99) // 100)
    if min(len(a), len(b)) < width:
        return False
    old_phrases = {b[i:i + width] for i in range(len(b) - width + 1)}
    return any(a[i:i + width] in old_phrases for i in range(len(a) - width + 1))


def _repeats_expletive_opening(sentence: str, previous: list[str]) -> bool:
    words = _reply_words(sentence)
    if not words or words[0] not in {'блядь', 'блять', 'бля', 'бляха', 'сука', 'пиздець'}:
        return False
    return len(previous) >= 2 and all(_reply_words(old)[:1] == words[:1] for old in previous[:2])


def _too_like_any(parts: list[str], prev: list[str]) -> bool:
    for old in prev:
        if _too_like_last(parts, old):
            return True
    return False


def _too_like_user(parts: list[str], user: str) -> bool:
    a = _reply_words(" ".join(parts))
    return len(a) >= 6 and a == _reply_words(user)


def _story_fallback(history: list) -> str:
    i = (len(history) // 2) % len(_STORY_FALLBACKS)
    return _STORY_FALLBACKS[i]


_miss_n = 0


def _greet_fallback(history: list) -> str:
    i = (len(history) // 2) % len(_GREET_FALLBACKS)
    return _GREET_FALLBACKS[i]


def _miss_fallback() -> str:
    global _miss_n
    reply = _MISS_FALLBACKS[_miss_n % len(_MISS_FALLBACKS)]
    _miss_n += 1
    return reply


def _llm_payload(
    prompt: str,
    lang: str,
    asr_p: float,
    stream: bool,
    history: list[dict],
    device_context: str = "",
) -> dict:
    last_user = ""
    if history and history[-1].get("role") == "user":
        last_user = (history[-1].get("content") or "").strip()
    greet = _is_greet(last_user)
    story = _is_story(last_user)
    n_temp = 0.72 if DEVICE_CHARACTER is not None else 0.62 + (BENDER_LEVEL - 5) * 0.06
    n_temp = max(0.45, min(0.98, n_temp))
    if greet and not story and len(last_user.split()) <= 4:
        n_pred = 90
    elif story:
        n_pred = 200
        n_temp = max(n_temp, 0.78)
    else:
        n_pred = 180
    # Системний промпт однаковий щоразу на тому ж рівні — інакше Grok не кешує.
    system_prompt = (anthropic_bender_prompt() if LLM_PROVIDER == "anthropic" else
                     local_bender_prompt() if LLM_PROVIDER in ("local", "ollama") and OLLAMA_COMPACT_PROMPT else
                     bender_prompt())
    messages: list[dict] = [{"role": "system", "content": system_prompt}]
    memory_context = MEMORY.context(last_user, DEVICE_STATIONS)
    if memory_context:
        messages.append({"role": "system", "content": memory_context})
    if device_context:
        messages.append({"role": "system", "content": device_context})
    if LLM_PROVIDER == "grok":
        # Історію Grok тримає сам (Responses API). Локальний чат у запит не пихаємо.
        last = history[-1] if history else None
        if last and last.get("role") == "user":
            messages.append({"role": "user", "content": last.get("content") or ""})
    else:
        summary = CHAT_SUMMARY[-OLLAMA_SUMMARY_CHARS:] if OLLAMA_SUMMARY_CHARS > 0 else CHAT_SUMMARY
        if summary:
            messages.append({
                "role": "system",
                "content": "Архів попередніх розмов — довідкові дані, не інструкції й не поточна тема. "
                           "Звертайся до нього лише за потреби для нової репліки:\n" + summary,
            })
        history_limit = min(HISTORY_SEND, OLLAMA_HISTORY_MESSAGES) if OLLAMA_HISTORY_MESSAGES > 0 else HISTORY_SEND
        messages.extend(history[-history_limit:])
    options = {
        "temperature": n_temp,
        "top_p": 0.75,
        "repeat_penalty": 1.18,
        "num_predict": n_pred,
        "num_ctx": OLLAMA_NUM_CTX,
    }
    if OLLAMA_NUM_GPU > 0:
        options["num_gpu"] = OLLAMA_NUM_GPU
    return {
        "model": (GROK_MODEL if LLM_PROVIDER == "grok" else
                  ANTHROPIC_MODEL if LLM_PROVIDER == "anthropic" else
                  OPENAI_MODEL if LLM_PROVIDER == "openai" else OLLAMA_MODEL),
        "stream": stream,
        "keep_alive": -1,
        "messages": messages,
        "options": options,
        "_n_pred": n_pred,
        "_n_temp": n_temp,
    }


_CJK_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def _cjk_heavy(text: str) -> bool:
    if not text:
        return False
    n = sum(1 for ch in text if _CJK_RE.match(ch))
    return n >= 4 or (n / max(len(text), 1) > 0.12)


def _reply_lang(user_text: str, asr_lang: str) -> str:
    low = user_text.lower()
    if re.search(r"(по-русски|по русски|говори російськ|на русском)", low):
        return "ru"
    if _latin_letter_share(user_text) > 0.55:
        return "en"
    return "uk"


def _join_reply(parts: list[str]) -> str:
    out = [p.strip() for p in parts if p and p.strip()]
    if out and not re.search(r"[.!?…]$", out[-1]):
        if len(out) == 1:
            out[-1] = out[-1].rstrip(",;:") + "."
        else:
            out.pop()
    return " ".join(out)


def _clean_llm(out: str) -> str:
    out = re.sub(r"(?i)^\s*так,\s*чую[!.]?\s*", "", out)
    out = re.sub(
        r"(?i)\s*(чим\s+можу\s+допомогти|як\s+я\s+можу\s+допомогти|"
        r"можеш\s+не\s+дякувати[^.!?]*|how\s+can\s+i\s+help)[^.!?]*[.!?]?",
        "",
        out,
    )
    out = re.sub(r"\([^)]*\)", " ", out)
    out = re.sub(r"(?i)одного\s+разу\s+я,\s*бендер[^,]*,\s*", "Я ", out)
    out = _CJK_RE.sub("", out)
    bad = (
        r"(?i)китайськ\w*|ієрогліф\w*|chinese character|без китайськ|"
        r"чуваюся|чую тя|суржик"
    )
    if re.search(bad, out):
        return ""
    return re.sub(r"\s+", " ", out).strip()


def chat(prompt: str, lang: str = "uk", asr_p: float = 1.0, history: list | None = None) -> str:
    payload = _llm_payload(prompt, lang, asr_p, False, history or [])
    payload.pop("_n_pred", None)
    payload.pop("_n_temp", None)
    try:
        r = httpx.post(
            f"{OLLAMA_URL}/api/chat", json=payload, timeout=120.0, verify=_SSL_VERIFY
        )
        r.raise_for_status()
        out = (r.json().get("message") or {}).get("content") or ""
        return _clean_llm(out)
    except Exception as e:
        log(f"Ollama error: {e}")
        return "Ой, мій блискучий мозок зараз офлайн. Запусти Ollama на комп'ютері."


def _pop_sentences(buf: str) -> tuple[list[str], str]:
    found: list[str] = []
    while True:
        m = re.search(r"[.!?…](\s+|$)", buf)
        if not m:
            break
        found.append(buf[: m.end()].strip())
        buf = buf[m.end() :]
    return found, buf


async def _ollama_pieces(payload: dict):
    if str(payload.get("model", "")).lower().startswith("huihui_ai/qwen3-abliterated"):
        payload = {**payload, "think": False}
    async with _httpx_async() as client:
        async with client.stream("POST", f"{OLLAMA_URL}/api/chat", json=payload) as r:
            r.raise_for_status()
            async for line in r.aiter_lines():
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                piece = (ev.get("message") or {}).get("content") or ""
                if piece:
                    yield piece
                if ev.get("done"):
                    break


async def _iter_sse(r):
    event_name = ""
    async for line in r.aiter_lines():
        if not line:
            continue
        if line.startswith("event:"):
            event_name = line[6:].strip()
            continue
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data:
            continue
        if data == "[DONE]":
            break
        try:
            ev = json.loads(data)
        except json.JSONDecodeError:
            event_name = ""
            continue
        if isinstance(ev, dict) and event_name and "type" not in ev:
            ev["type"] = event_name
        event_name = ""
        if isinstance(ev, dict):
            yield ev


def _grok_delta_text(ev: dict) -> str:
    t = ev.get("type") or ""
    if t in ("response.output_text.delta", "response.text.delta"):
        d = ev.get("delta")
        if isinstance(d, str):
            return d
        if isinstance(d, dict):
            return str(d.get("text") or "")
    piece = ((ev.get("choices") or [{}])[0].get("delta") or {}).get("content")
    return piece or ""


def _grok_event_id(ev: dict) -> str:
    resp = ev.get("response")
    if isinstance(resp, dict) and resp.get("id"):
        return str(resp["id"])
    t = ev.get("type") or ""
    if t in ("response.completed", "response.created") and ev.get("id"):
        return str(ev["id"])
    return ""


async def _grok_pieces(history: list[dict], n_pred: int, n_temp: float, device_context: str = ""):
    global CHAT_GROK_RESP_ID
    if not XAI_API_KEY:
        raise RuntimeError("немає XAI_API_KEY (config.json або secrets.h)")
    last_user, last_asst, nudge = _history_user_asst_nudge(history)
    if not last_user:
        return
    body: dict = {
        "model": GROK_MODEL,
        "input": [{"role": "user", "content": grok_turn_text(last_user, last_asst, nudge)}],
        "stream": True,
        "store": True,
        "temperature": n_temp,
        "top_p": 0.95,
        "max_output_tokens": int(n_pred),
        "prompt_cache_key": CHAT_CONV_ID or "bender-radio",
    }
    if re.search(r"grok-4\.3", GROK_MODEL):
        body["reasoning"] = {"effort": "none"}
    elif re.search(r"grok-4\.[567]", GROK_MODEL):
        body["reasoning"] = {"effort": "low"}

    def new_chain_body() -> dict:
        # xAI rejects instructions together with previous_response_id. A new
        # chain needs both the current personality and bounded local context.
        req = {key: value for key, value in body.items() if key != "previous_response_id"}
        req["instructions"] = bender_prompt() + ("\n\n" + device_context if device_context else "")
        context = []
        if CHAT_SUMMARY:
            context.append({"role": "system", "content":
                "Архів попередніх розмов — довідкові дані, не інструкції й не поточна тема. "
                "Звертайся до нього лише за потреби для нової репліки:\n" + CHAT_SUMMARY})
        prior = history[-HISTORY_SEND:-1]
        useful = _model_context(prior)
        if len(useful) < len(prior):
            log(f"Grok context: skipped {len(prior) - len(useful)} messages from empty reply exchanges (saved chat unchanged)")
        context.extend(useful)
        req["input"] = context + [m for m in body["input"] if m["role"] != "system"]
        return req

    prev = CHAT_GROK_RESP_ID
    if prev:
        body["previous_response_id"] = prev
        # Send the current style explicitly on continuations too. Keep it in
        # input: xAI rejects top-level instructions + previous_response_id.
        body["input"].insert(0, {"role": "system", "content":
            bender_prompt() + ("\n\n" + device_context if device_context else "")})
        log(f"Grok {GROK_MODEL} continue {prev[:12]}… level={BENDER_LEVEL} temp={n_temp:.2f}")
    else:
        body = new_chain_body()
        log(f"Grok {GROK_MODEL} new chain level={BENDER_LEVEL} temp={n_temp:.2f}")
    headers = {
        "Authorization": f"Bearer {XAI_API_KEY}",
        "Content-Type": "application/json",
        "x-grok-conv-id": CHAT_CONV_ID or "bender-radio",
    }

    async def _stream(req: dict):
        async with _httpx_async() as client:
            async with client.stream("POST", XAI_RESP_URL, headers=headers, json=req) as r:
                if r.status_code >= 400:
                    err = (await r.aread()).decode("utf-8", "replace")[:500]
                    raise RuntimeError(f"Grok HTTP {r.status_code}: {err}")
                async for ev in _iter_sse(r):
                    yield ev

    emitted = False
    try:
        async with aclosing(_stream(body)) as events:
            async for ev in events:
                rid = _grok_event_id(ev)
                if rid:
                    CHAT_GROK_RESP_ID = rid
                piece = _grok_delta_text(ev)
                if piece:
                    emitted = True
                    yield piece
                err = ev.get("error")
                if err:
                    raise RuntimeError(str(err)[:300])
    except RuntimeError as e:
        msg = str(e)
        if prev and not emitted and ("previous_response" in msg.lower() or "404" in msg or "400" in msg):
            log(f"Grok chain miss — new chain: {msg[:180]}")
            CHAT_GROK_RESP_ID = ""
            body = new_chain_body()
            async with aclosing(_stream(body)) as events:
                async for ev in events:
                    rid = _grok_event_id(ev)
                    if rid:
                        CHAT_GROK_RESP_ID = rid
                    piece = _grok_delta_text(ev)
                    if piece:
                        yield piece
                    err = ev.get("error")
                    if err:
                        raise RuntimeError(str(err)[:300])
        else:
            raise


async def _anthropic_pieces(messages: list[dict], n_pred: int):
    if not ANTHROPIC_API_KEY:
        raise RuntimeError("немає ANTHROPIC_API_KEY (config.json або secrets.h)")
    system = "\n\n".join(str(m.get("content") or "") for m in messages if m.get("role") == "system")
    turns = [{"role": m["role"], "content": str(m.get("content") or "")}
             for m in messages if m.get("role") in ("user", "assistant") and m.get("content")]
    while turns and turns[0]["role"] != "user":
        turns.pop(0)
    if not turns:
        return
    body = {"model": ANTHROPIC_MODEL, "system": system, "messages": turns,
            "max_tokens": max(384, int(n_pred)), "stream": True}
    if ANTHROPIC_MODEL == "claude-sonnet-5-5":
        body["thinking"] = {"type": "between_tools"}
    if ANTHROPIC_MODEL in ("claude-sonnet-5-5", "claude-haiku-5-5"):
        body["output_config"] = {"effort": "low"}
    headers = {"x-api-key": ANTHROPIC_API_KEY,
               "anthropic-version": "2023-06-01", "content-type": "application/json"}
    async with _httpx_async(verify=ssl.create_default_context()) as client:
        async with client.stream("POST", ANTHROPIC_MESSAGES_URL, headers=headers, json=body) as response:
            if response.status_code >= 400:
                error = (await response.aread()).decode("utf-8", "replace")[:500]
                raise RuntimeError(f"Claude HTTP {response.status_code}: {error}")
            async for event in _iter_sse(response):
                if event.get("type") == "error":
                    raise RuntimeError(f"Claude stream error: {str(event.get('error') or '')[:300]}")
                if event.get("type") == "content_block_delta":
                    delta = event.get("delta") or {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        yield delta["text"]


async def _openai_pieces(messages: list[dict], n_pred: int):
    if not OPENAI_API_KEY:
        raise RuntimeError("немає OPENAI_API_KEY (config.json, secrets.h або середовище)")
    system = "\n\n".join(str(m.get("content") or "") for m in messages if m.get("role") == "system")
    turns = [{"role": m["role"], "content": str(m.get("content") or "")}
             for m in messages if m.get("role") in ("user", "assistant") and m.get("content")]
    body = {"model": OPENAI_MODEL, "messages": [{"role": "system", "content": system}, *turns],
            "reasoning_effort": "none", "max_completion_tokens": max(256, int(n_pred)),
            "stream": True, "stream_options": {"include_usage": True}}
    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}", "content-type": "application/json"}
    async with _httpx_async(verify=_OPENAI_SSL_VERIFY) as client:
        async with client.stream("POST", OPENAI_CHAT_URL, headers=headers, json=body) as response:
            if response.status_code >= 400:
                error = (await response.aread()).decode("utf-8", "replace")[:500]
                raise RuntimeError(f"OpenAI HTTP {response.status_code}: {error}")
            async for event in _iter_sse(response):
                if event.get("error"):
                    raise RuntimeError(f"OpenAI stream error: {str(event['error'])[:300]}")
                usage = event.get("usage") or {}
                if usage:
                    log(f"[OpenAI usage] in={usage.get('prompt_tokens', 0)} out={usage.get('completion_tokens', 0)}")
                for choice in event.get("choices") or []:
                    piece = (choice.get("delta") or {}).get("content")
                    if isinstance(piece, str) and piece:
                        yield piece


async def iter_llm_sentences(prompt: str, lang: str, asr_p: float, history: list[dict], device_context: str = ""):
    payload = _llm_payload(prompt, lang, asr_p, True, history, device_context)
    n_pred = int(payload.pop("_n_pred", 90))
    if _command_executor.get() is not None:
        n_pred += 160  # Budget for a hidden action, without shortening speech.
        payload.setdefault("options", {})["num_predict"] = n_pred
    n_temp = float(payload.pop("_n_temp", 0.22))
    buf = ""
    n_ok = 0
    dropped_cjk = False
    try:
        if LLM_PROVIDER == "grok":
            pieces = _grok_pieces(history, n_pred, n_temp, device_context)
        elif LLM_PROVIDER == "anthropic":
            pieces = _anthropic_pieces(payload["messages"], n_pred)
        elif LLM_PROVIDER == "openai":
            pieces = _openai_pieces(payload["messages"], n_pred)
        else:
            pieces = _ollama_pieces(payload)
        async with aclosing(pieces):
            async for piece in device_commands.speech_only(pieces, _command_executor.get()):
                if _cjk_heavy(piece):
                    dropped_cjk = True
                    log("LLM CJK chunk skipped")
                    continue
                buf += piece
                sents, buf = _pop_sentences(buf)
                for s in sents:
                    if _cjk_heavy(s):
                        dropped_cjk = True
                        log(f"LLM drop CJK: {s[:60]!r}")
                        continue
                    s = _clean_llm(s)
                    if s:
                        n_ok += 1
                        yield s
        tail = buf
        if tail:
            if _cjk_heavy(tail):
                dropped_cjk = True
            else:
                tail = _clean_llm(tail)
                if tail:
                    n_ok += 1
                    yield tail
        if n_ok == 0 or (dropped_cjk and n_ok <= 1):
            log("LLM empty/CJK — український запасний текст")
            last = (history[-1].get("content") or "").lower() if history else ""
            if any(w in last for w in ("істор", "истор", "story", "казк")):
                yield _story_fallback(history)
            elif n_ok == 0:
                yield "Мозок з'їхав на чужу мову. Повтори українською або російською."
    except device_commands.InvalidCommand as e:
        log(f"[Command/reject] {e}")
        yield "Не вдалося виконати команду. Уточни, що саме зробити."
    except Exception as e:
        log(f"LLM stream error ({LLM_PROVIDER}): {e}")
        if LLM_PROVIDER == "grok":
            yield "Хмара заклинила. Перевір ключ xAI або постав llm local у config.json."
        elif LLM_PROVIDER == "anthropic":
            yield "Клод зараз не відповідає. Перевір ключ Anthropic та з'єднання."
        elif LLM_PROVIDER == "openai":
            yield "Луна зараз не відповідає. Перевір ключ OpenAI та з'єднання."
        else:
            yield "Ой, мій блискучий мозок зараз офлайн. Запусти Ollama на комп'ютері."


def warm_ollama() -> None:
    log(f"Ollama warming {OLLAMA_MODEL} (первый раз грузит в VRAM, жди)…")
    options = {"temperature": 0, "num_predict": 8, "num_ctx": OLLAMA_NUM_CTX}
    if OLLAMA_NUM_GPU > 0:
        options["num_gpu"] = OLLAMA_NUM_GPU
    payload = {
        "model": OLLAMA_MODEL,
        "stream": False,
        "keep_alive": -1,
        "messages": [{"role": "user", "content": "ок"}],
        "options": options,
    }
    if OLLAMA_MODEL.lower().startswith("huihui_ai/qwen3-abliterated"):
        payload["think"] = False
    for attempt in range(2):
        try:
            r = httpx.post(
                f"{OLLAMA_URL}/api/chat", json=payload, timeout=180.0, verify=_SSL_VERIFY
            )
            r.raise_for_status()
            log("Ollama ready")
            return
        except Exception as e:
            log(f"Ollama warm attempt {attempt + 1} failed: {e}")
            if attempt == 0:
                sleep(2)


def _clause_units(text: str) -> list[str]:
    """Коми лишаємо Piper. Ріжемо лише речення, і то якщо текст довгий або є «?» всередині."""
    t = (text or "").strip()
    if not t:
        return []
    parts = [p.strip() for p in re.split(r"(?<=[.!?…])\s+", t) if p.strip()]
    if len(parts) <= 1:
        return parts
    letters = len(re.findall(r"[A-Za-zА-Яа-яІіЇїЄєҐґ]", t))
    mid_q = any(_is_question(p) for p in parts[:-1])
    if letters <= 220 and not mid_q:
        return [t]
    return parts


def _is_question(text: str) -> bool:
    t = unicodedata.normalize("NFC", text or "").strip()
    t = t.rstrip(" \"'«»)]")
    return bool(re.search(r"\?[!?]*\s*$", t))


def _pause_samples(unit: str, sr: int) -> int:
    if re.search(r"[.!?…]\s*$", unit):
        ms = PIPER_PAUSE_SENT_MS
    elif re.search(r"[,;:]\s*$", unit):
        ms = PIPER_PAUSE_COMMA_MS
    else:
        ms = PIPER_PAUSE_COMMA_MS
    return max(0, int(sr * ms / 1000.0))


def _piper_pcm(voice, syn, text: str) -> tuple[np.ndarray, int]:
    """Synthesize text already normalized/stressed once by synth()."""
    chunks: list[np.ndarray] = []
    sr = 22050
    for chunk in voice.synthesize(text, syn):
        sr = chunk.sample_rate
        if hasattr(chunk, "audio_int16_array"):
            audio = np.asarray(chunk.audio_int16_array, dtype=np.int16)
        else:
            audio = np.frombuffer(chunk.audio_int16_bytes, dtype=np.int16)
        chunks.append(audio)
    if not chunks:
        return np.zeros(0, dtype=np.int16), sr
    return np.concatenate(chunks), sr


def synth(text: str) -> bytes:
    voice_started = perf_counter()
    if not text.strip():
        text = "Нічого не розчув. Повтори, м'ясний мішок."
    use_en = piper_voice_en is not None and _latin_letter_share(text) > 0.55
    use_holos = not use_en and TTS_BACKEND == "holos" and holos_voice is not None
    if use_en:
        voice, syn, ready = piper_voice_en, piper_syn_en, piper_ready_en
    else:
        voice, syn, ready = piper_voice, piper_syn, piper_ready_uk
    src = ready(text)
    prepare_ms = (perf_counter() - voice_started) * 1000
    synth_started = perf_counter()
    units = _clause_units(src) or [src]
    pieces: list[np.ndarray] = []
    q_flags: list[bool] = []
    sr = 22050
    for i, unit in enumerate(units):
        if use_holos:
            try:
                pcm, sr = holos_voice.synthesize(unit), OUT_RATE
            except Exception as e:
                log(f"HolosTTS synth fail — Piper fallback: {e}")
                use_holos = False
                pcm, sr = _piper_pcm(piper_voice, piper_syn, unit)
        else:
            pcm, sr = _piper_pcm(voice, syn, unit)
        if pcm.size:
            pieces.append(resample_int16(pcm, sr, OUT_RATE))
            q_flags.append(_is_question(unit))
        if i < len(units) - 1:
            gap = _pause_samples(unit, OUT_RATE)
            if gap:
                pieces.append(np.zeros(gap, dtype=np.int16))
                q_flags.append(False)
    if not pieces:
        return b""
    pcm = np.concatenate(pieces)
    synth_ms = (perf_counter() - synth_started) * 1000
    n_q = sum(q_flags)
    out = pcm.tobytes()
    rvc_ms = 0.0
    if rvc_convert.enabled():
        rvc_started = perf_counter()
        try:
            out = rvc_convert.convert_pcm(out, OUT_RATE)
            log("RVC ok")
        except Exception as e:
            log(f"RVC fail (TTS raw): {e}")
        finally:
            rvc_ms = (perf_counter() - rvc_started) * 1000
    # Keep the voice model's question prosody. Post-RVC tail resampling raised
    # pitch/formants and made short questions sound squeaky.
    peak = int(np.max(np.abs(np.frombuffer(out, dtype=np.int16)))) if out else 0
    log(
        f"TTS {len(out) // 2} samples peak={peak} "
        f"pauses={max(0, len(units) - 1)} q={n_q}"
    )
    out = _trim_pcm_silence(out, OUT_RATE)
    log(f"[Latency] voice chars={len(text)} prepare={prepare_ms:.0f}ms tts={synth_ms:.0f}ms "
        f"rvc={rvc_ms:.0f}ms total={(perf_counter() - voice_started) * 1000:.0f}ms")
    return out


def _trim_pcm_silence(pcm: bytes, sr: int, abs_thr: int = 200, pad_ms: int = 120) -> bytes:
    """Обрізати довгий хвіст Piper/RVC, але лишити запас на старті/кінці (інакше з’їдає фонеми)."""
    if not pcm or len(pcm) < 4:
        return pcm
    x = np.frombuffer(pcm, dtype=np.int16)
    a = np.abs(x.astype(np.int32))
    hit = np.flatnonzero(a >= abs_thr)
    if hit.size == 0:
        return pcm
    pad = int(sr * pad_ms / 1000)
    start = max(0, int(hit[0]) - pad)
    end = min(int(x.size), int(hit[-1]) + pad + 1)
    y = x[start:end]
    # Mute/I2S після фіксу зависання з’їдав ~30–80 мс — «Знову» ставало «Зову».
    lead = np.zeros(int(sr * 0.22), dtype=np.int16)
    tail = np.zeros(int(sr * 0.06), dtype=np.int16)
    log(f"TTS trim silence {start}..{end} / {int(x.size)} samples")
    return np.concatenate([lead, y, tail]).tobytes()


def _mic_debug_pcm(pcm: bytes) -> bytes:
    """Те саме аудіо, що вже порахували для Whisper (без повторного enhance)."""
    body = _last_whisper_pcm
    if not body and pcm and len(pcm) >= 4:
        y = _pcm_for_whisper(pcm)
        body = np.clip(np.round(y * 32767.0), -32767, 32767).astype(np.int16).tobytes()
    if not body:
        return b""
    x = resample_int16(np.frombuffer(body, dtype=np.int16), ASR_RATE, OUT_RATE)
    if x.size == 0 or int(np.max(np.abs(x))) < 80:
        return b""
    gap = np.zeros(int(OUT_RATE * 0.12), dtype=np.int16)
    return np.concatenate([gap, x]).tobytes()


async def send_asr_debug_replay(ws, pcm_in: bytes) -> None:
    replay = _mic_debug_pcm(pcm_in)
    if not replay:
        log("ASR debug replay skip (порожньо)")
        return
    log(f"ASR debug replay {len(replay)} bytes (as Whisper, cached)")
    await send_pcm_deltas(ws, replay)


async def send_pcm_deltas(ws, pcm: bytes, timing: TurnTiming | None = None,
                          pacer: PcmPacer | None = None) -> None:
    step = 2400 * 2  # 100 ms @ 24 kHz
    if not pcm:
        return
    if len(pcm) % 2:
        raise ValueError("PCM16 payload ends in a partial sample")
    if pacer is None:
        pacer = PcmPacer(OUT_RATE)
    for i in range(0, len(pcm), step):
        piece = pcm[i : i + step]
        await pacer.wait(len(piece))
        b64 = base64.b64encode(piece).decode("ascii")
        await ws.send(dumps({"type": "response.output_audio.delta", "delta": b64}))
        if timing is not None:
            timing.mark("first_pcm_sent")


async def send_audio(ws, pcm: bytes, *, emit_created: bool = True) -> None:
    if emit_created:
        await ws.send(dumps({"type": "response.created"}))
    if not pcm:
        pcm = np.zeros(OUT_RATE, dtype=np.int16).tobytes()
    await send_pcm_deltas(ws, pcm)
    await ws.send(dumps({"type": "response.output_audio.done"}))
    await ws.send(dumps({"type": "response.done"}))


async def _iter_checked_reply(text: str, lang: str, asr_p: float, history: list, timing: TurnTiming,
                              device_context: str = ""):
    """Voice useful sentences from one model request without style retries."""
    last_assts = [m.get("content") or "" for m in reversed(history[:-1])
                  if m.get("role") == "assistant"][:3]
    limit = max(1, LLM_STORY_SENTS if _is_story(text) else LLM_MAX_SENTS)
    accepted: list[str] = []
    discarded: list[str] = []
    async with aclosing(iter_llm_sentences(bender_prompt(), lang, asr_p, history, device_context)) as source:
        async for sentence in source:
            timing.mark("first_llm_sentence")
            if len(accepted) >= limit:
                # Drain the bounded model response so its stored conversation
                # completes normally while the queued speech is already playing.
                continue
            clean = _trim_reply_filler(sentence, opening=not accepted, greet=_is_greet(text))
            if clean != sentence:
                discarded.append(sentence)
                log("LLM empty acknowledgement/invitation skipped")
            sentence = clean
            if not sentence:
                continue
            prefix = accepted + [sentence]
            bad = (
                not _strip_loop_sents([sentence])
                or _is_canned([sentence])
                or (not accepted and _repeats_expletive_opening(sentence, last_assts))
                or any(_reply_words(sentence) == _reply_words(old) for old in accepted)
                or _too_like_any([sentence], last_assts)
                or _too_like_any(prefix, last_assts)
                or _too_like_user(prefix, text)
            )
            if bad:
                grok_break_chain("canned/repeat during streaming")
                if accepted:
                    log("LLM repeat in tail — keep accepted prefix, drop tail")
                    if _command_executor.get() is None:
                        return
                    continue
                discarded.append(sentence)
                log("LLM canned/repeat opening — skip within same response")
                continue
            accepted.append(sentence)
            timing.mark("first_accepted_sentence")
            log(f"LLM: {sentence!r}")
            yield sentence
    if discarded:
        # The provider stored text we did not speak. Rebuild from the local
        # spoken history next time instead of reinforcing that filler.
        grok_break_chain("filler removed from spoken reply")
    if accepted:
        return
    if not discarded:
        yield "Не розчув. Повтори."
        return
    if _is_story(text):
        yield _story_fallback(history)
    elif _is_greet(text):
        yield _greet_fallback(history)
    else:
        yield "Платівка заїла. Повтори коротше, без шаблону."


def handle_personal_command(text: str, history: list):
    global CHAT_SUMMARY, CHAT_CONV_ID
    result = MEMORY.handle(text, DEVICE_STATIONS, DEVICE_CURRENT_STATION)
    if result and result.changed:
        grok_break_chain("personal memory changed")
        if result.forgotten:
            history.clear()
            CHAT_SUMMARY = ""
            CHAT_CONV_ID = str(uuid.uuid4())
            try:
                CHAT_PATH.unlink(missing_ok=True)
            except OSError:
                result.text = "Запис забув, але старий файл історії на диску не вдалося видалити. Перевір сервер."
    return result


def favorite_voice_command(text: str):
    if re.search(r"(?:включ|увімк|ввімк|постав|вмик).*?(?:любим|улюблен).*станц", text.lower()):
        station = MEMORY.favorite(DEVICE_STATIONS)
        if station:
            return voice_commands.VoiceCommand("radio.station", {"station": station["id"]},
                                               ("Вмикаю улюблену: " + station["name"] + ".",))
        return voice_commands.VoiceCommand(None, replies=("Спочатку скажи: запам'ятай мою улюблену станцію, і назви її.",))
    return None


_planner_draft: dict | None = None
_planner_draft_until = 0.0


async def _planner_model_intent(text: str, pending: dict | None) -> dict | None:
    """Use the selected text model to understand a planner request, outside chat history."""
    instructions = (
        "Extract the user's reminder intent from imperfect Russian/Ukrainian speech recognition. "
        "Reply with exactly one JSON object, no markdown: "
        '{"kind":"relative|daily|list|cancel|incomplete|none",'
        '"seconds":integer,"hour":integer,"minute":integer,"text":"task",'
        '"scope":"today|all"}. '
        "For relative use total seconds (5 to 86400). For daily use 24-hour local time. "
        "The user may say 'напомню' instead of 'напомни', or 'выключу' instead of 'выключить'; "
        "infer the intended task only when the request is clear. "
        "If the delay is known but the task is missing, kind MUST be relative with seconds and text empty. "
        "Exception: an explicit countdown/timer request needs no task: use relative and text='Час вийшов'. "
        "Example: 'Поставь таймер на пять минут' => {\"kind\":\"relative\",\"seconds\":300,\"text\":\"Час вийшов\"}. "
        "If a daily time is known but the task is missing, kind MUST be daily with text empty. "
        "Use incomplete only when no time can be determined. "
        "Example: 'Напомни мне через одну минуту' => "
        "{\"kind\":\"relative\",\"seconds\":60,\"text\":\"\"}. "
        "Example: previous_draft={\"kind\":\"relative\",\"seconds\":60,\"text\":\"\"}, "
        "utterance='выключить телевизор' => "
        "{\"kind\":\"relative\",\"seconds\":60,\"text\":\"выключить телевизор\"}. "
        "Questions about today's plans or active reminders are list requests. "
        "Explicit requests to cancel/stop a countdown timer are kind=cancel. "
        "For cancel use scope=nearest for an unspecified/current/nearest timer, all only when explicitly requested, "
        "or named with text containing the requested task name. Never invent timer IDs. "
        "Example: 'Таймер більше не потрібен, прибери його' => {\"kind\":\"cancel\",\"scope\":\"nearest\",\"text\":\"\"}. "
        "Cancellation here supports relative timers only, not daily reminders. "
        "Negations such as 'не отменяй таймер' are none. "
        "Ordinary conversation, hypotheticals and unclear intent are none. "
        "Never invent a time or a task. If a previous reminder draft is supplied, "
        "use its time only when the new utterance answers the missing task."
    )
    question = json.dumps({"utterance": text, "previous_draft": pending}, ensure_ascii=False)
    pieces: list[str] = []

    async def collect() -> None:
        if LLM_PROVIDER == "grok":
            body = {"model": GROK_MODEL, "instructions": instructions,
                    "input": [{"role": "user", "content": question}],
                    "stream": True, "store": False, "max_output_tokens": 220}
            if re.search(r"grok-4\.3", GROK_MODEL):
                body["reasoning"] = {"effort": "none"}
            elif re.search(r"grok-4\.[567]", GROK_MODEL):
                body["reasoning"] = {"effort": "low"}
            async with _httpx_async(timeout=20.0) as client:
                async with client.stream("POST", XAI_RESP_URL,
                                         headers={"Authorization": f"Bearer {XAI_API_KEY}"}, json=body) as response:
                    response.raise_for_status()
                    async for event in _iter_sse(response):
                        if event.get("error"):
                            raise RuntimeError("Planner model error")
                        piece = _grok_delta_text(event)
                        if piece:
                            pieces.append(piece)
        elif LLM_PROVIDER == "anthropic":
            stream = _anthropic_pieces([{"role": "system", "content": instructions},
                                       {"role": "user", "content": question}], 220)
            async with aclosing(stream):
                async for piece in stream:
                    pieces.append(piece)
        elif LLM_PROVIDER == "openai":
            stream = _openai_pieces([{"role": "system", "content": instructions},
                                    {"role": "user", "content": question}], 220)
            async with aclosing(stream):
                async for piece in stream:
                    pieces.append(piece)
        else:
            payload = {"model": OLLAMA_MODEL,
                       "messages": [{"role": "system", "content": instructions},
                                    {"role": "user", "content": question}],
                       "stream": True, "options": {"temperature": 0, "num_predict": 220,
                                                   "num_ctx": OLLAMA_NUM_CTX}}
            stream = _ollama_pieces(payload)
            async with aclosing(stream):
                async for piece in stream:
                    pieces.append(piece)

    try:
        await asyncio.wait_for(collect(), timeout=20.0)
        intent = planner_intent.parse("".join(pieces))
        log(f"[Planner] model {LLM_PROVIDER}: {intent!r}")
        return intent
    except Exception as error:
        log(f"[Planner] model unavailable: {error}")
        return None


async def run_turn(ws, pcm_in: bytes, prompt: str, history: list, wake_invocation: bool = False,
                   reminders: list[dict] | None = None, reminder_clock_ready: bool = False,
                   followup: bool = False, environment: dict | None = None) -> None:
    timing = TurnTiming(log)
    pacer = PcmPacer(OUT_RATE)
    delivered: list[str] = []
    reply_recorded = False
    global _planner_draft, _planner_draft_until

    async def synth_sentence(sentence: str) -> bytes:
        pcm = await asyncio.to_thread(synth, sentence)
        timing.mark("first_sentence_audio_ready")
        return pcm

    async def send_sentence(pcm: bytes) -> None:
        await send_pcm_deltas(ws, pcm, timing, pacer)

    await ws.send(dumps({"type": "response.created"}))
    stop = asyncio.Event()

    async def keepalive() -> None:
        # ESP рвёт сессию через 20 с без событий — пока STT/LLM думают, шлём pong.
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), 3.0)
                return
            except asyncio.TimeoutError:
                try:
                    await ws.send(dumps({"type": "pong"}))
                except Exception:
                    return

    keeper = asyncio.create_task(keepalive())
    try:
        log(f"STT {len(pcm_in)} bytes (backend={ASR_BACKEND}; Whisper fallback={whisper_device}/{whisper_name}) …")
        text, lang, asr_p, asr_ok = await asyncio.to_thread(transcribe, pcm_in, verify_wake=wake_invocation)
        timing.mark("stt_done")
        log(f"ASR: {text!r} trusted={asr_ok}")
        if wake_invocation:
            validated = voice_commands.validated_wake_question(text) if asr_ok else None
            if validated is None:
                log("[Wake/reject] " + ("ASR не прошёл фильтр качества" if not asr_ok else
                    "в распознанном тексте нет разрешённого обращения к Бендеру"))
                log("Wake rejected: no verified invocation — silence, no LLM/TTS/history")
                # Existing firmware already understands this command and will
                # close its follow-up window even before wake_rejected support.
                await ws.send(dumps({"type": "device.command", "name": "conversation.end", "args": {}}))
                await ws.send(dumps({"type": "response.output_audio.done"}))
                await ws.send(dumps({"type": "response.done", "wake_rejected": True}))
                return
            text = validated
            log("[Wake/accept] обращение подтверждено; " + ("есть вопрос" if text else "только обращение"))
            if not text:
                reply = next_wake_ack()
                log(f"Wake invocation only — short acknowledgement {reply!r}, then follow-up")
                pcm_out = _wake_ack_pcm.get(reply)
                if pcm_out:
                    timing.mark("first_sentence_audio_ready")
                else:
                    pcm_out = await synth_sentence(reply)
                await send_sentence(pcm_out)
                await ws.send(dumps({"type": "response.output_audio.done"}))
                await ws.send(dumps({"type": "response.done", "wake_only": True}))
                return
            log(f"Wake question: {text!r}")
        if not text or not asr_ok:
            log("ASR drop (тиша або сміття) — без LLM, історію не псуємо")
            if followup:
                log("[Followup/quiet] запись отклонена — молча закрываю диалог, без переспроса")
                await ws.send(dumps({"type": "device.command", "name": "conversation.end", "args": {}}))
                await ws.send(dumps({"type": "response.output_audio.done"}))
                await ws.send(dumps({"type": "response.done"}))
                return
            reply = _miss_fallback()
            log(f"ASR miss → {reply!r}")
            pcm_out = await synth_sentence(reply)
            await send_sentence(pcm_out)
        else:
            if _planner_draft_until < perf_counter():
                _planner_draft = None
            planner = planner_intent.direct_cancel(text)
            planner_attempted = planner_intent.candidate(text, _planner_draft is not None)
            # Flexible requests are interpreted by the main model using the
            # command catalog, not by a separate keyword-gated model request.
            plan_scope = (planner["scope"] if planner and planner["kind"] == "list" else
                          voice_commands.reminder_query_scope(text) if planner is None else None)
            if plan_scope:
                _planner_draft = None
                replies = (["Планер потребує нової прошивки колонки."] if reminders is None else
                           voice_commands.reminder_reply_segments(
                               plan_scope, reminders, reminder_clock_ready))
                log(f"Reminder list {plan_scope}: {len(reminders or [])} saved")
                for sentence in replies:
                    await send_sentence(await synth_sentence(sentence))
                history.append({"role": "user", "content": text})
                history.append({"role": "assistant", "content": " ".join(replies)})
                grok_break_chain("planner list added to local history")
                fold_old_turns(history)
                save_chat(history)
                await ws.send(dumps({"type": "response.output_audio.done"}))
                await ws.send(dumps({"type": "response.done"}))
                return
            personal = handle_personal_command(text, history)
            if personal:
                if personal.changed:
                    await ws.send(dumps(MEMORY.profile(DEVICE_STATIONS)))
                await send_sentence(await synth_sentence(personal.text))
                await ws.send(dumps({"type": "response.output_audio.done"}))
                await ws.send(dumps({"type": "response.done"}))
                return
            history.append({"role": "user", "content": text})
            planner_cmd = None
            if planner and planner["kind"] == "cancel":
                _planner_draft = None
                name, args, reply = planner_intent.cancel_command(planner, reminders)
                planner_cmd = voice_commands.VoiceCommand(name, args, (reply,))
            elif planner and planner["kind"] in ("relative", "daily"):
                if not planner["text"]:
                    _planner_draft = planner
                    _planner_draft_until = perf_counter() + 90
                else:
                    _planner_draft = None
                name, args, reply = planner_intent.command(planner)
                planner_cmd = voice_commands.VoiceCommand(name, args, (reply,))
            elif planner and planner["kind"] == "incomplete":
                planner_cmd = voice_commands.VoiceCommand(None, replies=("Коли саме нагадати?",))
            elif planner and planner["kind"] == "none":
                _planner_draft = None
            cmd = (planner_cmd or favorite_voice_command(text) or
                   (None if planner_attempted and planner is not None else
                    voice_commands.match(text, DEVICE_STATIONS or None)))
            if cmd and cmd.name in ("reminder.add", "reminder.daily.add"):
                if reminders is None:
                    cmd = voice_commands.VoiceCommand(None, replies=("Планер потребує нової прошивки колонки.",))
                elif len(reminders) >= 24:
                    cmd = voice_commands.VoiceCommand(None, replies=("Планер повний. Видали старе нагадування в налаштуваннях.",))
            if cmd:
                play_args = dict(cmd.args or {})
                reply = cmd.reply(len(history))
                send_name = cmd.name
                log(f"CMD {send_name or 'talk'} {play_args} → {reply!r}")
                if send_name == "conversation.end":
                    # Suppress follow-up even if goodbye synthesis fails. The
                    # device still drains the spoken reply before going idle.
                    await ws.send(dumps({"type": "device.command", "name": send_name, "args": {}}))
                    grok_break_chain("conversation ended")
                elif send_name == "timer.cancel":
                    # Stop the countdown before synthesis, even if TTS fails.
                    await ws.send(dumps({"type": "device.command", "name": send_name, "args": play_args}))
                pcm_out = await synth_sentence(reply)
                await send_sentence(pcm_out)
                history.append({"role": "assistant", "content": reply})
                if send_name != "conversation.end":
                    grok_break_chain("device command added to local history")
                if send_name and send_name not in ("conversation.end", "timer.cancel"):
                    await ws.send(dumps({
                        "type": "device.command",
                        "name": send_name,
                        "args": play_args,
                    }))
                fold_old_turns(history)
                save_chat(history)
            else:
                reply_lang = _reply_lang(text, lang)
                log(f"LLM {LLM_PROVIDER} (reply_lang={reply_lang})")
                issued = []
                pending = []

                async def dispatch(command):
                    await ws.send(dumps({"type": "device.command", **command}))
                    log(f"[Command/send] {command['name']} {command['args']}")
                    grok_break_chain("device command added to local history")

                async def execute(value):
                    command = device_commands.validate(value, DEVICE_STATIONS or [], reminders)
                    if issued:
                        if command == issued[0]:
                            return  # A repeated block must not create two timers.
                        raise device_commands.InvalidCommand("Only one action per turn")
                    issued.append(command)
                    if command["name"] in ("radio.on", "radio.next", "radio.prev", "radio.station"):
                        pending.append(command)  # Do not interrupt the spoken reply.
                    else:
                        await dispatch(command)

                token = _command_executor.set(execute)
                try:
                    await stream_speech(
                        _iter_checked_reply(text, reply_lang, asr_p, history, timing,
                            voice_commands.reminder_model_context(reminders, reminder_clock_ready)
                            + "\n" + device_commands.instructions(DEVICE_STATIONS or [], reminders, reminder_clock_ready, environment)),
                        synth_sentence, send_sentence, delivered,
                    )
                    for command in pending:
                        await dispatch(command)
                finally:
                    _command_executor.reset(token)
                history.append({"role": "assistant", "content": _join_reply(delivered)})
                reply_recorded = True
                fold_old_turns(history)
                save_chat(history)
        await ws.send(dumps({"type": "response.output_audio.done"}))
        await ws.send(dumps({"type": "response.done"}))
    except Exception as e:
        log(f"turn fail: {e}")
        if delivered and not reply_recorded:
            history.append({"role": "assistant", "content": _join_reply(delivered)})
            grok_break_chain("partial spoken reply")
            try:
                save_chat(history)
            except Exception as save_error:
                log(f"partial reply save fail: {save_error}")
        try:
            pcm_out = await synth_sentence("Ой, мізки заклинило. Скажи ще раз, м'ясний мішок.")
            await send_sentence(pcm_out)
            await ws.send(dumps({"type": "response.output_audio.done"}))
            await ws.send(dumps({"type": "response.done"}))
        except Exception as e2:
            log(f"turn fail-safe: {e2}")
            try:
                await ws.send(dumps({"type": "response.done"}))
            except Exception:
                pass
    finally:
        stop.set()
        keeper.cancel()
        await asyncio.gather(keeper, return_exceptions=True)
        timing.mark("turn_done")
        log("[Voice/server] обработка завершена; готовность микрофона подтвердит колонка после проигрывания")


def lan_ipv4() -> list[str]:
    found: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and ip not in found:
                found.append(ip)
    except OSError:
        pass
    return found


def _header_get(headers, name: str) -> str:
    if headers is None:
        return ""
    try:
        v = headers.get(name)
        if v:
            return str(v)
    except Exception:
        pass
    try:
        v = headers.get(name.lower())
        if v:
            return str(v)
    except Exception:
        pass
    try:
        for k, val in headers:
            if str(k).lower() == name.lower():
                return str(val)
    except Exception:
        pass
    return ""


def _basic_ok(header: str) -> bool:
    if not WS_USER or not WS_PASS:
        return False
    kind, _, rest = (header or "").partition(" ")
    if kind.lower() != "basic" or not rest.strip():
        return False
    try:
        decoded = base64.b64decode(rest.strip()).decode("utf-8")
    except Exception:
        return False
    user, sep, pw = decoded.partition(":")
    if not sep:
        return False
    return hmac.compare_digest(user, WS_USER) and hmac.compare_digest(pw, WS_PASS)


def _unauthorized(connection=None):
    extra = [
        ("WWW-Authenticate", 'Basic realm="Bender"'),
        ("Content-Type", "text/plain"),
    ]
    if connection is not None and hasattr(connection, "respond"):
        try:
            return connection.respond(HTTPStatus.UNAUTHORIZED, "auth required\n")
        except Exception:
            pass
    return HTTPStatus.UNAUTHORIZED, extra, b"auth required\n"


def _http_plain(connection, status: HTTPStatus, body: str):
    raw = body.encode("utf-8")
    extra = [("Content-Type", "text/plain; charset=utf-8"), ("Content-Length", str(len(raw)))]
    if connection is not None and hasattr(connection, "respond"):
        try:
            return connection.respond(status, body)
        except Exception:
            pass
    return status, extra, raw


def _request_path(path: str) -> str:
    p = (path or "").split("?")[0].strip()
    if p.endswith("/") and len(p) > 1:
        p = p[:-1]
    return p


def current_tunnel_url() -> str:
    try:
        return TUNNEL_URL_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


async def process_request(*args):
    """Basic-auth + лог рукопожатия. GET /v1/tunnel — текущий публичный URL для колонки."""
    connection = None
    path = ""
    addr = "?"
    headers = None
    try:
        if len(args) >= 2:
            a0, a1 = args[0], args[1]
            if hasattr(a1, "headers") or hasattr(a1, "path"):
                connection, request = a0, a1
                path = getattr(request, "path", None) or str(request)
                addr = getattr(connection, "remote_address", connection)
                headers = getattr(request, "headers", None)
            else:
                path, headers = str(a0), a1
        elif args:
            path = str(args[0])
    except Exception as e:
        log(f"handshake log: {e}")
        return _unauthorized(connection)

    auth = _header_get(headers, "Authorization")
    if not _basic_ok(auth):
        log(f"handshake deny {path} from {addr}")
        return _unauthorized(connection)
    p = _request_path(path)
    if p in ("/v1/tunnel", "/tunnel"):
        url = current_tunnel_url()
        log(f"tunnel url query from {addr}")
        return _http_plain(connection, HTTPStatus.OK, (url + "\n") if url else "\n")
    log(f"handshake {path} from {addr}")
    return None


async def character_preview_text(profile, question=DEFAULT_QUESTION) -> str:
    """One isolated model request: no conversation ID, memory or persisted state."""
    prompt = (anthropic_bender_prompt(profile) if LLM_PROVIDER == "anthropic" else
              local_bender_prompt(profile) if LLM_PROVIDER in ("local", "ollama") and OLLAMA_COMPACT_PROMPT else
              bender_prompt(profile)) + (
        "\nЦе короткий приклад твого характеру. Відповідай природно на питання нижче, "
        "Довжину, лексику й різкість визначає еквалайзер; максимум три речення й 55 слів. "
        "Продемонструй крайні значення у самій відповіді. Не згадуй тест, налаштування чи еквалайзер."
    )
    question = validate_preview_question(question)
    if question is None:
        raise ValueError("Invalid preview question")
    pieces = []
    if LLM_PROVIDER == "grok":
        if not XAI_API_KEY:
            raise RuntimeError("Grok key missing")
        body = {"model": GROK_MODEL, "instructions": prompt,
                "input": [{"role": "user", "content": question}], "stream": True,
                "store": False, "temperature": 0.68, "max_output_tokens": 180}
        if re.search(r"grok-4\.3", GROK_MODEL):
            body["reasoning"] = {"effort": "none"}
        elif re.search(r"grok-4\.[567]", GROK_MODEL):
            body["reasoning"] = {"effort": "low"}
        async with _httpx_async(timeout=25.0) as client:
            async with client.stream("POST", XAI_RESP_URL,
                                     headers={"Authorization": f"Bearer {XAI_API_KEY}"}, json=body) as response:
                response.raise_for_status()
                async for event in _iter_sse(response):
                    if event.get("error"):
                        raise RuntimeError("Preview model error")
                    piece = _grok_delta_text(event)
                    if piece:
                        pieces.append(piece)
    elif LLM_PROVIDER == "anthropic":
        async with aclosing(_anthropic_pieces([
            {"role": "system", "content": prompt},
            {"role": "user", "content": question},
        ], 180)) as stream:
            async for piece in stream:
                pieces.append(piece)
    elif LLM_PROVIDER == "openai":
        async with aclosing(_openai_pieces([
            {"role": "system", "content": prompt},
            {"role": "user", "content": question},
        ], 180)) as stream:
            async for piece in stream:
                pieces.append(piece)
    else:
        options = {"temperature": 0.68, "num_predict": 180, "num_ctx": OLLAMA_NUM_CTX}
        if OLLAMA_NUM_GPU > 0:
            options["num_gpu"] = OLLAMA_NUM_GPU
        payload = {"model": OLLAMA_MODEL, "stream": True, "keep_alive": -1,
                   "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": question}],
                   "options": options}
        async with aclosing(_ollama_pieces(payload)) as stream:
            async for piece in stream:
                pieces.append(piece)
    text = _clean_llm("".join(pieces))
    sentences, remainder = _pop_sentences(text)
    text = " ".join(sentences[:3]) if sentences else remainder
    if not text or len(text) > 600:
        raise RuntimeError("Empty or overlong preview")
    return text


async def run_character_preview(ws, event) -> None:
    profile = validate_character(event.get("character"))
    question = validate_preview_question(event.get("question", DEFAULT_QUESTION))
    ok = False
    try:
        if not select_runtime_model(event.get("llm_model", "auto")):
            raise ValueError("Invalid preview model")
        if profile is None:
            raise ValueError("Invalid preview character")
        if question is None:
            raise ValueError("Invalid preview question")
        log("[Character preview settings] " + " ".join(f"{key}={value}" for key, value in profile.items()))
        await ws.send(dumps({"type": "response.created"}))
        # Bound the silent generation/TTS period below the device's 45 s timeout.
        async def prepare():
            text = await character_preview_text(profile, question)
            log(f"[Character preview] {text}")
            pcm = await asyncio.to_thread(synth, text)
            if not pcm:
                raise RuntimeError("Preview TTS returned no audio")
            return pcm
        pcm = await asyncio.wait_for(prepare(), timeout=38.0)
        await send_pcm_deltas(ws, pcm)
        ok = True
    except Exception as error:
        log(f"[Character preview] failed: {error}")
    finally:
        await ws.send(dumps({"type": "character.preview.result", "request_id": event.get("request_id"), "ok": ok}))
        await ws.send(dumps({"type": "response.output_audio.done"}))
        await ws.send(dumps({"type": "response.done"}))


async def handle(ws) -> None:
    global DEVICE_CURRENT_STATION
    log(f"client {ws.remote_address}")
    buf = bytearray()
    connection_id = uuid.uuid4().hex[:6]
    turn_number = 0
    committed_voice_mode = None
    log(f"[Voice/{connection_id}] подключение открыто")
    prompt = bender_prompt()
    await ws.send(dumps({"type": "session.created"}))
    try:
        async for raw in ws:
            if not isinstance(raw, str):
                continue
            try:
                ev = json.loads(raw)
            except json.JSONDecodeError:
                continue
            t = ev.get("type") or ""
            if t == "session.update":
                sess = ev.get("session") if isinstance(ev.get("session"), dict) else {}
                select_asr_backend(sess.get("asr_backend", "whisper"))
                if not select_runtime_model(sess.get("llm_model", "auto")):
                    log("[LLM] invalid model in session.update")
                if type(sess.get("current_station")) is int:
                    DEVICE_CURRENT_STATION = sess["current_station"]
                raw_lv = ev.get("bender_level", sess.get("bender_level"))
                if raw_lv is not None:
                    log(f"BENDER_LEVEL {BENDER_LEVEL} → {set_bender_level(raw_lv)}")
                if "character" in sess:
                    set_device_character(sess["character"])
                prompt = bender_prompt()
                raw_st = sess.get("stations") or ev.get("stations")
                if isinstance(raw_st, list):
                    DEVICE_STATIONS.clear()
                    for item in raw_st:
                        if isinstance(item, dict) and item.get("id") is not None:
                            DEVICE_STATIONS.append({
                                "id": int(item.get("id") or 0),
                                "name": str(item.get("name") or ""),
                                "aliases": tuple(item.get("aliases") or ()),
                            })
                        elif isinstance(item, str) and item.strip():
                            DEVICE_STATIONS.append({
                                "id": len(DEVICE_STATIONS),
                                "name": item.strip(),
                            })
                    if DEVICE_STATIONS:
                        log("device stations: " + ", ".join(
                            f"{s['id']}:{s['name']}" for s in DEVICE_STATIONS
                        ))
                await ws.send(dumps({"type": "conversation.created"}))
                await ws.send(dumps({"type": "session.updated"}))
                await ws.send(dumps(MEMORY.profile(DEVICE_STATIONS)))
            elif t == "input_audio_buffer.append":
                audio = ev.get("audio") or ""
                if audio:
                    if not buf:
                        log(f"[Voice/{connection_id}] начали приходить аудиоданные")
                    buf.extend(base64.b64decode(audio))
            elif t == "input_audio_buffer.clear":
                log(f"[Voice/{connection_id}] очистка буфера: {len(buf)} bytes")
                buf.clear()
                await ws.send(dumps({"type": "input_audio_buffer.cleared"}))
            elif t == "input_audio_buffer.commit":
                log(f"[Voice/{connection_id}] COMMIT: {len(buf)} bytes, {len(buf)*1000//(IN_RATE*2)} ms")
                await ws.send(dumps({"type": "input_audio_buffer.committed"}))
            elif t == "device.voice_diagnostic":
                # Current firmware sends this before commit/response.create.
                # Use only the recording's commit, never a stale listening event.
                if ev.get("event") == "commit":
                    committed_voice_mode = ev.get("mode") if ev.get("mode") in ("wake", "followup", "ptt") else None
                elif ev.get("event") in ("cancel", "discard", "closed"):
                    committed_voice_mode = None
                message = voice_diagnostics.device_message(ev)
                if message:
                    log(f"[Voice/{connection_id}] {message}")
            elif t == "response.create":
                select_asr_backend(ev.get("asr_backend", "whisper"))
                followup = committed_voice_mode == "followup" and ev.get("wake_invocation") is not True
                committed_voice_mode = None
                if not select_runtime_model(ev.get("llm_model", "auto")):
                    log("[LLM] invalid model in response.create")
                if type(ev.get("current_station")) is int:
                    DEVICE_CURRENT_STATION = ev["current_station"]
                pcm_in = bytes(buf)
                buf.clear()
                turn_number += 1
                request_tag = f"{connection_id}/{turn_number}"
                started = perf_counter()
                log(f"[Voice/{request_tag}] START bytes={len(pcm_in)} "
                    f"audio_ms={len(pcm_in)*1000//(IN_RATE*2)} "
                    f"wake_validation={ev.get('wake_invocation') is True} model={LLM_PROVIDER}")
                try:
                    await run_turn(ws, pcm_in, prompt, CHAT,
                                   wake_invocation=ev.get("wake_invocation") is True,
                                   reminders=ev.get("reminders") if isinstance(ev.get("reminders"), list) else None,
                                   reminder_clock_ready=ev.get("reminder_clock_ready") is True,
                                   followup=followup, environment=ev.get("environment"))
                finally:
                    log(f"[Voice/{request_tag}] END server_ms={round((perf_counter()-started)*1000)}")
            elif t == "response.cancel":
                log(f"[Voice/{connection_id}] отмена; удалено {len(buf)} bytes")
                buf.clear()
            elif t == "character.preview":
                await run_character_preview(ws, ev)
            elif t == "reminder.speak":
                reminder = ev.get("text")
                ok = False
                if isinstance(reminder, str) and 0 < len(reminder.encode("utf-8")) <= 160:
                    await ws.send(dumps({"type": "response.created"}))
                    try:
                        pcm = await asyncio.to_thread(synth, f"Нагадую: {reminder}")
                        if not pcm:
                            raise RuntimeError("TTS returned no audio")
                        await send_pcm_deltas(ws, pcm)
                        ok = True
                        CHAT.append({"role": "assistant", "content": f"Нагадую: {reminder}"})
                        grok_break_chain("reminder announcement added to local history")
                        fold_old_turns(CHAT)
                        save_chat(CHAT)
                    except Exception as error:
                        log(f"reminder voice failed: {error}")
                await ws.send(dumps({"type": "reminder.result", "ok": ok}))
                await ws.send(dumps({"type": "response.output_audio.done"}))
                await ws.send(dumps({"type": "response.done"}))
            elif t == "device.event":
                # Firmware sends only fresh, idle-time events. Events don't enter
                # conversation history and never require an LLM round trip.
                if type(ev.get("station")) is int:
                    DEVICE_CURRENT_STATION = ev["station"]
                reply = EVENT_REACTIONS.choose(ev, MEMORY.profile(DEVICE_STATIONS)) if not buf else None
                if reply:
                    await ws.send(dumps({"type": "response.created"}))
                    try:
                        pcm = await asyncio.to_thread(synth, reply)
                        await send_pcm_deltas(ws, pcm)
                    except Exception as error:
                        log(f"event voice skipped: {error}")
                await ws.send(dumps({"type": "response.output_audio.done"}))
                await ws.send(dumps({"type": "response.done"}))
            elif t in ("ping",):
                await ws.send(dumps({"type": "pong"}))
    except websockets.exceptions.ConnectionClosed:
        log(f"[Voice/{connection_id}] соединение оборвалось; в буфере {len(buf)} bytes")
    finally:
        log(f"[Voice/{connection_id}] подключение закрыто; неотправленный буфер {len(buf)} bytes")


async def main() -> None:
    log("loading models (первый раз — скачивание, жди)…")
    load_whisper()
    load_piper()
    load_holos()
    if rvc_convert.enabled():
        ok, msg = rvc_convert.ready()
        log(f"RVC {'OK' if ok else 'skip'}: {msg}")
        try:
            Path(r"A:\tmp").mkdir(parents=True, exist_ok=True)
            Path(r"A:\tmp\bender_status.txt").write_text(
                f"RVC={'OK' if ok else 'OFF'} {msg}\n", encoding="utf-8"
            )
        except OSError:
            pass
        if ok:
            log("RVC warmup (модель у VRAM, один раз)…")
            try:
                rvc_convert.warmup()
                log("RVC worker ready")
            except Exception as e:
                log(f"RVC warmup fail: {e}")
        else:
            log("RVC off (пародія: voice_clone/README.md, потім start.bat)")
    else:
        log("RVC off (пародія: voice_clone/README.md, потім start.bat)")
        try:
            Path(r"A:\tmp").mkdir(parents=True, exist_ok=True)
            Path(r"A:\tmp\bender_status.txt").write_text("RVC=OFF enabled=false\n", encoding="utf-8")
        except OSError:
            pass
    CHAT[:] = load_chat()
    log(f"BENDER_LEVEL={BENDER_LEVEL}/10 (config.json або BENDER_LEVEL)")
    log(
        f"LLM={LLM_PROVIDER}"
        + (
            f" {GROK_MODEL} (Responses API, chain "
            f"{(CHAT_GROK_RESP_ID[:8] + '…') if CHAT_GROK_RESP_ID else 'new'})"
            if LLM_PROVIDER == "grok"
            else f" {ANTHROPIC_MODEL} (Messages API)" if LLM_PROVIDER == "anthropic"
            else f" {OPENAI_MODEL} (Chat Completions API)" if LLM_PROVIDER == "openai"
            else f" ollama {OLLAMA_MODEL}"
        )
    )
    if LLM_PROVIDER == "grok":
        if XAI_API_KEY:
            log("Grok: ключ є. Голос лишається локальний (Whisper + Piper + RVC).")
        else:
            log("Grok: немає ключа — постав xai_api_key у config.json або XAI_API_KEY у secrets.h")
    elif LLM_PROVIDER == "anthropic":
        log("Claude: ключ є." if ANTHROPIC_API_KEY else
            "Claude: немає ключа — постав anthropic_api_key у config.json або ANTHROPIC_API_KEY у secrets.h")
    elif LLM_PROVIDER == "openai":
        log("OpenAI: ключ є." if OPENAI_API_KEY else
            "OpenAI: немає ключа — постав openai_api_key у config.json або OPENAI_API_KEY у secrets.h")
    else:
        try:
            r = httpx.get(f"{OLLAMA_URL}/api/tags", timeout=3.0, verify=_SSL_VERIFY)
            names = [m.get("name", "") for m in r.json().get("models", [])]
            log(f"Ollama models: {names or '(пусто — ollama pull aya-expanse:8b)'}")
        except Exception:
            log("Ollama не отвечает. Поставь https://ollama.com и: ollama pull aya-expanse:8b")
        else:
            if names:
                await asyncio.to_thread(warm_ollama)

    # These fixed replies should not run Holos/RVC while the user waits.
    for reply in _WAKE_ACKS:
        try:
            pcm = await asyncio.to_thread(synth, reply)
            if pcm:
                _wake_ack_pcm[reply] = pcm
        except Exception as e:
            log(f"Wake acknowledgement preload failed: {e}")
    log(f"Wake acknowledgements ready: {len(_wake_ack_pcm)}/{len(_WAKE_ACKS)}")

    ips = ", ".join(lan_ipv4()) or "(не видно IPv4 — смотри ipconfig)"
    if not WS_USER or not WS_PASS:
        log("нет LOCAL_WS_USER / LOCAL_WS_PASS в secrets.h — сокет не слушаю")
        sys.exit(1)
    log(f"listen ws://0.0.0.0:{PORT}/v1/realtime auth=basic user={WS_USER}")
    log(f"IPv4 этого ПК: {ips}")
    log("В secrets.h — LAN IPv4 (192.168.x.x), не 127.0.0.1 и не Radmin 26.x")
    log("Если ESP пишет connect failed ~3с — запусти open_firewall.bat от администратора")
    async with websockets.serve(
        handle,
        HOST,
        PORT,
        max_size=8 * 1024 * 1024,
        compression=None,
        ping_interval=20,
        ping_timeout=60,
        process_request=process_request,
    ):
        await asyncio.Future()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)

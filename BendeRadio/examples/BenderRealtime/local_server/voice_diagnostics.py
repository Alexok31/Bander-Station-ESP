"""Bounded, human-readable device events. No audio or credentials in logs."""

EVENTS = {
    "preparing": "ответ проигран; готовлю микрофон для следующего вопроса",
    "listening": "МИКРОФОН ГОТОВ — можно говорить без слова Бендер",
    "speech_started": "обнаружена речь; записываю вопрос",
    "speech_ended": "конец вопроса; отправляю запись",
    "wake_buffered": "запись после локального срабатывания получена колонкой; начинаю загрузку",
    "commit": "запись принята колонкой; передаю на распознавание",
    "discard": "колонка отбросила запись; распознавания НЕ будет",
    "cancel": "окно прослушивания закрыто; вопрос НЕ отправлен",
    "closed": "диалог завершён; снова нужна фраза пробуждения",
    "level": "уровень микрофона",
}
REASONS = {
    "no question": "время ожидания истекло, достаточно длинная речь не обнаружена",
    "recording too short": "запись короче 200 мс",
    "recording too quiet": "пиковый уровень ниже 500",
    "silence 400 ms": "тишина 400 мс",
    "recording limit": "достигнут предел длительности записи",
    "conversation ended": "завершение диалога",
    "follow-up disabled or unavailable": "продолжение отключено или недоступно",
}


def clean(value, limit=160):
    return "".join(c if c.isprintable() else " " for c in str(value))[:limit]


def device_message(event):
    name = event.get("event")
    if not isinstance(name, str) or name not in EVENTS:
        return None
    parts = [f"[Voice/device] {name}: {EVENTS[name]}"]
    mode = event.get("mode")
    if mode in ("wake", "followup", "ptt"):
        parts.append(f"mode={mode}")
    for key in ("uptime_ms", "window_ms", "elapsed_ms", "rms", "threshold", "noise",
                "voiced_ms", "quiet_ms", "recorded_ms", "peak"):
        value = event.get(key)
        if type(value) is int and 0 <= value <= 0xFFFFFFFF:
            parts.append(f"{key}={value}")
    if type(event.get("heard")) is bool:
        parts.append("speech=" + ("yes" if event["heard"] else "no"))
    reason = event.get("reason")
    if isinstance(reason, str) and reason:
        parts.append("reason=" + clean(REASONS.get(reason, reason)))
    return " | ".join(parts)

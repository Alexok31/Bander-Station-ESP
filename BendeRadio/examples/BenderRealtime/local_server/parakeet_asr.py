"""Optional local Parakeet backend; dependencies stay outside the live environment."""
import os
from pathlib import Path
import sys
import threading

_model = None
_lock = threading.Lock()


def recognize(audio):
    global _model
    from faster_whisper.vad import get_speech_timestamps, VadOptions
    # Do not decode silence: unlike Whisper this model supplies no no-speech score.
    segments = get_speech_timestamps(audio, VadOptions(threshold=0.5, min_speech_duration_ms=200))
    if not segments:
        return '', None
    with _lock:
        if _model is None:
            root = Path(__file__).resolve().parents[4]
            package = root / 'artifacts/handy-asr/.venv/Lib/site-packages'
            model_path = root / 'artifacts/handy-asr/parakeet-v3-Q8_0.gguf'
            if not model_path.is_file():
                raise RuntimeError('Parakeet model not installed in artifacts/handy-asr')
            if str(package) not in sys.path:
                sys.path.append(str(package))
            os.environ.setdefault('TRANSCRIBE_NATIVE_PROVIDER', 'cu12')
            import transcribe_cpp
            _model = transcribe_cpp.Model(str(model_path), backend='cuda')
        with _model.session() as session:
            result = session.run(audio)
            return result.text.strip(), getattr(result, 'language', None)

import ast
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class AsrSwitchTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / 'BendeRadio/examples/BenderRealtime/local_server/server.py'
        tree = ast.parse(path.read_text(encoding='utf-8'))
        names = {'select_asr_backend', 'transcribe'}
        functions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
        self.calls = []
        self.ns = dict(ASR_BACKEND='whisper', log=lambda msg: None,
            IN_RATE=24000, ASR_MIN_RMS=100, _pcm_rms=lambda pcm: 500,
            _pcm_for_whisper=lambda pcm: pcm, _scrub_hallucination=lambda text: text,
            _looks_like_credits=lambda text: False,
            transcribe_whisper=lambda pcm, **kw: (self.calls.append(kw), ('fallback', 'ru', 1, True))[1])
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), 'exec'), self.ns)

    def test_invalid_selection_keeps_current_engine(self):
        self.assertTrue(self.ns['select_asr_backend']('parakeet'))
        self.assertFalse(self.ns['select_asr_backend']('unknown'))
        self.assertEqual(self.ns['ASR_BACKEND'], 'parakeet')

    def test_backend_error_uses_whisper_for_same_recording(self):
        def fail(audio): raise RuntimeError('model unavailable')
        self.ns['select_asr_backend']('parakeet')
        with patch.dict(sys.modules, parakeet_asr=SimpleNamespace(recognize=fail)):
            result = self.ns['transcribe'](bytes(48000), verify_wake=True)
        self.assertEqual(result[0], 'fallback')
        self.assertEqual(self.calls, [{'verify_wake': True}])

    def test_no_speech_does_not_fallback_or_become_trusted(self):
        self.ns['select_asr_backend']('parakeet')
        with patch.dict(sys.modules, parakeet_asr=SimpleNamespace(recognize=lambda audio: ('', None))):
            result = self.ns['transcribe'](bytes(48000), verify_wake=True)
        self.assertFalse(result[3])
        self.assertEqual(self.calls, [])

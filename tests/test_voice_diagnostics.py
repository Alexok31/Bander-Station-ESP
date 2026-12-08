"""Voice diagnostics do not need models, real audio, network or credentials."""
import ast
import asyncio
import base64
import json
from pathlib import Path
import sys
from time import perf_counter
from types import SimpleNamespace
import unittest
import uuid

SERVER_DIR = Path(__file__).resolve().parents[1] / 'BendeRadio/examples/BenderRealtime/local_server'
sys.path.insert(0, str(SERVER_DIR))
import voice_diagnostics


class DiagnosticTests(unittest.TestCase):
    def test_bounded_whitelisted_fields_and_printable_reason(self):
        message = voice_diagnostics.device_message(dict(type='device.voice_diagnostic',
            event='cancel', mode='followup', reason='no question', heard=False,
            rms=200, threshold=500, audio='SECRET_AUDIO', api_key='SECRET_KEY'))
        self.assertIn('вопрос НЕ отправлен', message)
        self.assertIn('speech=no', message)
        self.assertIn('rms=200', message)
        self.assertNotIn('SECRET', message)
        message = voice_diagnostics.device_message(dict(event='cancel', reason='\n\x1b' + 'x'*1000))
        self.assertNotIn('\n', message)
        self.assertNotIn('\x1b', message)
        self.assertLess(len(message), 300)
        self.assertIsNone(voice_diagnostics.device_message(dict(event='unknown')))


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_diagnostics_preserve_audio_and_followup_skips_wake_validation(self):
        tree = ast.parse((SERVER_DIR / 'server.py').read_text(encoding='utf-8'))
        node = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'handle')
        logs, turns, sent = [], [], []
        async def run_turn(ws, pcm, prompt, history, **kwargs):
            turns.append((pcm, kwargs['wake_invocation']))
        class Socket:
            remote_address = ('test', 1)
            async def send(self, data):
                sent.append(json.loads(data))
            async def __aiter__(self):
                for event in [
                    {'type':'input_audio_buffer.append', 'audio':base64.b64encode(b'first').decode()},
                    {'type':'device.voice_diagnostic', 'event':'commit'},
                    {'type':'input_audio_buffer.commit'},
                    {'type':'response.create', 'wake_invocation':True},
                    {'type':'device.voice_diagnostic', 'event':'listening'},
                    {'type':'input_audio_buffer.append', 'audio':base64.b64encode(b'next').decode()},
                    {'type':'device.voice_diagnostic', 'event':'speech_ended'},
                    {'type':'input_audio_buffer.commit'},
                    {'type':'response.create', 'wake_invocation':False},
                ]:
                    yield json.dumps(event)
        ns = dict(log=logs.append, uuid=uuid, json=json, base64=base64, IN_RATE=24000,
            perf_counter=perf_counter, dumps=json.dumps, voice_diagnostics=voice_diagnostics,
            bender_prompt=lambda:'prompt', select_runtime_model=lambda value:True,
            LLM_PROVIDER='test', CHAT=[], run_turn=run_turn,
            websockets=SimpleNamespace(exceptions=SimpleNamespace(ConnectionClosed=ConnectionError)))
        exec(compile(ast.Module(body=[node], type_ignores=[]), 'handle-test', 'exec'), ns)
        await ns['handle'](Socket())
        self.assertEqual(turns, [(b'first', True), (b'next', False)])
        self.assertEqual(sum(e['type']=='input_audio_buffer.committed' for e in sent), 2)
        self.assertTrue(any('МИКРОФОН ГОТОВ' in line for line in logs))
        self.assertTrue(any('/2] START' in line for line in logs))


if __name__ == '__main__':
    unittest.main()

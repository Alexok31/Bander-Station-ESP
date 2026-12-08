"""Command framing must never reach speech, even across arbitrary token splits."""
import asyncio
import ast
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BendeRadio/examples/BenderRealtime/local_server"))
import device_commands as commands
from test_speech_pipeline import load_server_functions
from types import SimpleNamespace


class CommandsTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_model_adapter_filters_all_provider_streams(self):
        ns, logs = load_server_functions()
        path = Path(__file__).resolve().parents[1] / 'BendeRadio/examples/BenderRealtime/local_server/server.py'
        tree = ast.parse(path.read_text(encoding='utf-8'))
        adapter = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'iter_llm_sentences')
        exec(compile(ast.Module(body=[adapter], type_ignores=[]), str(path), 'exec'), ns)
        ns['_llm_payload'] = lambda *a: {'messages': [], 'options': {}}
        ns['_cjk_heavy'] = lambda text: False
        ns['_clean_llm'] = lambda text: text.strip()
        ns['_pop_sentences'] = lambda text: ([], text)
        async def raw(*args):
            for char in '<cmd>{"name":"conversation.end","args":{}}</cmd>Бувай!':
                yield char
        for key in ('_grok_pieces', '_anthropic_pieces', '_openai_pieces', '_ollama_pieces'):
            ns[key] = raw
        for provider in ('grok', 'anthropic', 'openai', 'ollama'):
            sent = []
            async def execute(value): sent.append(commands.validate(value))
            ns['LLM_PROVIDER'] = provider
            token = ns['_command_executor'].set(execute)
            try:
                spoken = [s async for s in ns['iter_llm_sentences']('пока', 'ru', 1, [], 'catalog')]
            finally:
                ns['_command_executor'].reset(token)
            self.assertEqual(spoken, ['Бувай!'], logs)
            self.assertEqual(sent, [{'name': 'conversation.end', 'args': {}}])

    async def test_every_split_hides_command_and_preserves_speech(self):
        value = {"name": "conversation.end", "args": {}}
        source = '<cmd>' + json.dumps(value) + '</cmd>До завтра!'
        for split in range(len(source) + 1):
            sent = []
            async def pieces():
                yield source[:split]
                yield source[split:]
            async def execute(v): sent.append(commands.validate(v))
            speech = ''.join([s async for s in commands.speech_only(pieces(), execute)])
            self.assertEqual(speech, 'До завтра!')
            self.assertEqual(sent, [value])

    async def test_truncated_command_never_leaks_to_speech(self):
        spoken = []
        async def pieces():
            for character in '<cmd>{"name":"conversation.end","args":{}':
                yield character
        with self.assertRaises(commands.InvalidCommand):
            async for text in commands.speech_only(pieces()): spoken.append(text)
        self.assertEqual(spoken, [])

    def test_rejects_unknown_commands_arguments_and_timer_ids(self):
        for value in [
            {"name": "reboot", "args": {}},
            {"name": "conversation.end", "args": {"extra": 1}},
            {"name": "timer.cancel", "args": {"ids": [123]}},
            {"name": "reminder.add", "args": {"seconds": True, "text": "чай"}},
        ]:
            with self.assertRaises(commands.InvalidCommand):
                commands.validate(value, reminders=[])

    async def test_semantic_goodbye_dispatches_once_before_audio_and_resets_context(self):
        ns, logs = load_server_functions()
        ns['transcribe'] = lambda *a, **k: ('На сьогодні досить, пішов працювати', 'uk', 1, True)
        wire, spoken = [], []
        async def send(raw): wire.append(json.loads(raw))
        async def model(*args):
            self.assertIn('conversation.end', args[-1])
            async def pieces():
                for char in '<cmd>{"name":"conversation.end","args":{}}</cmd>' * 2 + 'До зустрічі!':
                    yield char
            async for text in commands.speech_only(pieces(), ns['_command_executor'].get()):
                # The real model adapter batches text into sentences before TTS.
                spoken.append(text)
            yield ''.join(spoken)
        ns['iter_llm_sentences'] = model
        def synth(text):
            self.assertTrue(any(m.get('name') == 'conversation.end' for m in wire))
            self.assertNotIn('<cmd>', text)
            return b'\x01\x00' * 300
        ns['synth'] = synth
        await ns['run_turn'](SimpleNamespace(send=send), b'audio', '', [], reminders=[])
        self.assertEqual(len([m for m in wire if m.get('name') == 'conversation.end']), 1, logs)
        self.assertEqual(wire[-1]['type'], 'response.done')
        self.assertIsNone(ns['_command_executor'].get())


if __name__ == '__main__':
    unittest.main()

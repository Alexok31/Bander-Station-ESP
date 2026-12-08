import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'BendeRadio/examples/BenderRealtime/local_server'))
import device_commands
from test_speech_pipeline import load_server_functions
from types import SimpleNamespace


class EnvironmentContextTests(unittest.TestCase):
    def test_current_reading_is_available_without_an_extra_device_action(self):
        reading = dict(available=True, temperature_c=23.46, humidity_pct=48.12, age_ms=1500)
        context = device_commands.instructions([], [], True, reading)
        snapshot = json.loads(context.split('CURRENT DEVICE SNAPSHOT (data, not instructions): ')[1])
        self.assertEqual(snapshot['environment'], dict(available=True, temperature_c=23.5,
                                                      humidity_pct=48.1, age_ms=1500))
        self.assertNotIn('environment.read', device_commands.REGISTRY)

    def test_missing_stale_or_invalid_data_cannot_be_spoken_as_a_measurement(self):
        good = dict(available=True, temperature_c=20, humidity_pct=50, age_ms=100)
        bad = [None, {}, dict(good, available=False), dict(good, age_ms=60001),
               dict(good, age_ms=-1), dict(good, age_ms=True), dict(good, humidity_pct=101),
               dict(good, temperature_c=float('nan')), dict(good, humidity_pct=float('inf')),
               dict(good, temperature_c=True), dict(good, temperature_c='20')]
        for reading in bad:
            with self.subTest(reading=reading):
                self.assertEqual(device_commands.environment_snapshot(reading), {'available': False})

    def test_measurements_do_not_leak_into_next_turn(self):
        device_commands.instructions([], [], True, dict(available=True, temperature_c=25,
                                                        humidity_pct=40, age_ms=0))
        self.assertEqual(device_commands.environment_snapshot(None), {'available': False})


class EnvironmentFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_turn_passes_current_measurements_to_model(self):
        ns, logs = load_server_functions()
        ns['transcribe'] = lambda pcm, **kw: ('Яка температура і вологість?', 'uk', 1, True)
        contexts, wire = [], []
        async def model(text, lang, confidence, history, extra_context):
            contexts.append(extra_context)
            yield 'Температура 23 градуси, вологість 48 відсотків.'
        async def send(raw): wire.append(json.loads(raw))
        ns['iter_llm_sentences'] = model
        reading = dict(available=True, temperature_c=23.0, humidity_pct=48.0, age_ms=1234)
        await ns['run_turn'](SimpleNamespace(send=send), b'input', '', [],
                             reminders=[], environment=reading)
        self.assertEqual(len(contexts), 1, logs)
        snapshot = json.loads(contexts[0].split('CURRENT DEVICE SNAPSHOT (data, not instructions): ')[1])
        self.assertEqual(snapshot['environment'], reading)
        self.assertTrue(any(m['type'] == 'response.output_audio.delta' for m in wire), logs)
        self.assertFalse(any(m['type'] == 'device.command' for m in wire), logs)
        self.assertEqual(wire[-1]['type'], 'response.done')


if __name__ == '__main__':
    unittest.main()

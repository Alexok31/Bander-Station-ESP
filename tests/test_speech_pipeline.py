"""Offline regressions: no models, GPU, network, credentials or running server needed."""

import ast
import asyncio
import base64
from contextlib import aclosing
import json
from pathlib import Path
import re
import sys
from time import perf_counter
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SERVER_DIR = Path(__file__).resolve().parents[1] / "BendeRadio/examples/BenderRealtime/local_server"
sys.path.insert(0, str(SERVER_DIR))
import planner_intent
import voice_commands
import device_commands
from contextvars import ContextVar
from speech_pipeline import PcmPacer, TurnTiming, stream_speech


async def sentences(*items):
    for item in items:
        yield item


class PipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_first_audio_does_not_wait_for_final_sentence(self):
        first_sent = asyncio.Event()
        sent = []
        delivered = []

        async def source():
            yield "first"
            await first_sent.wait()  # A collect-entire-reply implementation deadlocks here.
            yield "second"

        async def synth(text):
            return text.encode()

        async def send(pcm):
            sent.append(pcm)
            first_sent.set()

        await asyncio.wait_for(stream_speech(source(), synth, send, delivered), 1)
        self.assertEqual(sent, [b"first", b"second"])
        self.assertEqual(delivered, ["first", "second"])

    async def test_next_synthesis_overlaps_previous_transmission_in_order(self):
        second_ready = asyncio.Event()
        delivered = []
        active = 0

        async def synth(text):
            nonlocal active
            active += 1
            self.assertEqual(active, 1, "Voice synthesis must remain serial")
            await asyncio.sleep(0)
            if text == "second":
                second_ready.set()
            active -= 1
            return text.encode()

        async def send(pcm):
            if pcm == b"first":
                await second_ready.wait()

        await asyncio.wait_for(
            stream_speech(sentences("first", "second", "third"), synth, send, delivered), 1
        )
        self.assertEqual(delivered, ["first", "second", "third"])

    async def test_lookahead_is_bounded_and_cancel_closes_source(self):
        gate = asyncio.Event()
        closed = asyncio.Event()
        produced = []

        async def source():
            try:
                for i in range(100):
                    produced.append(i)
                    yield str(i)
            finally:
                closed.set()

        async def synth(text):
            await gate.wait()
            return text.encode()

        async def send(pcm):
            pass

        task = asyncio.create_task(stream_speech(source(), synth, send, []))
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertLessEqual(len(produced), 4)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        self.assertTrue(closed.is_set())

    async def test_transport_failure_closes_generation(self):
        closed = asyncio.Event()
        delivered = []

        async def source():
            try:
                yield "first"
                await asyncio.Event().wait()
            finally:
                closed.set()

        async def synth(text):
            return text.encode()

        async def send(pcm):
            raise ConnectionError("disconnected")

        with self.assertRaises(ConnectionError):
            await asyncio.wait_for(stream_speech(source(), synth, send, delivered), 1)
        self.assertTrue(closed.is_set())
        self.assertEqual(delivered, [])

    async def test_synthesis_failure_keeps_only_delivered_prefix(self):
        first_sent = asyncio.Event()
        delivered = []

        async def synth(text):
            if text == "second":
                await first_sent.wait()
                raise RuntimeError("voice failed")
            return text.encode()

        async def send(pcm):
            first_sent.set()

        with self.assertRaisesRegex(RuntimeError, "voice failed"):
            await asyncio.wait_for(
                stream_speech(sentences("first", "second"), synth, send, delivered), 1
            )
        self.assertEqual(delivered, ["first"])

    async def test_empty_pcm_is_not_recorded_as_spoken(self):
        delivered = []

        async def synth(text):
            return b""

        async def send(pcm):
            self.fail("Empty PCM must not be sent")

        with self.assertRaisesRegex(RuntimeError, "no audio"):
            await stream_speech(sentences("first"), synth, send, delivered)
        self.assertEqual(delivered, [])

    def test_metrics_record_first_occurrence_only(self):
        logs = []
        with patch("speech_pipeline.perf_counter", side_effect=[10, 10.25, 10.5]):
            timing = TurnTiming(logs.append)
            timing.mark("first_pcm_sent")
            timing.mark("first_pcm_sent")
            timing.mark("turn_done")
        self.assertEqual(timing.marks, {"first_pcm_sent": 250, "turn_done": 500})
        self.assertEqual(len(logs), 2)


def load_server_functions():
    # Import only the actual control-flow functions and text filters via AST.
    # Importing server.py itself creates model folders and loads local settings.
    functions = {
        "_iter_checked_reply", "run_turn", "send_pcm_deltas", "_is_canned",
        "_strip_loop_sents", "_reply_words", "_too_like_last",
        "_too_like_any", "_too_like_user", "_join_reply",
        "_trim_reply_filler",
        "_repeats_expletive_opening",
    }
    constants = {"_CANNED_RE", "_LOOP_SENT_RE", "_ACK_OPENING_RE", "_RUDE_ACK_OPENING_RE", "_SOCIAL_ECHO_RE", "_EMPTY_INVITATION_RE"}
    tree = ast.parse((SERVER_DIR / "server.py").read_text(encoding="utf-8"))
    body = [node for node in tree.body if
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in functions
            or isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id in constants for target in node.targets)]
    logs = []
    ns = {
        "asyncio": asyncio, "aclosing": aclosing, "base64": base64, "re": re,
        "perf_counter": perf_counter, "_planner_draft": None, "_planner_draft_until": 0,
        "planner_intent": planner_intent,
        "ASR_BACKEND": "whisper", "select_asr_backend": lambda value: True,
        "device_commands": device_commands,
        "_command_executor": ContextVar("test_command_executor", default=None),
        "_planner_model_intent": lambda *args: asyncio.sleep(0, result=None),
        "TurnTiming": TurnTiming, "stream_speech": stream_speech, "PcmPacer": PcmPacer,
        "OUT_RATE": 24000,
        "LLM_MAX_SENTS": 3, "LLM_STORY_SENTS": 5, "_LLM_RETRY_NUDGE": "try again",
        "_is_story": lambda text: False, "_is_greet": lambda text: False,
        "_story_fallback": lambda history: "story fallback",
        "_greet_fallback": lambda history: "greeting fallback",
        "_miss_fallback": lambda: "Не розчув.",
        "next_wake_ack": lambda: "Ну привіт. Кажи.",
        "_wake_ack_pcm": {},
        "bender_prompt": lambda: "character prompt", "log": logs.append,
        "grok_break_chain": lambda reason: None,
        "transcribe": lambda pcm, **kwargs: ("Розкажи щось.", "uk", 1.0, True),
        "synth": lambda text: b"\x01\x00" * 300,
        "voice_commands": SimpleNamespace(match=lambda *args: None,
            reminder_query_scope=voice_commands.reminder_query_scope,
            reminder_model_context=voice_commands.reminder_model_context),
        "handle_personal_command": lambda *args: None, "favorite_voice_command": lambda text: None,
        "DEVICE_STATIONS": [], "_reply_lang": lambda text, lang: lang,
        "LLM_PROVIDER": "grok", "whisper_device": "fake", "whisper_name": "fake",
        "fold_old_turns": lambda history: None, "save_chat": lambda history: None,
        "dumps": lambda obj: json.dumps(obj, separators=(",", ":")),
    }
    exec(compile(ast.Module(body=body, type_ignores=[]), "server-functions", "exec"), ns)
    return ns, logs


class ServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_followup_mode_is_taken_from_commit_and_consumed_once(self):
        import uuid
        import voice_diagnostics
        ns, logs = load_server_functions()
        tree = ast.parse((SERVER_DIR / 'server.py').read_text(encoding='utf-8'))
        handler = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'handle')
        exec(compile(ast.Module(body=[handler], type_ignores=[]), 'server-handler', 'exec'), ns)
        calls = []
        async def turn(*args, **kwargs): calls.append(kwargs['followup'])
        ns.update(uuid=uuid, json=json, voice_diagnostics=voice_diagnostics,
                  IN_RATE=24000, CHAT=[], select_runtime_model=lambda value: True,
                  run_turn=turn)
        class Socket:
            remote_address = ('test', 1)
            async def send(self, raw): pass
            def __aiter__(self):
                async def events():
                    for event in [
                        {'type': 'device.voice_diagnostic', 'event': 'commit', 'mode': 'followup'},
                        {'type': 'response.create'},
                        {'type': 'response.create'},
                        {'type': 'device.voice_diagnostic', 'event': 'commit', 'mode': 'ptt'},
                        {'type': 'response.create'},
                        {'type': 'device.voice_diagnostic', 'event': 'commit', 'mode': 'followup'},
                        {'type': 'response.create', 'wake_invocation': True},
                    ]:
                        yield json.dumps(event)
                return events()
        await ns['handle'](Socket())
        self.assertEqual(calls, [True, False, False, False], logs)

    async def test_timer_cancel_reaches_device_before_tts_without_llm(self):
        ns, logs = load_server_functions()
        ns['voice_commands'] = voice_commands
        ns['transcribe'] = lambda pcm, **kwargs: ('Скасуй таймер', 'uk', 1, True)
        wire = []
        async def send(raw): wire.append(json.loads(raw))
        async def forbidden(*args): self.fail('Explicit cancellation needs no LLM')
        ns['_planner_model_intent'] = forbidden
        def synth(text):
            self.assertTrue(any(m.get('name') == 'timer.cancel' for m in wire))
            return b'\x01\x00' * 300
        ns['synth'] = synth
        await ns['run_turn'](SimpleNamespace(send=send), b'input', '', [], reminders=[
            {'id': 2147483649, 'daily': False, 'text': 'чай', 'remaining_seconds': 65}])
        commands = [m for m in wire if m.get('name') == 'timer.cancel']
        self.assertEqual(len(commands), 1, logs)
        self.assertEqual(commands[0]['args'], {'ids': [2147483649]})
        self.assertEqual(wire[-1]['type'], 'response.done')

    async def test_timer_command_then_followup_receives_live_device_state(self):
        ns, logs = load_server_functions()
        ns['voice_commands'] = voice_commands
        resets, wire, contexts = [], [], []
        ns['grok_break_chain'] = resets.append
        ns['transcribe'] = lambda pcm, **kwargs: ('Нагадай через хвилину вимкнути плиту', 'uk', 1, True)
        ns['_planner_model_intent'] = lambda *args: asyncio.sleep(0, result={
            'kind': 'relative', 'seconds': 60, 'text': 'вимкнути плиту'})
        async def send(raw): wire.append(json.loads(raw))
        async def model(prompt, lang, prob, history, device_context):
            contexts.append(device_context)
            yield 'До нагадування залишилось сорок три секунди.'
        ns['iter_llm_sentences'] = model
        history = []
        await ns['run_turn'](SimpleNamespace(send=send), b'input', '', history, reminders=[])
        self.assertTrue(any(m.get('name') == 'reminder.add' for m in wire), logs)
        self.assertIn('device command added to local history', resets)
        ns['transcribe'] = lambda pcm, **kwargs: ('Ти пам’ятаєш, що зробив?', 'uk', 1, True)
        await ns['run_turn'](SimpleNamespace(send=send), b'input', '', history,
            reminders=[{'text': 'вимкнути плиту', 'daily': False, 'remaining_seconds': 43}])
        self.assertEqual(len(contexts), 1, logs)
        self.assertIn('"remaining_seconds": 43', contexts[0])
        self.assertIn('вимкнути плиту', contexts[0])
        self.assertEqual(len(history), 4)
        self.assertFalse(any('remaining_seconds' in m['content'] for m in history))

    def setUp(self):
        self.ns, self.logs = load_server_functions()
        self.timing = TurnTiming(self.logs.append)
        self.history = [{"role": "user", "content": "Розкажи щось."}]

    async def test_only_wake_name_plays_short_ack_then_opens_followup(self):
        import voice_commands
        self.ns['voice_commands'] = voice_commands
        self.ns['transcribe'] = lambda pcm, **kwargs: ('Привет, Бендер!', 'ru', 1, True)
        def forbidden(*args): self.fail('Wake name alone must not reach LLM or memory')
        self.ns['handle_personal_command'] = forbidden
        spoken=[]
        self.ns['synth'] = lambda sentence: (spoken.append(sentence), b'\x01\x00' * 300)[1]
        wire=[]
        async def send(raw): wire.append(json.loads(raw))
        history=list(self.history)
        await self.ns['run_turn'](SimpleNamespace(send=send), b'input', '', history, wake_invocation=True)
        self.assertEqual(history, self.history)
        self.assertEqual(spoken, ['Ну привіт. Кажи.'])
        self.assertEqual(wire[0], {'type':'response.created'})
        self.assertTrue(any(m['type']=='response.output_audio.delta' for m in wire))
        self.assertEqual(wire[-2:], [{'type':'response.output_audio.done'},
                                     {'type':'response.done', 'wake_only':True}])

    async def test_wake_ack_uses_prepared_audio(self):
        import voice_commands
        self.ns['voice_commands'] = voice_commands
        self.ns['transcribe'] = lambda pcm, **kwargs: ('Привет, Бендер!', 'ru', 1, True)
        self.ns['next_wake_ack'] = lambda: 'ready'
        self.ns['_wake_ack_pcm'] = {'ready': b'\x01\x00' * 300}
        self.ns['synth'] = lambda text: self.fail('Cached acknowledgement must skip TTS/RVC')
        wire = []
        async def send(raw): wire.append(json.loads(raw))
        await self.ns['run_turn'](SimpleNamespace(send=send), b'input', '', [], wake_invocation=True)
        self.assertTrue(any(m['type'] == 'response.output_audio.delta' for m in wire))
        self.assertEqual(wire[-1], {'type': 'response.done', 'wake_only': True})
        self.assertTrue(any('first_sentence_audio_ready' in line for line in self.logs))

    async def test_false_wake_is_silent_and_does_not_start_followup_or_history(self):
        import voice_commands
        self.ns['voice_commands'] = voice_commands
        def forbidden(*args): self.fail('Rejected wake must not reach LLM, TTS or memory')
        self.ns['synth'] = self.ns['handle_personal_command'] = forbidden
        for text, ok in (('щелчок', True), ('Бам-бам', True), ('Привет, блендер', True),
                         ('Бендер', False)):
            with self.subTest(text=text, asr_ok=ok):
                self.ns['transcribe'] = lambda pcm, text=text, ok=ok, **kwargs: (text, 'ru', 1, ok)
                wire=[]
                async def send(raw): wire.append(json.loads(raw))
                history=list(self.history)
                await self.ns['run_turn'](SimpleNamespace(send=send), b'input', '', history,
                                          wake_invocation=True)
                self.assertEqual(history, self.history)
                self.assertEqual(wire, [
                    {'type':'response.created'},
                    {'type':'device.command', 'name':'conversation.end', 'args':{}},
                    {'type':'response.output_audio.done'},
                    {'type':'response.done', 'wake_rejected':True}])

    async def test_continuous_question_is_answered_without_greeting(self):
        import voice_commands
        for initial in (True, False):
            with self.subTest(initial=initial):
                ns,_=load_server_functions()
                ns['voice_commands']=voice_commands
                text='Привіт, Бендер, як справи?'
                ns['transcribe']=lambda pcm, **kwargs:(text,'uk',1,True)
                ns['next_wake_ack']=lambda: self.fail('Question must not trigger the greeting')
                prompts=[]
                async def model(prompt,lang,prob,history,device_context=''):
                    prompts.append(history[-1]['content'])
                    yield 'Мідний чайник кипить.'
                ns['iter_llm_sentences']=model
                wire=[]
                async def send(raw):wire.append(json.loads(raw))
                history=[]
                await ns['run_turn'](SimpleNamespace(send=send), b'input','',history,wake_invocation=initial)
                expected='як справи?' if initial else text
                self.assertEqual(prompts,[expected])
                self.assertEqual(history[0]['content'],expected)
                self.assertFalse(any(m.get('wake_only') for m in wire))

    async def test_wake_and_goodbye_in_one_utterance_still_ends_dialogue(self):
        import voice_commands
        self.ns['voice_commands']=voice_commands
        self.ns['transcribe']=lambda pcm, **kwargs:('Привет, Бендер, пока!','ru',1,True)
        wire=[]
        async def send(raw):wire.append(json.loads(raw))
        history=[]
        await self.ns['run_turn'](SimpleNamespace(send=send),b'input','',history,wake_invocation=True)
        self.assertEqual(history[0]['content'],'пока!')
        self.assertTrue(any(m.get('name')=='conversation.end' for m in wire))
        self.assertFalse(any(m.get('wake_only') for m in wire))

    async def collect(self):
        return [part async for part in self.ns["_iter_checked_reply"](
            "Розкажи щось.", "uk", 1.0, self.history, self.timing)]

    async def test_rejected_opening_skips_to_next_sentence_without_second_request(self):
        attempts = []

        async def model(*args):
            attempts.append(args[-1])
            yield "Дякую за перегляд."
            yield "Мідний чайник кипить."

        self.ns["iter_llm_sentences"] = model
        self.assertEqual(await self.collect(), ["Мідний чайник кипить."])
        self.assertEqual(len(attempts), 1)

    async def test_bad_tail_does_not_restart_accepted_speech(self):
        attempts = []
        closed = []

        async def model(*args):
            attempts.append(1)
            try:
                yield "Мідний чайник кипить."
                yield "Дякую за перегляд."
                self.fail("Rejected tail should close its model stream")
            finally:
                closed.append(True)

        self.ns["iter_llm_sentences"] = model
        self.assertEqual(await self.collect(), ["Мідний чайник кипить."])
        self.assertEqual(len(attempts), 1)
        self.assertEqual(closed, [True])

    async def test_repeated_sentence_is_not_voiced_twice(self):
        self.ns["iter_llm_sentences"] = lambda *args: sentences(
            "Мідний чайник кипить.", "Мідний чайник кипить.")
        self.assertEqual(await self.collect(), ["Мідний чайник кипить."])

    async def test_joke_can_develop_same_opening_and_vocabulary(self):
        self.history = [
            {'role': 'user', 'content': 'Що робиш?'},
            {'role': 'assistant', 'content': 'Я продав холодильник Фраю за сто доларів.'},
            {'role': 'user', 'content': 'А що було в холодильнику?'}]
        reply = ['Я продав холодильник з інструкцією шукати їжу в сусідів.',
                 'Фрай уже вимагає гарантію на сусідів.']
        self.ns['iter_llm_sentences'] = lambda *args: sentences(*reply)
        result = [s async for s in self.ns['_iter_checked_reply'](
            self.history[-1]['content'], 'uk', 1., self.history, self.timing)]
        self.assertEqual(result, reply)

    async def test_topic_words_do_not_make_a_real_answer_an_echo(self):
        user = 'Навіщо тобі гайковий ключ?'
        answer = 'Гайковий ключ — мій аргумент на переговорах із холодильником.'
        self.ns['iter_llm_sentences'] = lambda *args: sentences(answer)
        result = [s async for s in self.ns['_iter_checked_reply'](
            user, 'uk', 1., [{'role': 'user', 'content': user}], self.timing)]
        self.assertEqual(result, [answer])

    async def test_verbatim_old_reply_is_skipped_within_one_request(self):
        old = 'Я продав холодильник Фраю за сто доларів.'
        self.history = [{'role': 'assistant', 'content': old}, {'role': 'user', 'content': 'А далі?'}]
        calls = []
        async def model(*args):
            calls.append(1)
            yield old.upper()
            yield 'Фрай уже вимагає гарантію на сусідів.'
        self.ns['iter_llm_sentences'] = model
        self.assertEqual(await self.collect(), ['Фрай уже вимагає гарантію на сусідів.'])
        self.assertEqual(len(calls), 1)

    async def test_reused_long_ending_skips_to_next_sentence(self):
        old = 'Пацани, спокійної ночі — спіть, поки я не вирішив, що ви мені заважаєте.'
        repeated = 'Заважаєте — то йдіть спати, поки я не вирішив, що ви мені заважаєте.'
        self.history = [{'role': 'assistant', 'content': old}, {'role': 'user', 'content': 'А ще?'}]
        calls = []
        async def model(*args):
            calls.append(1)
            yield repeated
            yield 'Нехай будильник завтра теж візьме вихідний.'
        self.ns['iter_llm_sentences'] = model
        self.assertEqual(await self.collect(), ['Нехай будильник завтра теж візьме вихідний.'])
        self.assertEqual(len(calls), 1)

    async def test_third_identical_swear_opening_skips_to_new_opening(self):
        self.history = [
            {'role': 'assistant', 'content': 'Блядь, це перша відповідь.'},
            {'role': 'user', 'content': 'Далі?'},
            {'role': 'assistant', 'content': 'Блядь, це друга відповідь.'},
            {'role': 'user', 'content': 'А ще?'}]
        calls = []
        async def model(*args):
            calls.append(1)
            yield 'Блядь, вже ранок.'
            yield 'Будильник знову охуїв: вимагає підвищення.'
        self.ns['iter_llm_sentences'] = model
        self.assertEqual(await self.collect(), ['Будильник знову охуїв: вимагає підвищення.'])
        self.assertEqual(len(calls), 1)

    def test_swapping_profane_adjective_does_not_hide_same_joke(self):
        old = 'Сані, Андрюсі та Боді — щоб сон був такий пиздатий, ніби ви виграли в лотерею, а на ранок прокинулися з повідомленням від шефа.'
        new = 'Тим, хто завтра на роботу: щоб сон був такий охуєнний, ніби ви виграли в лотерею, а будильник заткнувся до понеділка.'
        self.assertTrue(self.ns['_too_like_last']([new], old))

    async def test_empty_ack_does_not_consume_sentence_limit_or_request_a_retry(self):
        self.ns['LLM_MAX_SENTS'] = 1
        calls, resets = [], []
        async def model(*args):
            calls.append(1)
            yield 'Гаразд, чув.'
            yield 'Мідний чайник кипить.'
        self.ns['iter_llm_sentences'] = model
        self.ns['grok_break_chain'] = resets.append
        self.assertEqual(await self.collect(), ['Мідний чайник кипить.'])
        self.assertEqual(len(calls), 1)
        self.assertEqual(resets, ['filler removed from spoken reply'])

    async def test_local_ack_is_skipped_before_actual_answer(self):
        self.ns['LLM_MAX_SENTS'] = 1
        self.ns['iter_llm_sentences'] = lambda *args: sentences(
            'Слухай, чув.', 'Я сховав пиво за капустою.')
        self.assertEqual(await self.collect(), ['Я сховав пиво за капустою.'])

    async def test_ack_and_rejected_tail_skip_within_same_response(self):
        calls = []
        async def model(*args):
            calls.append(1)
            yield 'Гаразд, чув.'
            yield 'Дякую за перегляд.'
            yield 'Мідний чайник кипить.'
        self.ns['iter_llm_sentences'] = model
        self.assertEqual(await self.collect(), ['Мідний чайник кипить.'])
        self.assertEqual(len(calls), 1)

    async def test_only_filler_uses_fallback_without_second_request(self):
        calls = []
        async def model(*args):
            calls.append(1)
            yield 'Гаразд, чув.'
            yield 'Кажи, що треба.'
        self.ns['iter_llm_sentences'] = model
        result = await self.collect()
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(result), 1)
        self.assertIn('Платівка', result[0])

    async def test_filler_filter_preserves_content_and_short_answers(self):
        trim = self.ns['_trim_reply_filler']
        self.assertEqual(trim('Гаразд, чув, вода кипить при ста градусах.', opening=True, greet=False),
                         'вода кипить при ста градусах.')
        self.assertEqual(trim('Спокійно, чув.', opening=True, greet=False), '')
        self.assertEqual(trim('Спокійно, чув. Пиво за капустою.', opening=True, greet=False),
                         'Пиво за капустою.')
        for filler in ('Слухай, чув.', 'Слухаю.', 'Чув.', 'Блядь, чув — як справи?'):
            self.assertEqual(trim(filler, opening=True, greet=False), '')
        self.assertEqual(trim('Блядь, чув — пиво зникло.', opening=True, greet=False),
                         'Блядь, пиво зникло.')
        for text in ('Так.', 'Ні.', 'Київ.', '42.', 'Чую музику.', 'Добре, зроблю.',
                     'Ти сказав «Гаразд, чув», і я засміявся.'):
            self.assertEqual(trim(text, opening=True, greet=False), text)
        self.assertEqual(trim('Кажи, що треба.', opening=False, greet=True), 'Кажи, що треба.')
        self.ns['iter_llm_sentences'] = lambda *args: sentences('Так.')
        self.assertEqual(await self.collect(), ['Так.'])

    async def test_limit_drains_provider_but_does_not_voice_extra_sentences(self):
        self.ns["LLM_MAX_SENTS"] = 1
        drained = []

        async def model(*args):
            yield "Мідний чайник кипить."
            yield "Вікно відчинене."
            drained.append(True)

        self.ns["iter_llm_sentences"] = model
        self.assertEqual(await self.collect(), ["Мідний чайник кипить."])
        self.assertEqual(drained, [True])

    async def test_rejected_response_produces_single_fallback(self):
        self.ns["iter_llm_sentences"] = lambda *args: sentences("Дякую за перегляд.")
        out = await self.collect()
        self.assertEqual(len(out), 1)
        self.assertIn("Платівка", out[0])

    async def test_run_turn_sends_first_pcm_before_model_finishes(self):
        first_pcm = asyncio.Event()
        wire = []
        voiced = []
        history = []

        async def model(*args):
            yield "Мідний чайник кипить."
            await first_pcm.wait()
            yield "Вікно відчинене."

        def synth(text):
            voiced.append(text)
            return b"\x01\x00" * 300

        async def send(raw):
            msg = json.loads(raw)
            wire.append(msg)
            if msg["type"] == "response.output_audio.delta":
                first_pcm.set()

        self.ns["iter_llm_sentences"] = model
        self.ns["synth"] = synth
        await asyncio.wait_for(self.ns["run_turn"](SimpleNamespace(send=send), b"input", "", history), 2)
        self.assertEqual(voiced, ["Мідний чайник кипить.", "Вікно відчинене."])
        self.assertEqual([m["type"] for m in wire], ["response.created",
                         "response.output_audio.delta", "response.output_audio.delta",
                         "response.output_audio.done", "response.done"])
        self.assertEqual(history[-1]["content"], "Мідний чайник кипить. Вікно відчинене.")
        self.assertTrue(any("first_pcm_sent=" in line for line in self.logs))
        self.assertTrue(any("stt_done=" in line for line in self.logs))

    async def test_voice_command_still_follows_its_confirmation_audio(self):
        wire = []
        self.ns["voice_commands"] = SimpleNamespace(match=lambda *args: SimpleNamespace(
            args={"station": 1}, name="radio.station", reply=lambda n: "Вмикаю."),
            reminder_query_scope=lambda text: None)

        async def send(raw):
            wire.append(json.loads(raw)["type"])

        history = []
        await self.ns["run_turn"](SimpleNamespace(send=send), b"input", "", history)
        self.assertEqual(wire, ["response.created", "response.output_audio.delta",
                               "device.command", "response.output_audio.done", "response.done"])
        self.assertEqual(history[-1]["content"], "Вмикаю.")

    async def test_farewell_suppresses_followup_before_audio_even_if_tts_fails(self):
        import voice_commands
        for fail in (False, True):
            with self.subTest(tts_fails=fail):
                ns, _ = load_server_functions()
                wire, resets, spoken = [], [], []
                ns['voice_commands'] = voice_commands
                ns['transcribe'] = lambda pcm, **kwargs: ('Пока, Бендер!', 'ru', 1, True)
                ns['grok_break_chain'] = resets.append
                def synth(text):
                    spoken.append(text)
                    if fail and len(spoken) == 1:
                        raise RuntimeError('TTS unavailable')
                    return b'\x01\x00' * 300
                async def send(raw): wire.append(json.loads(raw))
                ns['synth'] = synth
                history = []
                await ns['run_turn'](SimpleNamespace(send=send), b'input', '', history)
                self.assertEqual(wire[1], {'type': 'device.command', 'name': 'conversation.end', 'args': {}})
                self.assertEqual(sum(m['type'] == 'device.command' for m in wire), 1)
                self.assertEqual(wire[-1]['type'], 'response.done')
                self.assertIn('response.output_audio.delta', [m['type'] for m in wire])
                self.assertEqual(resets, ['conversation ended'])
                if not fail:
                    self.assertEqual(history[-1]['content'], spoken[0])

    async def test_asr_miss_does_not_pollute_history(self):
        self.ns["transcribe"] = lambda pcm, **kwargs: ("", "uk", 0, False)
        wire = []

        async def send(raw):
            wire.append(json.loads(raw)["type"])

        history = []
        await self.ns["run_turn"](SimpleNamespace(send=send), b"input", "", history)
        self.assertEqual(history, [])
        self.assertEqual(wire[-1], "response.done")

    async def test_followup_noise_closes_silently_without_history_or_models(self):
        for text in ('', 'нерозбірливий шум'):
            with self.subTest(text=text):
                self.ns['transcribe'] = lambda pcm, **kwargs: (text, 'uk', 0, False)
                def forbidden(*args):
                    self.fail('Rejected follow-up must not invoke speech, memory or LLM')
                for name in ('synth', 'handle_personal_command', 'iter_llm_sentences'):
                    self.ns[name] = forbidden
                wire = []
                async def send(raw): wire.append(json.loads(raw))
                history = [{'role': 'user', 'content': 'Як справи?'}]
                before = list(history)
                await self.ns['run_turn'](SimpleNamespace(send=send), b'noise', '', history, followup=True)
                self.assertEqual(history, before)
                self.assertEqual(wire, [
                    {'type': 'response.created'},
                    {'type': 'device.command', 'name': 'conversation.end', 'args': {}},
                    {'type': 'response.output_audio.done'}, {'type': 'response.done'}])

    async def test_uncertain_nonempty_asr_only_asks_to_repeat(self):
        self.ns["transcribe"] = lambda pcm, **kwargs: ("А то я буду взять рапунт на верхнюю школу", "ru", 1, False)
        def forbidden(*args):
            self.fail("Uncertain speech must not reach memory, commands or the LLM")
        for name in ("handle_personal_command", "favorite_voice_command", "iter_llm_sentences"):
            self.ns[name] = forbidden
        voiced, wire = [], []
        def synth(text):
            voiced.append(text)
            return b"\x01\x00" * 300
        async def send(raw):
            wire.append(json.loads(raw)["type"])
        self.ns["synth"] = synth
        history = [{"role": "user", "content": "Привет"}]
        await self.ns["run_turn"](SimpleNamespace(send=send), b"input", "", history)
        self.assertEqual(voiced, ["Не розчув."])
        self.assertEqual(history, [{"role": "user", "content": "Привет"}])
        self.assertEqual(wire[-1], "response.done")

    async def test_minute_of_pcm_across_sentences_keeps_bounded_lead_and_byte_order(self):
        now = 0.0
        received = bytearray()

        async def sleep(delay):
            nonlocal now
            now += delay

        pacer = PcmPacer(clock=lambda: now, sleep=sleep)

        async def send(raw):
            received.extend(base64.b64decode(json.loads(raw)["delta"]))
            self.assertLessEqual(len(received) / 48000 - now, 0.500001)

        # Three 20-second sentences; the media clock must not restart per phrase.
        pcm = bytes(range(256)) * 3750
        for _ in range(3):
            await self.ns["send_pcm_deltas"](SimpleNamespace(send=send), pcm, pacer=pacer)
        self.assertEqual(received, pcm * 3)
        self.assertAlmostEqual(now, 59.5, places=6)

    async def test_malformed_pcm_is_rejected_before_transport(self):
        async def send(raw):
            self.fail("Malformed PCM should not be sent")

        with self.assertRaises(ValueError):
            await self.ns["send_pcm_deltas"](SimpleNamespace(send=send), b"\x01")


class PacerTests(unittest.IsolatedAsyncioTestCase):
    async def test_initial_audio_has_no_added_wait(self):
        waits = []

        async def sleep(delay):
            waits.append(delay)

        pacer = PcmPacer(clock=lambda: 100.0, sleep=sleep)
        for _ in range(4):
            await pacer.wait(4800)
        self.assertEqual(waits, [])

    async def test_synthesis_gap_does_not_accumulate_catchup_burst(self):
        now = 0.0

        async def sleep(delay):
            nonlocal now
            now += delay

        pacer = PcmPacer(clock=lambda: now, sleep=sleep)
        for _ in range(30):
            await pacer.wait(4800)
        now += 10
        before = now
        for _ in range(10):
            await pacer.wait(4800)
        self.assertAlmostEqual(now - before, 0.5)

    async def test_partial_sample_is_rejected(self):
        with self.assertRaises(ValueError):
            await PcmPacer().wait(3)


if __name__ == "__main__":
    unittest.main()

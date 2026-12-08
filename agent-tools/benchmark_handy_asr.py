"""Offline comparison on held-out device recordings; never modifies the live server.

Run with artifacts/handy-asr/.venv/Scripts/python.exe.
Handy engine: transcribe.cpp 0.4.1, Parakeet V3 Q8_0, explicit CUDA.
Baseline: actual server.transcribe(..., verify_wake=True), CUDA turbo.
No model requests, audio uploads, playback, or chat writes.
"""
import gc
import hashlib
import json
import os
from pathlib import Path
import statistics
import sys
import time
import wave

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'artifacts/handy-asr'
SERVER = ROOT / 'BendeRadio/examples/BenderRealtime/local_server'
DATA = ROOT / 'artifacts/wake-training/dataset-v6'
os.environ['TRANSCRIBE_NATIVE_PROVIDER'] = 'cu12'
sys.path.insert(0, str(SERVER))


def main():
    import numpy as np
    import server
    from asr_audio import pcm16_for_asr
    from voice_commands import validated_wake_question
    log = (OUT / ('ukrainian-benchmark.log' if '--ukrainian' in sys.argv else 'benchmark.log')).open('w', encoding='utf-8')
    server.log = lambda msg: (log.write(str(msg) + '\n'), log.flush())
    sources = json.loads((DATA / 'manifest.json').read_text(encoding='utf-8'))['sources']
    ukrainian = '--ukrainian' in sys.argv
    if ukrainian:
        reference = json.loads((ROOT / 'artifacts/voice-latency-20261011/pitch-cached/results.json').read_text(encoding='utf-8'))
        sources = [{'source': 'real', 'split': 'test', 'label': 'uk_synthetic',
                    'id': f"uk_{r['phrase']}", 'audio': str(ROOT / r['wav']), 'reference': r['text']}
                   for r in reference['rows'] if r['round'] == 0]
    clips = []
    for source in sources:
        if source['source'] != 'real' or source['split'] != 'test':
            continue
        path = DATA / source['audio']
        with wave.open(str(path)) as w:
            assert w.getnchannels() == 1 and w.getsampwidth() == 2
            rate = w.getframerate()
            pcm = w.readframes(w.getnframes())
        # Match the deployed 24 kHz transport, then the server's frontend.
        if rate != server.IN_RATE:
            from scipy.signal import resample_poly
            from math import gcd
            divisor = gcd(rate, server.IN_RATE)
            x = resample_poly(np.frombuffer(pcm, dtype='<i2').astype(np.float32),
                              server.IN_RATE // divisor, rate // divisor)
            pcm = np.clip(np.round(x), -32768, 32767).astype('<i2').tobytes()
        clips.append((source, pcm, server._pcm_for_whisper(pcm)))
    results = {'dataset': 'existing Holos+RVC synthetic Ukrainian speech' if ukrainian else str(DATA.relative_to(ROOT)), 'count': len(clips),
               'notes': 'Synthetic speech smoke test, NOT user microphone quality.' if ukrainian else 'Held-out real wake calls and background, NOT a general Ukrainian WER evaluation.',
               'rows': [], 'summary': {}}
    def save():
        (OUT / ('ukrainian-results.json' if ukrainian else 'results.json')).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8')
    def record(engine, source, text, elapsed, trusted=True):
        results['rows'].append({'engine': engine, 'id': source['id'], 'label': source['label'],
            'text': text, 'reference': source.get('reference'), 'ms': round(elapsed * 1000, 2), 'trusted': trusted,
            'wake_accepted': bool(trusted and validated_wake_question(text) is not None)})
        save()
    # Warmup excluded from measured runs. Record loading separately.
    start = time.perf_counter()
    server.load_whisper()
    assert server.whisper_device == 'cuda', 'Baseline silently fell back to CPU'
    results['whisper_model'] = server.whisper_name
    results['whisper_load_s'] = time.perf_counter() - start
    server.transcribe(clips[0][1], verify_wake=not ukrainian)
    for source, pcm, audio in clips:
        start = time.perf_counter()
        text, lang, p, trusted = server.transcribe(pcm, verify_wake=not ukrainian)
        record('whisper', source, text, time.perf_counter() - start, trusted)
    if ukrainian:
        # Control for the live server trying Russian before Ukrainian.
        server.ASR_LANGS = ('uk',)
        for source, pcm, audio in clips:
            start = time.perf_counter()
            text, lang, p, trusted = server.transcribe(pcm, verify_wake=False)
            record('whisper_uk', source, text, time.perf_counter() - start, trusted)
    server.whisper_model = None
    gc.collect()
    import transcribe_cpp
    model_path = OUT / 'parakeet-v3-Q8_0.gguf'
    results['parakeet_sha256'] = hashlib.file_digest(model_path.open('rb'), 'sha256').hexdigest()
    start = time.perf_counter()
    with transcribe_cpp.Model(str(model_path), backend='cuda') as model:
        results['parakeet_load_s'] = time.perf_counter() - start
        results['parakeet_device'] = str(model.device)
        with model.session() as session:
            session.run(clips[0][2])
            for source, pcm, audio in clips:
                start = time.perf_counter()
                result = session.run(audio)
                record('parakeet', source, result.text, time.perf_counter() - start)
    for engine in (('whisper', 'whisper_uk', 'parakeet') if ukrainian else ('whisper', 'parakeet')):
        rows = [r for r in results['rows'] if r['engine'] == engine]
        positive = [r for r in rows if r['label'] != 'negative']
        negative = [r for r in rows if r['label'] == 'negative']
        times = sorted(r['ms'] for r in rows)
        results['summary'][engine] = {
            'median_ms': statistics.median(times), 'p95_ms': times[int(.95*(len(times)-1))],
            'wake_hits': sum(r['wake_accepted'] for r in positive), 'wake_total': len(positive),
            'false_wakes': sum(r['wake_accepted'] for r in negative), 'negative_total': len(negative)}
        if ukrainian:
            results['summary'][engine] = {'median_ms': statistics.median(times), 'count': len(rows)}
    save()
    print(json.dumps(results['summary'], indent=2), flush=True)


if __name__ == '__main__':
    main()

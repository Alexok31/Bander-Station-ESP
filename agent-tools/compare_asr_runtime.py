"""Compare installed ASR backends through production filters on saved audio."""
import json
import math
import os
from pathlib import Path
import statistics
import sys
import time
import wave

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / 'BendeRadio/examples/BenderRealtime/local_server'
OUT = ROOT / 'artifacts/handy-asr/runtime-comparison.json'
os.environ.setdefault('TRANSCRIBE_NATIVE_PROVIDER', 'cu12')
sys.path.insert(0, str(SERVER))


def main():
    import numpy as np
    from scipy.signal import resample_poly
    import server
    from voice_commands import validated_wake_question

    log = OUT.with_suffix('.log').open('w', encoding='utf-8')
    def capture(message):
        log.write(str(message) + '\n')
        log.flush()
        if '[ASR/fallback]' in str(message):
            raise RuntimeError(message)
    server.log = capture
    dataset = ROOT / 'artifacts/wake-training/dataset-v6'
    sources = [s for s in json.loads((dataset / 'manifest.json').read_text(encoding='utf-8'))['sources']
               if s['source'] == 'real' and s['split'] == 'test']
    sources = [dict(s, path=dataset / s['audio'], group='device') for s in sources]
    synthetic = json.loads((ROOT / 'artifacts/voice-latency-20261011/pitch-cached/results.json').read_text(encoding='utf-8'))
    sources += [dict(id='uk_' + str(s['phrase']), path=ROOT / s['wav'],
                     reference=s['text'], label='synthetic', group='synthetic_uk')
                for s in synthetic['rows'] if s['round'] == 0]
    clips = []
    for source in sources:
        with wave.open(str(source['path'])) as wav:
            assert wav.getnchannels() == 1 and wav.getsampwidth() == 2
            rate = wav.getframerate()
            pcm = wav.readframes(wav.getnframes())
        if rate != server.IN_RATE:
            divisor = math.gcd(rate, server.IN_RATE)
            audio = resample_poly(np.frombuffer(pcm, dtype='<i2').astype(np.float32),
                                  server.IN_RATE // divisor, rate // divisor)
            pcm = np.clip(np.round(audio), -32768, 32767).astype('<i2').tobytes()
        clips.append((source, pcm))
    results = {'notes': 'Production ASR including VAD and filtering; two warm rounds. '
               'Device clips are wake calls/background, Ukrainian clips are synthetic, not general speech accuracy.',
               'rows': [], 'summary': {}}
    server.load_whisper()
    assert server.whisper_device == 'cuda'
    results['whisper_model'] = server.whisper_name
    warm = next(pcm for s, pcm in clips if s['label'] != 'negative')
    for backend in ('whisper', 'parakeet'):
        server.select_asr_backend(backend)
        start = time.perf_counter()
        server.transcribe(warm, verify_wake=True)
        results[backend + '_warmup_ms'] = round((time.perf_counter() - start) * 1000, 1)
    # Reverse engine order on the second round to reduce ordering bias.
    for round_no, engines in enumerate((('whisper', 'parakeet'), ('parakeet', 'whisper'))):
        for backend in engines:
            server.select_asr_backend(backend)
            for source, pcm in clips:
                start = time.perf_counter()
                text, language, confidence, trusted = server.transcribe(pcm, verify_wake=source['group'] == 'device')
                elapsed = (time.perf_counter() - start) * 1000
                results['rows'].append(dict(engine=backend, round=round_no, id=source['id'],
                    group=source['group'], label=source['label'], reference=source.get('reference'),
                    text=text, ms=round(elapsed, 2), trusted=trusted,
                    wake_accepted=trusted and validated_wake_question(text) is not None))
            OUT.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8')
            print(f'round {round_no + 1}: {backend} completed {len(clips)} clips', flush=True)
    for backend in ('whisper', 'parakeet'):
        for group in ('device', 'synthetic_uk'):
            rows = [r for r in results['rows'] if r['engine'] == backend and r['group'] == group]
            times = sorted(r['ms'] for r in rows)
            stats = dict(median_ms=round(statistics.median(times), 1),
                         p95_ms=times[math.ceil(.95 * len(times)) - 1], runs=len(rows))
            if group == 'device':
                # Accuracy counts unique clips using the first measured round.
                positive = [r for r in rows if r['round'] == 0 and r['label'] != 'negative']
                negative = [r for r in rows if r['round'] == 0 and r['label'] == 'negative']
                stats.update(wake_hits=sum(r['wake_accepted'] for r in positive), wake_total=len(positive),
                             false_wakes=sum(r['wake_accepted'] for r in negative), negative_total=len(negative))
            results['summary'][backend + '/' + group] = stats
    OUT.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(results['summary'], ensure_ascii=False, indent=2), flush=True)


if __name__ == '__main__':
    main()

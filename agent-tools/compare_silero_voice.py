"""Offline Holos / Silero audition using existing stress and RVC settings.

Run with server Python; --silero-worker is run by Applio Python (has torch).
No live configuration, server or device state is modified.
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import wave

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'artifacts/silero-comparison'
SERVER = ROOT / 'BendeRadio/examples/BenderRealtime/local_server'
PHRASES = [
    'Повтори, будь ласка, останнє слово. Невже ти не бачиш цю картинку?',
    'Мої справи чудові, якщо не рахувати катастрофічної нестачі пива.',
    'Та годі вже! Поцілуй мій блискучий металевий зад. Я тобі не енциклопедія!',
]


def save(name, pcm):
    with wave.open(str(OUT / name), 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(pcm)


def silero_worker():
    import torch
    import numpy as np
    torch.set_num_threads(4)
    torch.set_grad_enabled(False)
    device = torch.device('cuda' if torch.cuda.is_available() else 'cpu')
    model = torch.package.PackageImporter(str(OUT / 'v5_cis_base_nostress.pt')).load_pickle('tts_models', 'model')
    model.to(device)
    texts = json.loads((OUT / 'prepared.json').read_text(encoding='utf-8'))
    rows = []
    for speaker in ('ukr_igor', 'ukr_roman'):
        assert speaker in model.speakers, speaker
        for i in [-1, 0, 1, 2]:
            # Server uses acute AFTER vowel; Silero uses plus BEFORE vowel.
            text = re.sub(r'([аеєиіїоуюя])\u0301', r'+\1', texts[max(i, 0)])
            if device.type == 'cuda':
                torch.cuda.synchronize()
            start = time.perf_counter()
            audio = model.apply_tts(text=text, speaker=speaker, sample_rate=24000)
            audio = audio.detach().cpu().numpy()
            elapsed = (time.perf_counter() - start) * 1000
            if i < 0:
                continue
            pcm = np.clip(np.rint(audio * 32767), -32767, 32767).astype(np.int16).tobytes()
            name = f'{speaker}_{i}_raw.wav'
            save(name, pcm)
            rows.append(dict(speaker=speaker, phrase=i, text=text, tts_ms=elapsed, raw=name))
            print(speaker, i, round(elapsed), 'ms', flush=True)
    (OUT / 'silero.json').write_text(json.dumps(dict(device=str(device), rows=rows), ensure_ascii=False, indent=2), encoding='utf-8')


def main():
    import numpy as np
    OUT.mkdir(parents=True, exist_ok=True)
    for k, v in {'RVC_ENABLE': '1', 'RVC_PITCH': '-3', 'RVC_INDEX_RATE': '0.55',
                 'RVC_RMS': '0.75', 'RVC_PROTECT': '0.33',
                 'RVC_PTH': 'voice_clone/models/bender.pth',
                 'RVC_INDEX': 'voice_clone/models/bender.index',
                 'STANZA_RESOURCES_DIR': 'A:/stanza_resources'}.items():
        os.environ.setdefault(k, v)
    sys.path.insert(0, str(SERVER))
    import server
    log = (OUT / 'comparison.log').open('w', encoding='utf-8')
    def logger(msg):
        log.write(str(msg) + '\n')
        log.flush()
    server.log = logger
    try:
        server.load_stress_words()
        server.load_uk_stress()
        prepared = [server.piper_ready_uk(t) for t in PHRASES]
        (OUT / 'prepared.json').write_text(json.dumps(prepared, ensure_ascii=False, indent=2), encoding='utf-8')
        print('Stress prepared', flush=True)
        subprocess.run([server.rvc_convert.config()['python'], str(Path(__file__).resolve()), '--silero-worker'], check=True, timeout=240)
        silero = json.loads((OUT / 'silero.json').read_text(encoding='utf-8'))
        server.load_holos()
        assert server.holos_voice is not None
        # Warm both Holos and the dedicated RVC worker before timing.
        warm = server.holos_voice.synthesize(prepared[0]).tobytes()
        server.rvc_convert.convert_pcm(warm, 24000)
        rows = []
        for i, text in enumerate(prepared):
            start = time.perf_counter()
            pieces = []
            units = server._clause_units(text) or [text]
            for j, unit in enumerate(units):
                pieces.append(server.holos_voice.synthesize(unit))
                if j < len(units) - 1:
                    pieces.append(np.zeros(server._pause_samples(unit, 24000), dtype=np.int16))
            pcm = np.concatenate(pieces).tobytes()
            elapsed = (time.perf_counter() - start) * 1000
            name = f'holos_{i}_raw.wav'
            save(name, pcm)
            rows.append(dict(speaker='holos', phrase=i, text=text, tts_ms=elapsed, raw=name))
        rows += silero['rows']
        previews = {}
        raw_previews = {}
        for row in rows:
            with wave.open(str(OUT / row['raw']), 'rb') as w:
                pcm = w.readframes(w.getnframes())
            start = time.perf_counter()
            converted = server.rvc_convert.convert_pcm(pcm, 24000)
            row['rvc_ms'] = (time.perf_counter() - start) * 1000
            converted = server._trim_pcm_silence(converted, 24000)
            samples = np.frombuffer(converted, dtype=np.int16).astype(np.int32)
            assert samples.size and np.max(np.abs(samples)) > 0, row
            row['seconds'] = samples.size / 24000
            row['clipped_fraction'] = float(np.mean(np.abs(samples) >= 32767))
            row['total_ms'] = row['tts_ms'] + row['rvc_ms']
            row['wav'] = f"{row['speaker']}_{row['phrase']}_rvc.wav"
            save(row['wav'], converted)
            previews.setdefault(row['speaker'], []).append(converted)
            raw_previews.setdefault(row['speaker'], []).append(pcm)
            print(row['speaker'], row['phrase'], round(row['total_ms']), 'ms with RVC', flush=True)
        for label, clips in previews.items():
            save(label + '_rvc_preview.wav', (b'\0\0' * 18000).join(clips))
            save(label + '_raw_preview.wav', (b'\0\0' * 18000).join(raw_previews[label]))
        result = dict(phrases=PHRASES, silero_device=silero['device'], holos_device='cpu',
                      holos_speaker=server.HOLOS_SPEAKER, holos_speed=server.HOLOS_SPEED,
                      holos_delivery=server.HOLOS_DELIVERY, rvc_pitch=os.environ['RVC_PITCH'],
                      timing_note='Warm synthesis + RVC only; excludes shared stress preprocessing, ASR, LLM and network. Three different phrases, one measured run each.', rows=rows)
        (OUT / 'results.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    finally:
        for module in (server.rvc_convert, server.stress_convert):
            proc = module._proc
            if proc is not None:
                try:
                    proc.communicate('{"cmd":"quit"}\n', timeout=5)
                except Exception:
                    proc.kill()
                    proc.wait(timeout=5)
        log.close()


if __name__ == '__main__':
    silero_worker() if '--silero-worker' in sys.argv else main()

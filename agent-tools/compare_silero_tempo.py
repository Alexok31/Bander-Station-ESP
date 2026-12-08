"""Roman SSML fast/medium-pitch audition; leaves live voice unchanged."""
import json
import os
import re
import subprocess
import sys
import time
import wave
from pathlib import Path
from xml.sax.saxutils import escape

from compare_silero_voice import OUT, SERVER, save


def generate():
    import numpy as np
    import torch
    torch.set_num_threads(4)
    torch.set_grad_enabled(False)
    device = torch.device('cuda' if torch.cuda.is_available() else 'cpu')
    model = torch.package.PackageImporter(str(OUT / 'v5_cis_base_nostress.pt')).load_pickle('tts_models', 'model')
    model.to(device)
    texts = json.loads((OUT / 'prepared.json').read_text(encoding='utf-8'))
    rows = []
    for i in [-1, *range(len(texts))]:
        text = re.sub(r'([аеєиіїоуюя])\u0301', r'+\1', texts[max(i, 0)])
        ssml = '<speak><prosody rate="fast" pitch="medium">' + escape(text) + '</prosody></speak>'
        if device.type == 'cuda':
            torch.cuda.synchronize()
        start = time.perf_counter()
        audio = model.apply_tts(ssml_text=ssml, speaker='ukr_roman', sample_rate=24000).detach().cpu().numpy()
        elapsed = (time.perf_counter() - start) * 1000
        if i < 0:
            continue
        pcm = np.clip(np.rint(audio * 32767), -32767, 32767).astype(np.int16).tobytes()
        name = f'ukr_roman_fast_{i}_raw.wav'
        save(name, pcm)
        rows.append(dict(phrase=i, ssml=ssml, raw=name, tts_ms=elapsed))
    (OUT / 'roman_fast_raw.json').write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding='utf-8')
    print('Roman fast generated', flush=True)


def main():
    import numpy as np
    for k, v in {'RVC_ENABLE': '1', 'RVC_PITCH': '-3', 'RVC_INDEX_RATE': '0.55',
                 'RVC_RMS': '0.75', 'RVC_PROTECT': '0.33',
                 'RVC_PTH': 'voice_clone/models/bender.pth',
                 'RVC_INDEX': 'voice_clone/models/bender.index'}.items():
        os.environ.setdefault(k, v)
    sys.path.insert(0, str(SERVER))
    import server
    server.log = lambda msg: None
    subprocess.run([server.rvc_convert.config()['python'], str(Path(__file__).resolve()), '--generate'], check=True, timeout=180)
    rows = json.loads((OUT / 'roman_fast_raw.json').read_text(encoding='utf-8'))
    clips = []
    try:
        for row in rows:
            with wave.open(str(OUT / row['raw']), 'rb') as w:
                pcm = w.readframes(w.getnframes())
            if not clips:
                server.rvc_convert.convert_pcm(pcm, 24000)  # exclude worker warmup
            start = time.perf_counter()
            converted = server.rvc_convert.convert_pcm(pcm, 24000)
            row['rvc_ms'] = (time.perf_counter() - start) * 1000
            converted = server._trim_pcm_silence(converted, 24000)
            samples = np.frombuffer(converted, dtype=np.int16).astype(np.int32)
            assert samples.size and np.max(np.abs(samples)) > 0
            row['clipped_fraction'] = float(np.mean(np.abs(samples) >= 32767))
            row['seconds'] = samples.size / 24000
            save(f"ukr_roman_fast_{row['phrase']}_rvc.wav", converted)
            clips.append(converted)
            print('phrase', row['phrase'], 'seconds', round(row['seconds'], 2), flush=True)
        save('ukr_roman_fast_rvc_preview.wav', (b'\0\0' * 18000).join(clips))
        (OUT / 'roman_fast_results.json').write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding='utf-8')
    finally:
        proc = server.rvc_convert._proc
        if proc is not None:
            try:
                proc.communicate('{"cmd":"quit"}\n', timeout=5)
            except Exception:
                proc.kill()
                proc.wait(timeout=5)


if __name__ == '__main__':
    generate() if '--generate' in sys.argv else main()

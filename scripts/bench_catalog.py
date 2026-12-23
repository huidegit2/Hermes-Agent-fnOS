"""Local Linux microbenchmark; no downloads, API calls or access to a real profile."""
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time


def rss_kib():
    return int(Path('/proc/self/statm').read_text().split()[1]) * os.sysconf('SC_PAGE_SIZE') // 1024


def sample(mode, path):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/server'))
    import portal_native as bridge
    before = rss_kib()
    start = time.perf_counter()
    if mode == 'native':
        extension = bridge.load_extension()
        if extension is None:
            raise SystemExit('Set HERMES_APP_DIR to the output of build_native.sh')
        registry = bridge._Registry(extension, path)
    else:
        with path.open(encoding='utf-8-sig') as stream:
            registry = json.load(stream)
    load = time.perf_counter() - start
    rss = rss_kib() - before
    models = registry['p10']['models']
    start = time.perf_counter()
    checksum = sum(models[f'm{i % 500}']['limit']['context'] for i in range(10000))
    query = time.perf_counter() - start
    assert checksum == 1280000000
    print(json.dumps([load * 1000, rss / 1024, query * 100]))


def main():
    if len(sys.argv) == 3:
        sample(sys.argv[1], Path(sys.argv[2]))
        return
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / 'catalog.json'
        models = {f'm{i}': {'id': f'm{i}', 'name': f'Model {i}', 'tool_call': True,
                           'limit': {'context': 128000, 'output': 8192},
                           'modalities': {'input': ['text', 'image'], 'output': ['text']},
                           'cost': {'input': 1.5, 'output': 4.5}, 'reasoning': True,
                           'release_date': '2026-01-01'} for i in range(500)}
        with path.open('w') as out:
            json.dump({f'p{i}': {'models': models} for i in range(60)}, out, separators=(',', ':'))
        print(f'{path.stat().st_size / 2**20:.2f} MiB, 30,000 synthetic records; median of 5 isolated processes')
        results = {'python': [], 'native': []}
        for _ in range(5):
            for mode, rows in results.items():
                rows.append(json.loads(subprocess.check_output([sys.executable, '-I', __file__, mode, str(path)])))
        for mode, rows in results.items():
            load, mem, lookup = map(statistics.median, zip(*rows))
            print(f'{mode}: load={load:.2f} ms, RSS delta={mem:.2f} MiB, exact lookup={lookup:.2f} us')


if __name__ == '__main__':
    main()

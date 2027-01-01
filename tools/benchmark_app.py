"""Headless UI timings with synthetic completed downloads, no real user state."""
import argparse
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', default='.')
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    sys.path.insert(0, str(Path(args.root).resolve()))
    import psutil
    from PySide6.QtWidgets import QApplication
    from main import MainWindow
    from manager import Manager, Job
    app = QApplication([])
    app.setStyle('Fusion')
    proc = psutil.Process()
    def ms(action, reps=1):
        values = []
        for _ in range(reps):
            t = time.perf_counter()
            action()
            app.processEvents()
            values.append((time.perf_counter() - t) * 1000)
        return round(statistics.median(values), 3)
    result = {}
    for n in (1000, 10000):
        with tempfile.TemporaryDirectory() as tmp:
            m = Manager(tmp)
            m.settings.folder = tmp
            m.jobs = {str(i): Job(str(i), f'https://example.org/sample-{i}.zip',
                                  str(Path(tmp) / f'sample-{i}.zip'), 'Other',
                                  status='Completed', received=100, total=100)
                      for i in range(n)}
            t = time.perf_counter()
            w = MainWindow(m, preview=True)
            w.show()
            app.processEvents()
            metrics = dict(open_ms=round((time.perf_counter()-t)*1000, 2))
            metrics['rss_mib'] = round(proc.memory_info().rss / 1048576, 1)
            metrics['tick_ms'] = ms(w.tick, 9)
            metrics['lookup_ms'] = ms(lambda: m.check_duplicates([m.jobs['0'].url]), 7)
            metrics['save_ms'] = ms(m.changed, 3)
            metrics['filter_roundtrip_ms'] = ms(lambda: (w.search.setText('sample-903.zip'), w.search.clear()), 3)
            w.hide()
            metrics['hidden_tick_ms'] = ms(w.tick, 7)
            w.close()
            m.close()
            app.processEvents()
            print(n, metrics, flush=True)
            result[n] = metrics
    Path(args.output).write_text(json.dumps(result, indent=2), encoding='utf-8')

if __name__ == '__main__':
    main()

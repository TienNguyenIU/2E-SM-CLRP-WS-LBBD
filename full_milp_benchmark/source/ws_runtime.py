from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
import shutil
import threading
import time
from pathlib import Path
from datetime import datetime, timezone
from importlib.metadata import version, PackageNotFoundError


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def source_environment(root):
    root = Path(root)
    paths = [*root.glob('*.py'), *root.glob('*.ps1'), *root.glob('source/*.py'),
             *root.glob('config/*.cfg'), *root.glob('tools/*.py'),
             *root.glob('tools/*.ps1'), root / 'requirements.txt']
    hashes = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in sorted(set(paths)) if p.is_file()}
    versions = {}
    for name in ('gurobipy', 'numpy', 'psutil'):
        try:
            versions[name] = version(name)
        except PackageNotFoundError:
            versions[name] = None
    try:
        import psutil
        hardware = {'physical_cores': psutil.cpu_count(logical=False),
                    'total_ram_bytes': psutil.virtual_memory().total}
    except Exception:
        hardware = {'physical_cores': None, 'total_ram_bytes': None}
    return {**hardware, 'source_hashes': hashes,
            'source_sha256': hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest(),
            'python': sys.version, 'python_executable': sys.executable,
            'platform': platform.platform(), 'processor': platform.processor(),
            'logical_cpus': os.cpu_count(), 'packages': versions}


def claim_run_dir(path):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    if any((path / f).exists() for f in ('manifest.json', 'result.json', 'best_incumbent.json', 'progress.json')):
        raise FileExistsError(f'Output already contains a run: {path}; choose a new --output')
    with (path / 'run_started.json').open('x', encoding='utf-8') as handle:
        json.dump({'pid': os.getpid(), 'started_utc': utc_now()}, handle)
        handle.flush()
        os.fsync(handle.fileno())


def resource_sample():
    try:
        import psutil
        root = psutil.Process()
        rss = 0; count = 0; cpu_seconds = 0.
        for proc in [root, *root.children(recursive=True)]:
            try:
                rss += proc.memory_info().rss
                cpu = proc.cpu_times()
                cpu_seconds += cpu.user + cpu.system
                count += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        return {'processes_sampled': count, 'tree_rss_bytes': rss,
                'live_tree_cpu_seconds': cpu_seconds,
                'system_available_bytes': psutil.virtual_memory().available}
    except Exception:
        return {'processes_sampled': None, 'tree_rss_bytes': None,
                'live_tree_cpu_seconds': None, 'system_available_bytes': None}


class Heartbeat:
    def __init__(self, path, snapshot, write, interval=30.):
        self.path = Path(path); self.snapshot = snapshot; self.write = write
        self.interval = interval; self.stop_event = threading.Event(); self.peak_rss = None
        self.thread = threading.Thread(target=self._loop, name='ws-heartbeat', daemon=True)

    def emit(self, status='RUNNING'):
        try:
            sample = resource_sample()
            rss = sample['tree_rss_bytes']
            if rss is not None:
                self.peak_rss = max(self.peak_rss or 0, rss)
            payload = {**self.snapshot(), **sample, 'pid': os.getpid(),
                       'output_disk_free_bytes': shutil.disk_usage(self.path.parent).free,
                       'heartbeat_utc': utc_now(), 'status': status,
                       'sampled_peak_tree_rss_bytes': self.peak_rss,
                       'note': 'Heartbeat means process alive, not proof of solver progress.'}
            self.write(self.path, payload)
            with self.path.with_name('resource_history.jsonl').open('a', encoding='utf-8') as handle:
                handle.write(json.dumps(payload, allow_nan=False)+'\n')
                handle.flush()
        except Exception as exc:
            print(f'[HEARTBEAT_WARNING] {exc!r}', flush=True)

    def _loop(self):
        while not self.stop_event.wait(self.interval):
            self.emit()

    def start(self):
        self.emit(); self.thread.start()

    def close(self, status):
        self.stop_event.set(); self.thread.join(timeout=25.)
        if not self.thread.is_alive():
            self.emit(status)

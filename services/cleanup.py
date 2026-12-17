from __future__ import annotations

import shutil
from pathlib import Path


class CacheCleaner:
    def __init__(self, cache_dir, max_gb, min_free_gb):
        self.cache_dir = Path(cache_dir)
        self.max_bytes = max_gb * 1024**3
        self.min_free = min_free_gb * 1024**3

    def cleanup(self) -> int:
        if not self.cache_dir.exists():
            return 0
        entries: list[tuple[Path, int, float]] = []
        for p in self.cache_dir.rglob("*"):
            try:
                if not p.is_file():
                    continue
                st = p.stat()
                entries.append((p, st.st_size, st.st_mtime))
            except OSError:
                continue

        total = sum(size for _, size, _ in entries)
        free = shutil.disk_usage(self.cache_dir).free
        if total <= self.max_bytes and free >= self.min_free:
            return 0

        removed = 0
        for p, size, _ in sorted(entries, key=lambda item: item[2]):
            try:
                p.unlink()
                removed += size
                total -= size
            except OSError:
                pass
            if total <= self.max_bytes and free + removed >= self.min_free:
                break
        return removed

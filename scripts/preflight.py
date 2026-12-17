from __future__ import annotations

import importlib
import importlib.util
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MODS = [
    "config",
    "logging_setup",
    "assistants.worker",
    "core.assistant_manager",
    "core.locks",
    "core.player_registry",
    "core.player_supervisor",
    "database.database",
    "database.repository",
    "music.queue",
    "music.resolver",
    "music.player",
    "services.admin",
    "services.broadcast",
    "services.cleanup",
    "services.monitoring",
    "services.scheduler",
    "services.statistics",
    "telegram.commands",
    "telegram.callbacks",
    "web.auth",
    "web.app",
    "bot",
]


def main() -> int:
    failed: list[tuple[str, Exception]] = []
    for mod in MODS:
        try:
            importlib.import_module(mod)
        except Exception as exc:
            failed.append((mod, exc))

    if failed:
        print("Python imports: FAILED")
        for mod, exc in failed:
            print(f"  - {mod}: {type(exc).__name__}: {exc}")
        return 1

    print("Python imports: OK")
    print("FFmpeg:", shutil.which("ffmpeg") or "NOT FOUND (required at runtime)")
    print("FFprobe:", shutil.which("ffprobe") or "NOT FOUND (required at runtime)")

    sibling = Path(sys.executable).parent / ("yt-dlp.exe" if sys.platform == "win32" else "yt-dlp")
    ytdlp_bin = str(sibling) if sibling.is_file() else shutil.which("yt-dlp")
    if importlib.util.find_spec("yt_dlp") is not None:
        import yt_dlp

        version = getattr(getattr(yt_dlp, "version", None), "__version__", "unknown")
        print(f"yt-dlp module: OK ({version})")
    else:
        print("yt-dlp module: NOT FOUND")
    print("yt-dlp CLI:", ytdlp_bin or "NOT FOUND (will use python -m yt_dlp)")

    js_runtimes = [rt for rt in ("deno", "node") if shutil.which(rt)]
    print("JS runtime:", ", ".join(js_runtimes) if js_runtimes else "NOT FOUND (optional for yt-dlp YouTube)")
    print("Preflight complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

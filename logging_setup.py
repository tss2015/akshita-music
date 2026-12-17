import logging
import os


def setup_logging(level: str = "INFO") -> None:
    os.makedirs("logs", exist_ok=True)
    level_name = (level or "INFO").strip().upper()
    resolved = getattr(logging, level_name, logging.INFO)
    if not isinstance(resolved, int):
        resolved = logging.INFO
    logging.basicConfig(
        level=resolved,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler("logs/akshita_music.log", encoding="utf-8"),
        ],
    )

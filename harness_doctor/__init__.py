"""Privacy-preserving, 100% offline local telemetry for coding agents (Harness Doctor)."""

import re
from pathlib import Path

SCHEMA_VERSION = "0.3"
METRIC_DEFINITIONS_VERSION = "4"


def _read_version() -> str:
    version_file = Path(__file__).resolve().parent.parent / "VERSION"
    try:
        version = version_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        version = ""
    return version if re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+", version) else "0.1.0"


__version__ = _read_version()

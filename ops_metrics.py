"""Low-volume operational counters. Never include a URL, user ID or free-form error."""

import json
import sys
import time
from typing import Literal


def record_metrics(event: Literal["calendar_refresh", "dm_batch"], started: float, **counts: int) -> None:
    elapsed = round((time.perf_counter() - started) * 1000)
    try:
        print(json.dumps({"event": event, "elapsed_ms": elapsed, **counts}, separators=(",", ":")), file=sys.stderr)
    except OSError:
        # A logging failure cannot undo an accepted delivery or committed calendar.
        pass

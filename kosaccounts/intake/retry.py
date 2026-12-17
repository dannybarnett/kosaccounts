"""Retry stage runs whose files never made it into the processing ledger.

The watcher runs the pipeline once per quiet period; if that run crashes, the files stay
unprocessed until another file arrives. `retry_pending()` (called by `intake reconcile` after the
Dropbox pull, i.e. from the hourly timer) checks each configured folder for files not yet in the
ledger (the same discover()/new_files() logic the pipeline uses) and, if any, runs the folder's
process command exactly as the watcher does (`Watcher.process_once`: holds logs/pipeline.lock and
sets KOSACCOUNTS_LOCK_HELD=1 for scripts/run_pipeline.sh). If another run holds the lock it is
skipped silently.
"""

from __future__ import annotations

import logging
import subprocess

from kosaccounts.config import Config
from kosaccounts.discovery import STAGE_FOLDERS, discover, new_files
from kosaccounts.intake.lock import LockHeld
from kosaccounts.intake.watcher import Watcher
from kosaccounts.ledger import Ledger

logger = logging.getLogger("kosaccounts.intake.retry")


def retry_pending(cfg: Config, run_command=subprocess.run) -> dict[str, str]:
    """Returns {folder: outcome} for folders with unprocessed files; outcome is "ran" or
    "lock held". Folders with nothing pending are omitted."""
    outcomes: dict[str, str] = {}
    ledger = Ledger(cfg.paths.ledger)
    watcher = Watcher(cfg, run_command=run_command)
    for folder in cfg.intake.folders:
        stage = STAGE_FOLDERS.get(folder)
        if stage is None:
            continue
        pending = new_files(discover(cfg.paths.imports, [stage]), ledger)
        if not pending:
            continue
        try:
            watcher.process_once(folder)
        except LockHeld:
            logger.info("retry: %d unprocessed file(s) in %s but pipeline lock held; skipping",
                        len(pending), folder)
            outcomes[folder] = "lock held"
            continue
        logger.info("retry: ran pipeline for %s (%d unprocessed file(s))", folder, len(pending))
        outcomes[folder] = "ran"
    return outcomes

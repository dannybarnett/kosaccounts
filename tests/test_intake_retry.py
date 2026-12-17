"""retry_pending(): unprocessed files trigger a pipeline run exactly like the watcher; the
subprocess is always mocked."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import kosaccounts.cli as cli
from kosaccounts.config import Config
from kosaccounts.intake.lock import hold_lock
from kosaccounts.intake.retry import retry_pending


class FakeRun:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0)


def _drop(cfg: Config, folder: str, name: str = "a.pdf") -> None:
    d = cfg.paths.imports / folder
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_bytes(b"%PDF-1.4 hello " + name.encode())


def test_nothing_pending_runs_nothing(cfg: Config) -> None:
    run = FakeRun()
    assert retry_pending(cfg, run_command=run) == {}
    assert run.calls == []


def test_pending_expense_file_runs_only_that_stage(cfg: Config) -> None:
    _drop(cfg, "expenses")
    run = FakeRun()
    assert retry_pending(cfg, run_command=run) == {"expenses": "ran"}
    assert len(run.calls) == 1
    argv, kwargs = run.calls[0]
    assert "--stage" in argv and "expense" in argv
    assert kwargs["env"]["KOSACCOUNTS_LOCK_HELD"] == "1"


def test_both_stages(cfg: Config) -> None:
    _drop(cfg, "expenses")
    _drop(cfg, "bank", "s.csv")
    run = FakeRun()
    assert retry_pending(cfg, run_command=run) == {"expenses": "ran", "bank": "ran"}
    assert len(run.calls) == 2


def test_lock_held_skips_silently(cfg: Config) -> None:
    _drop(cfg, "expenses")
    run = FakeRun()
    with hold_lock(cfg.paths.logs / "pipeline.lock"):
        assert retry_pending(cfg, run_command=run) == {"expenses": "lock held"}
    assert run.calls == []


def test_cli_reconcile_invokes_retry_after_pull(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    monkeypatch.setattr(cli, "client_from_env", lambda: object())
    monkeypatch.setattr(cli, "IntakeState", lambda p: object())
    monkeypatch.setattr(cli.puller, "reconcile_all", lambda c, s, i: order.append("pull") or [])
    monkeypatch.setattr(cli, "retry_pending", lambda c: order.append("retry") or {"bank": "ran"})
    rc = cli.main(["--config", str(cfg.paths.root / "config.toml"), "intake", "reconcile"])
    assert rc == 0
    assert order == ["pull", "retry"]

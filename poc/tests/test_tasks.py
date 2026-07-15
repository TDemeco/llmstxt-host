import asyncio
import contextlib
from types import SimpleNamespace

from poc import cli
from poc.config import site_key
from poc.pipeline import PipelineFailure
from poc.tasks import RETRY, TransientPipelineError, app


def test_all_tasks_registered():
    for name in ("generate_site", "check_site", "flaky_once"):
        assert name in app.tasks


def test_real_tasks_share_the_retry_strategy():
    assert app.tasks["generate_site"].retry_strategy is RETRY
    assert app.tasks["check_site"].retry_strategy is RETRY
    assert RETRY.max_attempts == 1


def test_one_automatic_retry_then_stop():
    # Mirrors the max_attempts=1 boundary from RETRY above
    exc = TransientPipelineError("boom")
    assert RETRY.get_retry_decision(exception=exc, job=SimpleNamespace(attempts=0)) is not None
    assert RETRY.get_retry_decision(exception=exc, job=SimpleNamespace(attempts=1)) is None


def test_only_transient_failures_are_retried():
    # procrastinate matches with isinstance, so subclasses of a listed exception
    # retry too. Deterministic outcomes raise PipelineFailure (a RuntimeError),
    # unrelated to TransientPipelineError, and stay out.
    assert RETRY.retry_exceptions == {TransientPipelineError}
    assert not issubclass(PipelineFailure, TransientPipelineError)
    assert not issubclass(RuntimeError, TransientPipelineError)


def test_generate_and_check_lock_the_same_site(monkeypatch):
    # cli._defer configures every task with lock and queueing_lock both set to
    # "site:{key}", so a generate and a check for one host exclude each other and
    # a duplicate enqueue is refused. Capture the real kwargs, so a typo in the
    # lock string or in either kwarg name fails here rather than in production.
    captured = {}

    class StubTask:
        async def defer_async(self, **kwargs):
            captured["defer"] = kwargs

    def fake_configure_task(name, **kwargs):
        captured["name"] = name
        captured["configure"] = kwargs
        return StubTask()

    @contextlib.asynccontextmanager
    async def fake_open_async():
        yield

    monkeypatch.setattr(app, "configure_task", fake_configure_task)
    monkeypatch.setattr(app, "open_async", fake_open_async)

    key = site_key("https://example.com")
    asyncio.run(cli._defer("generate_site", key, url="https://example.com"))

    assert captured["name"] == "generate_site"
    assert captured["configure"] == {"lock": "site:" + key, "queueing_lock": "site:" + key}
    assert captured["defer"] == {"url": "https://example.com"}

    # A generate URL and a check host for one site resolve to the same key, so
    # both defer under the same lock while different hosts stay concurrent.
    assert site_key("https://example.com/docs") == site_key("example.com")
    assert site_key("https://example.com") != site_key("other.com")

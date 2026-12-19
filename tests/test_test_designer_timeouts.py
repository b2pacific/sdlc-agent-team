"""Test design listed functions with a model call that could run past 10 minutes,
and a timed-out stage kept calling the model in the background (benchmark run
20261218-183406, job_queue_bugs)."""
from __future__ import annotations

import asyncio
import contextvars
import threading
import time

import pytest

from agents.qa import llm as qa_llm
from utils import llm_client
from utils.code_inventory import build_inventory
from utils.retry import retry
from utils.stage_context import StageCancelledError, StageContext, current_stage

PY = '''
import requests
from shop.money import cents
from .local import thing

class Cart:
    """A cart.

    More."""
    def __init__(self, owner): self.owner = owner
    def add(self, item, *extra, qty: int = 1, **opts) -> int:
        """Add one item."""
        if qty < 1:
            raise ValueError("qty")
        return qty
    def reset(self): pass

async def fetch(url):
    return requests.get(url)

try:
    import fast
except ImportError:
    def fallback(): return 1
'''


class TestInventory:
    def test_python_is_parsed(self):
        inv, rest = build_inventory({"shop/cart.py": PY, "shop/money.py": "", "README.md": "# hi"})
        assert rest == {}
        fns = {f["name"]: f for f in inv["functions"]}
        assert set(fns) == {"Cart.add", "Cart.reset", "fetch", "fallback"}
        assert fns["Cart.add"]["params"] == ["item", "*extra", "qty", "**opts"]
        assert fns["Cart.add"]["returns"] == "int"
        assert fns["Cart.add"]["description"] == "Add one item."
        assert fns["fetch"]["mock_risk"] == "high" and fns["Cart.add"]["mock_risk"] == "low"
        assert inv["classes"][0]["methods"] == ["__init__", "add", "reset"]
        assert inv["classes"][0]["description"] == "A cart."
        assert inv["dependencies"] == ["requests", "fast"]
        assert inv["error_paths"] == ["Cart.add (shop/cart.py) raises ValueError"]
        assert inv["integration_points"] == ["fetch (shop/cart.py) calls requests.get"]
        assert inv["test_only_candidates"] == ["Cart.reset"]

    def test_other_languages_and_broken_python_are_left_over(self):
        _, rest = build_inventory({"a.go": "func A() {}", "bad.py": "def (", "x.json": "{}"})
        assert set(rest) == {"a.go", "bad.py"}


class TestAnalyzeCode:
    def test_python_only_never_calls_the_model(self, monkeypatch):
        monkeypatch.setattr(qa_llm, "call_llm", lambda *a, **k: pytest.fail("model called"))
        assert qa_llm.analyze_code({}, {"a.py": "def f(): pass"})["functions"][0]["name"] == "f"

    def test_model_only_sees_the_rest_and_is_merged(self, monkeypatch):
        seen = {}

        def fake(messages, **kw):
            seen.update(kw, content=messages[1]["content"])
            return '{"functions": [{"name": "A", "file": "a.go"}]}'
        monkeypatch.setattr(qa_llm, "call_llm", fake)
        out = qa_llm.analyze_code({}, {"a.py": "def f(): pass", "a.go": "func A() {}"})
        assert [f["name"] for f in out["functions"]] == ["f", "A"]
        assert "a.go" in seen["content"] and "a.py" not in seen["content"]
        assert seen["hard_timeout"] == qa_llm.CODE_ANALYSIS_TIMEOUT_SEC

    def test_slow_model_degrades(self, monkeypatch):
        def slow(*a, **k):
            raise llm_client.LlmTimeoutError("hard timeout")
        monkeypatch.setattr(qa_llm, "call_llm", slow)
        out = qa_llm.analyze_code({}, {"a.py": "def f(): pass", "a.go": "func A() {}"})
        assert [f["name"] for f in out["functions"]] == ["f"]

    @pytest.mark.parametrize("exc", [llm_client.LlmUsageLimitError, llm_client.LlmAuthError,
                                     StageCancelledError])
    def test_errors_that_must_stop_the_stage_still_do(self, monkeypatch, exc):
        def boom(*a, **k):
            raise exc("x")
        monkeypatch.setattr(qa_llm, "call_llm", boom)
        with pytest.raises(exc):
            qa_llm.analyze_code({}, {"a.go": "func A() {}"})


def _in_stage(func):
    """Run *func(cancel_event)* as code belonging to a stage."""
    event = threading.Event()

    def body():
        current_stage.set(StageContext(task_id="t", agent="qa", cancelled=event))
        return func(event)
    return contextvars.copy_context().run(body)


class TestCancelledStage:
    def test_running_call_stops_soon(self, monkeypatch):
        pytest.importorskip("claude_agent_sdk")
        monkeypatch.setattr(llm_client, "_CANCEL_POLL_SEC", 0.05)
        closed = []

        async def silent():
            try:
                await asyncio.sleep(60)
                yield None
            finally:
                closed.append(True)

        def body(event):
            threading.Timer(0.2, event.set).start()
            return asyncio.run(llm_client._collect_final_text(silent(), 30, 30, 30))
        t0 = time.monotonic()
        with pytest.raises(StageCancelledError):
            _in_stage(body)
        assert time.monotonic() - t0 < 5 and closed

    def test_no_new_calls(self, monkeypatch):
        monkeypatch.setattr(llm_client, "_run_sync", lambda c: pytest.fail("called"))

        def body(event):
            event.set()
            with pytest.raises(StageCancelledError):
                llm_client.call_llm([{"role": "user", "content": "x"}])
            with pytest.raises(StageCancelledError):
                llm_client.run_with_tools([{"role": "user", "content": "x"}], [], None)
        _in_stage(body)

    def test_retry_gives_up(self):
        calls = []

        def body(event):
            def func():
                calls.append(1)
                event.set()
                raise RuntimeError("timed out")
            retry(func, delay=0)
        with pytest.raises(StageCancelledError):
            _in_stage(body)
        assert len(calls) == 1

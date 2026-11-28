"""The program on a maker's PC: answers what it is handed, and says plainly when it is cut off."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest

from cros.agent import config as agent_config
from cros.agent.config import AgentConfig
from cros.agent.loop import Agent, cannot_reach
from cros.core.errors import CrosError, ProviderUnavailableError

SERVER = "https://dash.example.com"


class StubExecutor:
    def __init__(self, outcome: Any = None) -> None:
        self.outcome = outcome if outcome is not None else {"answered": True}
        self.ran: list[tuple[str, dict[str, Any]]] = []

    def capabilities(self) -> dict[str, Any]:
        return {"version": "test"}

    def run(self, kind: str, request: dict[str, Any]) -> dict[str, Any]:
        self.ran.append((kind, request))
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return dict(self.outcome)


class Server:
    """The agent routes: one call handed out, answers recorded."""

    def __init__(self) -> None:
        self.answers: dict[str, Any] = {}
        self.handed = False
        self.hellos = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/agent/hello":
            self.hellos += 1
            return httpx.Response(200, json={"agent": "Sami's PC", "owner": "Sami"})
        if request.url.path == "/agent/next":
            if self.handed:
                return httpx.Response(204)
            self.handed = True
            return httpx.Response(
                200, json={"id": "c-1", "kind": "probe", "request": {"storage_key": "k"}}
            )
        if request.url.path.startswith("/agent/calls/"):
            self.answers[request.url.path.rsplit("/", 1)[-1]] = json.loads(request.read())
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)


def _agent(handler: Any, executor: StubExecutor, said: list[str]) -> Agent:
    return Agent(
        AgentConfig(server=SERVER, key="pc-key"),
        executor,  # type: ignore[arg-type]
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        say=said.append,
    )


def test_a_call_is_run_and_its_result_posted() -> None:
    server, executor, said = Server(), StubExecutor({"size": 7}), []
    agent = _agent(server, executor, said)

    assert agent.work_once() is True
    assert agent.work_once() is False

    assert executor.ran == [("probe", {"storage_key": "k"})]
    assert server.answers == {"c-1": {"result": {"size": 7}}}


def test_a_call_that_fails_is_answered_with_the_reason() -> None:
    server, said = Server(), []
    agent = _agent(server, StubExecutor(CrosError("moov atom not found")), said)

    agent.work_once()

    assert server.answers == {"c-1": {"error": "moov atom not found"}}


def test_a_tool_this_pc_lacks_is_answered_as_unavailable_not_failed() -> None:
    server, said = Server(), []
    agent = _agent(server, StubExecutor(ProviderUnavailableError("no ffmpeg on this PC")), said)

    agent.work_once()

    assert server.answers == {"c-1": {"error": "no ffmpeg on this PC", "unavailable": True}}


def test_an_unexpected_crash_is_an_answer_too_and_the_program_goes_on() -> None:
    server, said = Server(), []
    agent = _agent(server, StubExecutor(KeyError("surprise")), said)

    assert agent.work_once() is True
    assert "KeyError" in server.answers["c-1"]["error"]


class CountingStop(threading.Event):
    """Stops after ``limit`` waits and remembers how long each one was."""

    def __init__(self, limit: int) -> None:
        super().__init__()
        self.limit = limit
        self.waits: list[float] = []

    def wait(self, timeout: float | None = None) -> bool:
        self.waits.append(float(timeout or 0))
        if len(self.waits) >= self.limit:
            self.set()
        return self.is_set()


def test_an_unreachable_dashboard_is_said_once_and_retried_slower_each_time() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host", request=request)

    said: list[str] = []
    agent = _agent(down, StubExecutor(), said)
    stop = CountingStop(limit=4)

    agent.run_forever(stop)

    assert said == [cannot_reach(SERVER)]
    assert "if the link changed, run CROS-Agent.exe --server <new link>" in said[0]
    assert stop.waits == [1.0, 2.0, 4.0, 8.0]


def test_backoff_stops_growing_at_a_minute() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host", request=request)

    stop = CountingStop(limit=9)
    _agent(down, StubExecutor(), []).run_forever(stop)

    assert max(stop.waits) == 60.0


def test_a_revoked_key_stops_the_program_and_says_why() -> None:
    def revoked(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "This PC key is unknown or revoked."})

    said: list[str] = []
    stop = CountingStop(limit=100)
    _agent(revoked, StubExecutor(), said).run_forever(stop)

    assert stop.is_set()
    assert stop.waits == [], "no retrying a key the operator took away"
    assert any("revoked" in line for line in said)


def test_the_first_start_asks_for_the_link_and_the_key_and_keeps_them(tmp_path: Path) -> None:
    path = tmp_path / "CROS-Agent" / "agent.json"
    answers = iter(["  https://lilk.trycloudflare.com/board/  ", " the-key "])

    made = agent_config.resolve(
        server=None, key=None, path=path, ask=lambda _prompt: next(answers), say=lambda _l: None
    )

    assert made == AgentConfig(server="https://lilk.trycloudflare.com", key="the-key")
    assert json.loads(path.read_text()) == {"server": made.server, "key": "the-key"}
    again = agent_config.resolve(
        server=None, key=None, path=path, ask=lambda _p: pytest.fail("asked"), say=print
    )
    assert again == made


def test_a_new_link_on_the_command_line_replaces_the_saved_one(tmp_path: Path) -> None:
    path = tmp_path / "agent.json"
    agent_config.save(AgentConfig(server="https://old.trycloudflare.com", key="k"), path)

    made = agent_config.resolve(
        server="new.trycloudflare.com", key=None, path=path, ask=input, say=lambda _l: None
    )

    assert made.server == "https://new.trycloudflare.com"
    assert agent_config.load(path) == made


def test_an_answer_lost_to_a_blip_is_sent_again_rather_than_thrown_away() -> None:
    """A twenty-minute render whose answer hit a dropped connection would be
    redone after a thirty-minute lease; the answer is retried instead."""

    class Blinking(Server):
        def __init__(self) -> None:
            super().__init__()
            self.answer_attempts = 0

        def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith("/agent/calls/"):
                self.answer_attempts += 1
                if self.answer_attempts < 3:
                    raise httpx.ConnectError("connection reset", request=request)
            return super().__call__(request)

    server, said, waits = Blinking(), [], []
    agent = _agent(server, StubExecutor({"size": 7}), said)
    agent._pause = waits.append  # type: ignore[method-assign]

    assert agent.work_once() is True

    assert server.answers == {"c-1": {"result": {"size": 7}}}
    assert server.answer_attempts == 3
    assert waits == [1.0, 2.0]

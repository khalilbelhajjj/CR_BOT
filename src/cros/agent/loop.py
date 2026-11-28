"""Say hello, take a call, do it, answer it - for as long as the window is open.

Two threads. One says hello every :data:`HELLO_EVERY_S` seconds whatever else
is happening, so a PC halfway through a twenty-minute render still counts as
online. The other long-polls ``/agent/next`` and runs each call it is handed.

**When the dashboard cannot be reached**, the window says so in one line that
also says what to do - a quick tunnel's link changes when it restarts - and
keeps trying, waiting a little longer each time up to a minute. It does not
print the line again on every attempt: one outage, one line, and one line
when it is back.

A revoked or wrong key stops the program: retrying a key the operator took
away would be the one thing nobody wants it to do.
"""

from __future__ import annotations

import threading
import time
import traceback
from collections.abc import Callable
from typing import Any, Final

import httpx

from cros.agent.config import AgentConfig
from cros.agent.executor import Executor
from cros.core.errors import CrosError, ProviderUnavailableError

HELLO_EVERY_S: Final = 30.0
MAX_BACKOFF_S: Final = 60.0
#: How often an answer is sent again before it is given up on. A render's
#: answer lost to one dropped connection would otherwise wait out a
#: thirty-minute lease and be rendered again.
ANSWER_ATTEMPTS: Final = 6
#: Longer than the server's 25 s hold, so an empty poll ends with a 204.
_POLL_TIMEOUT: Final = httpx.Timeout(connect=15.0, read=40.0, write=40.0, pool=15.0)

Say = Callable[[str], None]


class KeyRefused(Exception):
    """The server does not know this PC's key, or took it away."""


def cannot_reach(server: str) -> str:
    return f"Cannot reach {server} - if the link changed, run CROS-Agent.exe --server <new link>"


class Agent:
    def __init__(
        self,
        config: AgentConfig,
        executor: Executor,
        *,
        client: httpx.Client | None = None,
        say: Say = print,
    ) -> None:
        self._config = config
        self._executor = executor
        self._client = client or httpx.Client(timeout=_POLL_TIMEOUT)
        self._say = say
        self._headers = {"Authorization": f"Bearer {config.key}"}
        self._unreachable = False
        self._lock = threading.Lock()
        self._pause: Callable[[float], None] = time.sleep

    # -- talking to the server ----------------------------------------------

    def _post(self, path: str, **kwargs: Any) -> httpx.Response:
        response = self._client.post(
            f"{self._config.server}{path}", headers=self._headers, **kwargs
        )
        if response.status_code == 401:
            raise KeyRefused(_detail(response))
        self._reached()
        return response

    def _reached(self) -> None:
        with self._lock:
            if self._unreachable:
                self._unreachable = False
                self._say(f"Connected again to {self._config.server}.")

    def _lost(self) -> None:
        with self._lock:
            if not self._unreachable:
                self._unreachable = True
                self._say(cannot_reach(self._config.server))

    # -- the two things it does ---------------------------------------------

    def hello(self) -> dict[str, Any]:
        response = self._post("/agent/hello", json={"capabilities": self._executor.capabilities()})
        response.raise_for_status()
        body: dict[str, Any] = response.json()
        return body

    def work_once(self) -> bool:
        """Take one call and answer it. False when there was nothing to do."""
        response = self._post("/agent/next")
        if response.status_code == 204:
            return False
        response.raise_for_status()
        call = response.json()
        call_id, kind = str(call["id"]), str(call["kind"])
        self._say(f"Working: {_KIND_WORDS.get(kind, kind)} ...")
        answer = self._run(kind, call.get("request") or {})
        self._answer(call_id, answer)
        self._say("Done." if "result" in answer else f"Could not: {answer['error']}")
        return True

    def _answer(self, call_id: str, answer: dict[str, Any]) -> None:
        """Send the answer, again after a blip, up to :data:`ANSWER_ATTEMPTS` times."""
        wait = 1.0
        for attempt in range(1, ANSWER_ATTEMPTS + 1):
            try:
                self._post(f"/agent/calls/{call_id}", json=answer).raise_for_status()
                return
            except httpx.TransportError:
                if attempt == ANSWER_ATTEMPTS:
                    raise
                self._lost()
                self._pause(wait)
                wait = min(wait * 2, MAX_BACKOFF_S)

    def _run(self, kind: str, request: dict[str, Any]) -> dict[str, Any]:
        try:
            return {"result": self._executor.run(kind, request)}
        except ProviderUnavailableError as error:
            return {"error": str(error), "unavailable": True}
        except (CrosError, ValueError) as error:
            return {"error": str(error)}
        except Exception as error:  # one bad call must not end the program
            traceback.print_exc()
            return {"error": f"{type(error).__name__}: {error}"}

    # -- forever --------------------------------------------------------------

    def run_forever(self, stop: threading.Event) -> None:
        greeted = self._greet(stop)
        if not greeted:
            return
        hello = threading.Thread(target=self._hello_loop, args=(stop,), daemon=True)
        hello.start()
        backoff = 1.0
        while not stop.is_set():
            try:
                worked = self.work_once()
                backoff = 1.0
                if not worked:
                    continue
            except KeyRefused as refused:
                self._say(f"This PC's key was refused: {refused}. Make a new key on the PCs page.")
                stop.set()
            except httpx.HTTPError:
                self._lost()
                stop.wait(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF_S)

    def _greet(self, stop: threading.Event) -> bool:
        backoff = 1.0
        while not stop.is_set():
            try:
                who = self.hello()
            except KeyRefused as refused:
                self._say(f"This PC's key was refused: {refused}. Make a new key on the PCs page.")
                stop.set()
                return False
            except httpx.HTTPError:
                self._lost()
                stop.wait(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF_S)
                continue
            self._say(
                f"Connected to {self._config.server} as {who.get('agent')} "
                f"({who.get('owner')}). Leave this window open; videos are made here."
            )
            return True
        return False

    def _hello_loop(self, stop: threading.Event) -> None:
        while not stop.wait(HELLO_EVERY_S):
            try:
                self.hello()
            except KeyRefused:
                stop.set()
            except httpx.HTTPError:
                self._lost()


_KIND_WORDS: Final = {
    "transcribe": "transcribing the footage",
    "loudness": "measuring the sound",
    "salience": "finding the faces",
    "textscan": "finding words on screen",
    "render": "rendering the video",
    "probe": "measuring a file",
}


def _detail(response: httpx.Response) -> str:
    try:
        return str(response.json().get("detail") or response.status_code)
    except (ValueError, AttributeError):
        return str(response.status_code)

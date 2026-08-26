"""The one-time consent, driven end to end without a browser.

This is the only piece of CROS that opens a listening socket, and the only one
whose correctness argument is about *what may talk to it*. It runs once per
grant, by hand, so nothing else exercises it - which is exactly why it is
tested here rather than trusted because it worked once.

Three things these tests hold down:

* **the code is only accepted from the redirect we sent.** The listener is on
  loopback and anything on the machine can reach it; the ``state`` is what makes
  a code arriving from somewhere else useless.
* **the request asks for a refresh token, not just an access token.** Drop
  ``access_type=offline`` or ``prompt=consent`` and the flow still succeeds,
  still prints a token, and the grant dies at the first refresh.
* **no message from the exchange is repeated.** That request body carries the
  client secret.

The browser is replaced by a function that fetches the redirect URI, so the
socket, the handler and the state check are all real.
"""

from __future__ import annotations

import urllib.parse
from typing import Any

import httpx
import pytest

from cros.core.errors import ProviderError
from cros.infrastructure.google import consent

pytestmark = pytest.mark.unit

CLIENT_ID = "1234.apps.googleusercontent.com"
SECRET = "client-secret-nobody-should-see"
SCOPES = ("https://www.googleapis.com/auth/drive.readonly",)


def _query_of(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()}


def _redirect(url: str, **overrides: str) -> None:
    """Play the browser: follow the consent URL back to the loopback listener.

    Called while ``grant`` waits on its event, which is the ordering the real
    flow has - the listener is already serving before anything is opened.
    """
    asked = _query_of(url)
    params = {"state": asked["state"], "code": "4/0Acode"} | overrides
    httpx.get(asked["redirect_uri"], params=params, timeout=10.0)


class _Consent:
    """Runs ``grant`` with the browser and the token exchange both faked out,
    and keeps the query Google would have been sent."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tokens: dict[str, Any]) -> None:
        self._monkeypatch = monkeypatch
        self._tokens = tokens
        self.asked: dict[str, str] = {}

    def run(self, **overrides: str) -> str:
        def open_browser(url: str) -> bool:
            self.asked = _query_of(url)
            _redirect(url, **overrides)
            return True

        self._monkeypatch.setattr(consent.webbrowser, "open", open_browser)
        self._monkeypatch.setattr(consent, "exchange", lambda *_a, **_kw: self._tokens)
        return consent.grant(
            client_id=CLIENT_ID,
            client_secret=SECRET,
            scopes=SCOPES,
            sign_in_as="Sign in as the account that owns the channel.",
        )


# =============================================================================
# The happy path, and the two parameters that decide whether it is worth having
# =============================================================================


def test_the_grant_is_the_refresh_token(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _Consent(monkeypatch, {"refresh_token": "1//0grefresh"}).run() == "1//0grefresh"


def test_the_consent_asks_for_a_refresh_token_and_not_only_an_access_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``access_type`` and ``prompt`` are the whole difference.

    Without both, Google issues an access token that expires in an hour and no
    refresh token at all - and the failure surfaces days later, unattended, as
    an adapter that cannot authenticate.
    """
    flow = _Consent(monkeypatch, {"refresh_token": "1//0grefresh"})
    flow.run()

    assert flow.asked["access_type"] == "offline"
    assert flow.asked["prompt"] == "consent"
    assert flow.asked["scope"] == " ".join(SCOPES)
    assert flow.asked["redirect_uri"].startswith("http://127.0.0.1:")


def test_a_consent_that_returns_no_refresh_token_says_how_to_force_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The most common way this flow disappoints somebody.

    A second grant to an already-approved client returns an access token and
    nothing else. Printing that as if it were the credential would produce a
    ``.env`` line that fails an hour later.
    """
    with pytest.raises(ProviderError) as raised:
        _Consent(monkeypatch, {"access_token": "ya29.short-lived"}).run()

    assert "myaccount.google.com/permissions" in str(raised.value)


# =============================================================================
# The listener is on loopback, so the state is the only thing guarding it
# =============================================================================


def test_a_code_that_arrives_without_our_state_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Anything on the machine can reach a loopback port.

    A code fed in by something else would be exchanged for a token against
    *this* client - a grant CROS holds and nobody asked it to hold.
    """
    with pytest.raises(ProviderError) as raised:
        _Consent(monkeypatch, {"refresh_token": "1//0gnever-exchanged"}).run(
            state="a-state-we-never-sent"
        )

    assert "state" in str(raised.value)


def test_a_refusal_in_the_browser_is_reported_as_a_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clicking Cancel is not a timeout and should not read like one."""
    with pytest.raises(ProviderError) as raised:
        _Consent(monkeypatch, {"refresh_token": "1//0grefresh"}).run(code="", error="access_denied")

    assert "access_denied" in str(raised.value)


# =============================================================================
# The exchange, which posts the client secret
# =============================================================================


def test_the_exchange_returns_what_google_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    posted: dict[str, Any] = {}

    def post(url: str, **kwargs: Any) -> httpx.Response:
        posted["url"] = url
        posted["data"] = kwargs["data"]
        return httpx.Response(200, json={"refresh_token": "1//0grefresh"})

    monkeypatch.setattr(consent.httpx, "post", post)

    tokens = consent.exchange("4/0Acode", CLIENT_ID, SECRET, "http://127.0.0.1:9999")

    assert tokens == {"refresh_token": "1//0grefresh"}
    assert posted["data"]["grant_type"] == "authorization_code"
    assert posted["data"]["code"] == "4/0Acode"


def test_a_refused_exchange_never_repeats_what_google_said(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Google echoes parts of the request in some errors, and the request had
    the client secret in it. The status is enough to act on."""

    def post(_url: str, **_kwargs: Any) -> httpx.Response:
        return httpx.Response(400, text=f"invalid_client: {SECRET}")

    monkeypatch.setattr(consent.httpx, "post", post)

    with pytest.raises(ProviderError) as raised:
        consent.exchange("4/0Acode", CLIENT_ID, SECRET, "http://127.0.0.1:9999")

    assert SECRET not in str(raised.value)
    assert "400" in str(raised.value)


def test_a_body_that_is_not_an_object_becomes_an_empty_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defensive, and cheap: the caller does ``.get("refresh_token")`` on this,
    and a list would raise ``AttributeError`` instead of the refusal above."""
    monkeypatch.setattr(
        consent.httpx, "post", lambda _url, **_kw: httpx.Response(200, json=["nonsense"])
    )

    assert consent.exchange("4/0Acode", CLIENT_ID, SECRET, "http://127.0.0.1:9999") == {}

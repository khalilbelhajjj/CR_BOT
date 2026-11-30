"""The sign-in gate, against PostgreSQL.

The app here is ``create_app``'s gate and the auth routes around two stand-in
routes - one read, one write - so what is under test is the gate's rule, not
the board behind it: signed out goes to sign in, a member reads and never
writes, an admin does both, and a password reset ends open logins.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from cros.api import auth
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres import users
from cros.infrastructure.postgres.models import User

ADMIN = "admin@auth-test.invalid"
MEMBER = "member@auth-test.invalid"
MAKER = "maker@auth-test.invalid"
PASSWORD = "a long enough password"


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=db_engine, expire_on_commit=False, future=True)


@pytest.fixture
def people(
    db_engine: Engine, factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(session_module, "_session_factory", factory)

    def clear() -> None:
        with factory.begin() as session:
            session.execute(delete(User).where(User.email.in_([ADMIN, MEMBER, MAKER])))

    clear()
    with factory.begin() as session:
        users.add(session, email=ADMIN, display_name="Boss", role=users.ADMIN, password=PASSWORD)
        users.add(
            session, email=MEMBER, display_name="Friend", role=users.MEMBER, password=PASSWORD
        )
        users.add(session, email=MAKER, display_name="Sami", role=users.MAKER, password=PASSWORD)
    auth._failures.clear()
    yield
    clear()


@pytest.fixture
def client(people: None) -> Iterator[TestClient]:
    app = FastAPI()
    app.middleware("http")(auth.gate)
    app.include_router(auth.router)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/board")
    def board() -> dict[str, str]:
        return {"page": "board"}

    @app.get("/board.json")
    def board_json() -> dict[str, str]:
        return {"page": "board"}

    @app.post("/board/press")
    def press() -> dict[str, bool]:
        return {"applied": True}

    @app.post("/make/start")
    def make_start() -> dict[str, bool]:
        return {"queued": True}

    @app.post("/account/agent/key")
    def agent_key() -> dict[str, bool]:
        return {"made": True}

    @app.post("/agent/hello")
    def agent_hello() -> dict[str, bool]:
        # The agent router does its own key check; the cookie gate stays out.
        return {"hello": True}

    with TestClient(app, follow_redirects=False) as test_client:
        yield test_client


def _sign_in(client: TestClient, email: str, password: str = PASSWORD) -> int:
    response = client.post("/login", data={"email": email, "password": password, "next": "/board"})
    return response.status_code


def test_health_answers_signed_out(client: TestClient) -> None:
    assert client.get("/health").status_code == 200


def test_a_page_signed_out_goes_to_sign_in_and_remembers_where_it_was_going(
    client: TestClient,
) -> None:
    response = client.get("/board?bucket=open")
    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=/board%3Fbucket%3Dopen"


def test_json_and_writes_signed_out_are_refused_not_redirected(client: TestClient) -> None:
    assert client.get("/board.json").status_code == 401
    assert client.post("/board/press").status_code == 401


def test_the_board_token_alone_is_no_longer_a_way_in(client: TestClient) -> None:
    # What the page used to hand to anybody who opened it.
    response = client.post("/board/press", headers={"X-CROS-Board": "anything"})
    assert response.status_code == 401


def test_a_wrong_password_is_refused_and_says_nothing_about_which_part(
    client: TestClient,
) -> None:
    wrong = client.post("/login", data={"email": ADMIN, "password": "not it at all"})
    nobody = client.post("/login", data={"email": "nobody@auth-test.invalid", "password": "x"})
    assert wrong.status_code == nobody.status_code == 401
    assert "Wrong e-mail or password." in wrong.text
    assert "Wrong e-mail or password." in nobody.text
    assert client.get("/board").status_code == 303


def test_an_admin_reads_and_writes(client: TestClient) -> None:
    assert _sign_in(client, ADMIN) == 303
    assert client.get("/board").status_code == 200
    assert client.post("/board/press").status_code == 200


def test_a_member_reads_and_cannot_write(client: TestClient) -> None:
    assert _sign_in(client, MEMBER) == 303
    assert client.get("/board").status_code == 200
    assert client.get("/board.json").status_code == 200
    assert client.post("/board/press").status_code == 403


def test_a_member_can_sign_out(client: TestClient) -> None:
    _sign_in(client, MEMBER)
    assert client.post("/logout").status_code == 303
    assert client.get("/board").status_code == 303


def test_a_password_reset_ends_logins_already_open(
    client: TestClient, factory: sessionmaker[Session]
) -> None:
    _sign_in(client, MEMBER)
    assert client.get("/board").status_code == 200
    with factory.begin() as session:
        users.set_password(session, email=MEMBER, password="another long password")
    assert client.get("/board").status_code == 303


def test_a_disabled_account_cannot_sign_in_and_is_signed_out(
    client: TestClient, factory: sessionmaker[Session]
) -> None:
    _sign_in(client, MEMBER)
    with factory.begin() as session:
        users.set_disabled(session, email=MEMBER, disabled=True)
    assert client.get("/board").status_code == 303
    assert _sign_in(client, MEMBER) == 401


def test_sign_in_never_redirects_off_site(client: TestClient) -> None:
    for target in ("//evil.example", "https://evil.example", "/\\evil.example"):
        response = client.post(
            "/login", data={"email": ADMIN, "password": PASSWORD, "next": target}
        )
        assert response.headers["location"] == "/board"


def test_the_bare_address_lands_on_the_board_after_sign_in(client: TestClient) -> None:
    # 127.0.0.1:8000 is the address people type; signing in from it came back
    # to "/" and answered {"detail":"Not Found"}.
    assert client.get("/").headers["location"] == "/login?next=/"
    signed_in = client.post("/login", data={"email": ADMIN, "password": PASSWORD, "next": "/"})
    assert signed_in.headers["location"] == "/"
    landing = client.get("/")
    assert landing.status_code == 303
    assert landing.headers["location"] == "/board"


def test_guessing_is_throttled(client: TestClient) -> None:
    for _ in range(auth._MAX_FAILURES):
        client.post("/login", data={"email": ADMIN, "password": "wrong guess"})
    # Even the right password waits, or the throttle would leak which guess won.
    assert _sign_in(client, ADMIN) == 429


def test_the_session_cookie_is_not_readable_by_page_scripts(client: TestClient) -> None:
    response = client.post("/login", data={"email": ADMIN, "password": PASSWORD, "next": "/board"})
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie
    assert "samesite=lax" in cookie


def test_the_session_cookie_is_secure_when_the_visitor_came_over_https(
    client: TestClient,
) -> None:
    # The tunnel ends HTTPS and talks plain HTTP to the API; without this the
    # cookie would travel on any http:// link to the public address.
    response = client.post(
        "/login",
        data={"email": MEMBER, "password": PASSWORD, "next": "/board"},
        headers={"x-forwarded-proto": "https"},
    )
    assert "secure" in response.headers["set-cookie"].lower()


def test_the_session_cookie_stays_usable_on_the_local_plain_http_address(
    client: TestClient,
) -> None:
    response = client.post("/login", data={"email": ADMIN, "password": PASSWORD, "next": "/board"})
    assert "secure" not in response.headers["set-cookie"].lower()


def test_a_maker_may_press_on_the_make_page_and_his_pc_page(client: TestClient) -> None:
    assert _sign_in(client, MAKER) == 303
    assert client.get("/board").status_code == 200
    assert client.post("/make/start").status_code == 200
    assert client.post("/account/agent/key").status_code == 200


def test_a_maker_may_not_press_the_board(client: TestClient) -> None:
    _sign_in(client, MAKER)
    assert client.post("/board/press").status_code == 403


def test_a_member_may_not_press_on_the_make_page(client: TestClient) -> None:
    _sign_in(client, MEMBER)
    assert client.post("/make/start").status_code == 403
    assert client.post("/account/agent/key").status_code == 403


def test_agent_paths_skip_the_cookie_gate(client: TestClient) -> None:
    # Signed out, no cookie: the agent proves itself with its PC key instead.
    assert client.post("/agent/hello").status_code == 200


def test_a_lookalike_of_a_maker_path_is_not_a_maker_path(client: TestClient) -> None:
    _sign_in(client, MAKER)
    assert client.post("/make").status_code in (403, 404, 405)
    assert client.post("/makeover/start").status_code == 403

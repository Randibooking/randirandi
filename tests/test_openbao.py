# SPDX-License-Identifier: AGPL-3.0-only
"""The secrets, fetched from OpenBao when the process starts (control C31).

OpenBao is played by a fake that keeps what it was asked, and the tailnet by
a fake that keeps when it was joined and left. Every value here is made up
and opens nothing.
"""

import http.server
import logging
import os
import stat
import subprocess
import sys
import threading
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, ClassVar

import pytest
from django.core.exceptions import ImproperlyConfigured

from randirandi import openbao

ROOT = Path(__file__).resolve().parent.parent

ROLE_ID = "made-up-role-id"
SECRET_ID = "made-up-secret-id-of-the-approle"  # noqa: S105
TAILNET_KEY = "tskey-auth-made-up-key-of-the-node"
TOKEN = "made-up-login"  # noqa: S105
APP_PASSWORD = "made-up-password-of-the-apps-database-user"  # noqa: S105
DJANGO_KEY = "made-up-key-of-django"
LEFT_BEHIND = "a-copy-left-at-the-platform"
SECRETS = {
    "RANDIRANDI_SECRET_KEY": DJANGO_KEY,
    "RANDIRANDI_DB_APP_PASSWORD": APP_PASSWORD,
    "RANDIRANDI_AUTHENTICATOR_KEY": "cd" * 32,
}

LOGIN_PATH = "/v1/auth/randirandi/login"
READ_PATH = "/v1/kv/data/randirandi/sandbox/runtime"
END_PATH = "/v1/auth/token/revoke-self"


class FakeOpenBao:
    """Answers the three questions the app asks, and keeps each one."""

    def __init__(
        self,
        secrets: Mapping[str, Any] = SECRETS,
        events: list[str] | None = None,
    ) -> None:
        self.secrets: dict[str, Any] = dict(secrets)
        self.asked: list[tuple[str, str, Mapping[str, str] | None, str | None]] = []
        # What to answer instead, by path: a status with a body, or an error
        # to raise. Each is used once, in order.
        self.instead: dict[str, list[tuple[int, Any] | Exception]] = {}
        self.ended: list[str] = []
        self.events = [] if events is None else events

    def __call__(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, str] | None = None,
        token: str | None = None,
    ) -> tuple[int, Any]:
        self.asked.append((method, path, body, token))
        self.events.append(f"ask {path}")
        if self.instead.get(path):
            answer = self.instead[path].pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        if (method, path) == ("POST", LOGIN_PATH):
            if body != {"role_id": ROLE_ID, "secret_id": SECRET_ID}:
                return 400, {"errors": ["invalid role or secret ID"]}
            return 200, {"auth": {"client_token": TOKEN, "lease_duration": 60}}
        if method == "GET" and path in (READ_PATH, openbao.entry_path("production")):
            if token != TOKEN or TOKEN in self.ended:
                return 403, {"errors": ["permission denied"]}
            return 200, {"data": {"data": self.secrets, "metadata": {"version": 3}}}
        if (method, path) == ("POST", END_PATH):
            self.ended.append(token or "")
            return 204, None
        return 404, {"errors": []}

    def paths(self) -> list[str]:
        return [path for _, path, _, _ in self.asked]


class FakeTailnet:
    """Stands for the node: it keeps the key and the hostname it was given and
    when it joined and left, and joins only when told to."""

    events: ClassVar[list[str]] = []
    made: ClassVar[list[tuple[str, str]]] = []
    refuse: ClassVar[Exception | None] = None

    def __init__(self, key: str, hostname: str) -> None:
        FakeTailnet.made.append((key, hostname))

    def __enter__(self) -> FakeTailnet:
        if FakeTailnet.refuse is not None:
            raise FakeTailnet.refuse
        FakeTailnet.events.append("join")
        return self

    def __exit__(self, *exc: object) -> None:
        FakeTailnet.events.append("leave")


@pytest.fixture(autouse=True)
def fresh_tailnet() -> Iterator[None]:
    FakeTailnet.events = []
    FakeTailnet.made = []
    FakeTailnet.refuse = None
    yield


def identity(**more: str) -> dict[str, str]:
    return {
        "RANDIRANDI_ENVIRONMENT": "sandbox",
        openbao.ROLE_ID: ROLE_ID,
        openbao.SECRET_ID: SECRET_ID,
        openbao.TAILNET_KEY: TAILNET_KEY,
        **more,
    }


def no_sleep(seconds: float) -> None:
    pass


def fetched(
    environ: dict[str, str], fake: FakeOpenBao, environment: str = "sandbox"
) -> Mapping[str, str]:
    return openbao.load(
        environ, environment, ask=fake, tailnet=FakeTailnet, sleep=no_sleep
    )


def test_without_an_identity_nothing_is_asked_and_no_node_is_joined() -> None:
    fake = FakeOpenBao()
    environ = {"RANDIRANDI_ENVIRONMENT": "sandbox", "RANDIRANDI_SECRET_KEY": "x"}

    read = fetched(environ, fake)

    assert read is environ
    assert fake.asked == []
    assert FakeTailnet.made == []


@pytest.mark.parametrize("missing", openbao.IDENTITY)
def test_half_an_identity_does_not_start(missing: str) -> None:
    fake = FakeOpenBao()
    environ = identity()
    del environ[missing]

    with pytest.raises(ImproperlyConfigured, match=missing) as refusal:
        fetched(environ, fake)

    assert fake.asked == []
    assert FakeTailnet.made == []
    # The secrets that were there are out of the environment all the same.
    assert not set(openbao.SECRETS_OF_THE_IDENTITY) & set(environ)
    for value in (SECRET_ID, TAILNET_KEY):
        assert value not in str(refusal.value)


def test_a_lone_secret_is_out_of_the_environment_and_does_not_start() -> None:
    environ = {"RANDIRANDI_ENVIRONMENT": "sandbox", openbao.TAILNET_KEY: TAILNET_KEY}

    with pytest.raises(ImproperlyConfigured, match=openbao.ROLE_ID):
        fetched(environ, FakeOpenBao())

    assert openbao.TAILNET_KEY not in environ


def test_the_secrets_are_read_for_this_environment_and_no_other() -> None:
    fake = FakeOpenBao()

    read = fetched(identity(), fake)

    assert read["RANDIRANDI_SECRET_KEY"] == DJANGO_KEY
    assert read["RANDIRANDI_DB_APP_PASSWORD"] == APP_PASSWORD
    # What the deployment handed over is still there, and so is the role id.
    assert read["RANDIRANDI_ENVIRONMENT"] == "sandbox"
    assert read[openbao.ROLE_ID] == ROLE_ID
    assert fake.asked[1] == ("GET", READ_PATH, None, TOKEN)


def test_production_reads_the_entry_of_production() -> None:
    fake = FakeOpenBao()
    fake.instead["/v1/kv/data/randirandi/production/runtime"] = [
        (200, {"data": {"data": {"A": "b"}}})
    ]

    read = fetched(identity(RANDIRANDI_ENVIRONMENT="production"), fake, "production")

    assert read["A"] == "b"
    assert FakeTailnet.made == [(TAILNET_KEY, "randirandi-production")]


def test_the_node_is_named_for_the_environment() -> None:
    fetched(identity(), FakeOpenBao())

    assert FakeTailnet.made == [(TAILNET_KEY, "randirandi-sandbox")]


def test_an_unknown_environment_does_not_start_and_asks_nothing() -> None:
    fake = FakeOpenBao()

    with pytest.raises(ImproperlyConfigured, match="neither production nor sandbox"):
        fetched(identity(), fake, "../other")

    assert fake.asked == []
    assert FakeTailnet.made == []


def test_the_secrets_of_the_identity_are_taken_out_of_the_environment() -> None:
    environ = identity()

    fetched(environ, FakeOpenBao())

    assert openbao.SECRET_ID not in environ
    assert openbao.TAILNET_KEY not in environ
    assert environ[openbao.ROLE_ID] == ROLE_ID


def test_they_are_out_of_the_environment_when_the_fetch_fails() -> None:
    environ = identity()
    fake = FakeOpenBao()
    fake.instead[LOGIN_PATH] = [(403, None)]

    with pytest.raises(ImproperlyConfigured):
        fetched(environ, fake)

    assert openbao.SECRET_ID not in environ
    assert openbao.TAILNET_KEY not in environ


def test_no_secret_is_put_into_the_environment() -> None:
    environ = identity()

    fetched(environ, FakeOpenBao())

    assert not set(SECRETS) & set(environ)
    assert not set(SECRETS.values()) & set(environ.values())


def test_the_tailnet_is_joined_before_the_login_and_left_after_it_ended() -> None:
    events: list[str] = []
    fake = FakeOpenBao(events=events)
    FakeTailnet.events = events

    fetched(identity(), fake)

    assert events == [
        "join",
        f"ask {LOGIN_PATH}",
        f"ask {READ_PATH}",
        f"ask {END_PATH}",
        "leave",
    ]
    assert fake.ended == [TOKEN]


def test_the_tailnet_is_left_when_the_read_is_refused() -> None:
    fake = FakeOpenBao()
    fake.instead[READ_PATH] = [(403, {"errors": ["permission denied"]})]

    with pytest.raises(ImproperlyConfigured, match="403"):
        fetched(identity(), fake)

    assert fake.ended == [TOKEN]
    assert FakeTailnet.events == ["join", "leave"]


@pytest.mark.parametrize(
    "refusal",
    [OSError("no daemon"), subprocess.TimeoutExpired("tailscale", 90)],
)
def test_a_tailnet_that_cannot_start_does_not_start_the_app(
    refusal: Exception,
) -> None:
    fake = FakeOpenBao()
    FakeTailnet.refuse = refusal

    with pytest.raises(ImproperlyConfigured, match="tailnet could not be joined") as r:
        fetched(identity(), fake)

    assert fake.asked == []
    for value in (SECRET_ID, TAILNET_KEY):
        assert value not in str(r.value)


def test_the_app_starts_when_the_login_could_not_be_ended(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeOpenBao()
    fake.instead[END_PATH] = [OSError("the connection was cut")]

    with caplog.at_level(logging.WARNING, logger="randirandi.openbao"):
        read = fetched(identity(), fake)

    assert read["RANDIRANDI_SECRET_KEY"] == DJANGO_KEY
    assert "was not ended" in caplog.text
    assert TOKEN not in caplog.text


def test_what_is_shown_of_the_secrets_is_how_many() -> None:
    read = fetched(identity(), FakeOpenBao())

    for shown in (repr(read), str(read), f"{read}"):
        assert shown == "<the environment, with 3 secrets from OpenBao>"


def test_a_secret_that_is_also_in_the_environment_does_not_start() -> None:
    environ = identity(RANDIRANDI_SECRET_KEY=LEFT_BEHIND)

    with pytest.raises(ImproperlyConfigured, match="RANDIRANDI_SECRET_KEY") as refusal:
        fetched(environ, FakeOpenBao())

    assert "nowhere else" in str(refusal.value)
    assert LEFT_BEHIND not in str(refusal.value)
    assert DJANGO_KEY not in str(refusal.value)


def test_a_wrong_secret_id_is_refused_once_and_not_repeated() -> None:
    fake = FakeOpenBao()
    environ = identity()
    environ[openbao.SECRET_ID] = "made-up-wrong-secret-id"

    with pytest.raises(ImproperlyConfigured) as refusal:
        fetched(environ, fake)

    assert str(refusal.value) == (
        "The secrets were not fetched: OpenBao answered 400 when the AppRole logged in."
    )
    # A refusal is not asked again, and nothing was there to end.
    assert fake.paths() == [LOGIN_PATH]
    assert "made-up-wrong-secret-id" not in str(refusal.value)


def test_a_refusal_repeats_nothing_the_answer_said() -> None:
    fake = FakeOpenBao()
    fake.instead[READ_PATH] = [(422, {"errors": [SECRET_ID, TOKEN]})]

    with pytest.raises(ImproperlyConfigured) as refusal:
        fetched(identity(), fake)

    said = str(refusal.value)
    assert said.endswith("answered 422 when the secrets were read.")
    assert SECRET_ID not in said
    assert TOKEN not in said


def test_openbao_away_is_asked_three_times_and_then_the_app_does_not_start() -> None:
    fake = FakeOpenBao()
    fake.instead[LOGIN_PATH] = [
        OSError("no address"),
        TimeoutError("no answer in time"),
        (503, None),
    ]
    waits: list[float] = []

    with pytest.raises(ImproperlyConfigured, match="answered 503") as refusal:
        openbao.load(
            identity(), "sandbox", ask=fake, tailnet=FakeTailnet, sleep=waits.append
        )

    assert fake.paths() == [LOGIN_PATH] * 3
    assert waits == [2.0, 4.0]
    assert SECRET_ID not in str(refusal.value)
    assert FakeTailnet.events == ["join", "leave"]


def test_openbao_back_at_the_second_try_is_enough() -> None:
    fake = FakeOpenBao()
    fake.instead[LOGIN_PATH] = [OSError("the connection was cut")]
    fake.instead[READ_PATH] = [(429, {"errors": ["rate limit"]})]

    read = fetched(identity(), fake)

    assert read["RANDIRANDI_DB_APP_PASSWORD"] == APP_PASSWORD
    assert fake.paths() == [LOGIN_PATH, LOGIN_PATH, READ_PATH, READ_PATH, END_PATH]


@pytest.mark.parametrize(
    "answer",
    [
        None,
        [],
        {"data": "none"},
        {"data": {"data": "none"}},
        {"data": {"data": []}},
        {"data": {"data": {"RANDIRANDI_SECRET_KEY": 1}}},
        {"data": {"data": {"RANDIRANDI_SECRET_KEY": None}}},
    ],
)
def test_an_answer_in_an_unknown_form_does_not_start(answer: Any) -> None:
    fake = FakeOpenBao()
    fake.instead[READ_PATH] = [(200, answer)]

    with pytest.raises(ImproperlyConfigured, match="a form this app does not know"):
        fetched(identity(), fake)

    assert fake.ended == [TOKEN]


@pytest.mark.parametrize(
    "answer",
    [
        None,
        {},
        {"auth": None},
        {"auth": {"client_token": ""}},
        {"auth": {"client_token": 1}},
    ],
)
def test_a_login_without_a_token_does_not_start(answer: Any) -> None:
    fake = FakeOpenBao()
    fake.instead[LOGIN_PATH] = [(200, answer)]

    with pytest.raises(ImproperlyConfigured, match="a form this app does not know"):
        fetched(identity(), fake)

    assert fake.paths() == [LOGIN_PATH]


def test_an_environment_without_secrets_does_not_start() -> None:
    with pytest.raises(ImproperlyConfigured, match="holds none"):
        fetched(identity(), FakeOpenBao(secrets={}))


def test_the_origin_and_the_names_are_fixed_in_the_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("RANDIRANDI_OPENBAO_ORIGIN", "RANDIRANDI_OPENBAO_MOUNT"):
        monkeypatch.setenv(name, "https://elsewhere.example")

    assert openbao.ORIGIN == "https://family-01.tail154c99.ts.net:18463"
    assert openbao.LOGIN_PATH == "/v1/auth/randirandi/login"
    assert (
        openbao.entry_path("production") == "/v1/kv/data/randirandi/production/runtime"
    )
    assert openbao.TAG == "tag:randirandi-runtime"


class Stand(http.server.BaseHTTPRequestHandler):
    """A server on this machine that stands in for the address, to see what
    a question really carries. It sends every /first on to /elsewhere."""

    seen: ClassVar[list[tuple[str, str, dict[str, str], bytes]]] = []

    def answer(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        Stand.seen.append(
            (self.command, self.path, dict(self.headers), self.rfile.read(length))
        )
        if self.path == "/first":
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        told = b'{"heard": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(told)))
        self.end_headers()
        self.wfile.write(told)

    do_GET = do_POST = answer  # noqa: N815

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def stand(monkeypatch: pytest.MonkeyPatch) -> Iterator[type[Stand]]:
    Stand.seen = []
    server = http.server.HTTPServer(("127.0.0.1", 0), Stand)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(openbao, "ORIGIN", f"http://127.0.0.1:{server.server_port}")
    try:
        yield Stand
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_a_question_carries_the_login_and_says_who_asks(stand: type[Stand]) -> None:
    status, told = openbao._ask("POST", "/ask", body={"a": "b"}, token=TOKEN)

    assert (status, told) == (200, {"heard": True})
    [(method, path, headers, sent)] = stand.seen
    assert (method, path, sent) == ("POST", "/ask", b'{"a": "b"}')
    assert headers["X-Vault-Token"] == TOKEN
    assert headers["User-Agent"] == "randirandi"
    assert "Authorization" not in headers


def test_a_question_is_not_sent_on_to_another_address(stand: type[Stand]) -> None:
    status, told = openbao._ask("GET", "/first", token=TOKEN)

    assert (status, told) == (302, None)
    assert [path for _, path, _, _ in stand.seen] == ["/first"]


def test_a_proxy_named_in_the_environment_is_not_used(
    stand: type[Stand], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy"):
        # Nothing listens there: a question that went that way would fail.
        monkeypatch.setenv(name, "http://127.0.0.1:1")

    status, _ = openbao._ask("GET", "/ask")

    assert status == 200
    assert len(stand.seen) == 1


def test_https_goes_only_through_the_proxy_of_the_node() -> None:
    import urllib.request

    [handler] = [
        h
        for h in vars(openbao._opener())["handlers"]
        if isinstance(h, urllib.request.ProxyHandler)
    ]

    assert vars(handler)["proxies"] == {"https": "http://127.0.0.1:1055"}


# The node, played by fakes for the two programs it starts.
class FakeDaemon:
    def __init__(self, argv: list[str], *, dies: bool = False) -> None:
        self.argv = argv
        self.running = not dies
        self.stopped: list[str] = []
        socket = next(a for a in argv if a.startswith("--socket="))[len("--socket=") :]
        self.socket = socket
        if not dies:
            Path(socket).touch()

    def poll(self) -> int | None:
        return None if self.running else 1

    def terminate(self) -> None:
        self.running = False
        self.stopped.append("terminate")

    def kill(self) -> None:
        self.running = False
        self.stopped.append("kill")

    def wait(self, timeout: float) -> int:
        return 0


class Programs:
    """Keeps every command the node ran, and what the key file looked like
    when `up` ran."""

    def __init__(self, *, up_exit: int = 0, daemon_dies: bool = False) -> None:
        self.commands: list[list[str]] = []
        self.up_exit = up_exit
        self.daemon_dies = daemon_dies
        self.daemon: FakeDaemon | None = None
        self.key_file: tuple[str, int] | None = None
        self.key_path = ""

    def popen(self, argv: list[str], **kwargs: Any) -> FakeDaemon:
        self.commands.append(argv)
        self.daemon = FakeDaemon(argv, dies=self.daemon_dies)
        return self.daemon

    def run(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        self.commands.append(argv)
        code = 0
        if "up" in argv:
            self.key_path = next(a for a in argv if a.startswith("--auth-key=file:"))[
                len("--auth-key=file:") :
            ]
            mode = stat.S_IMODE(Path(self.key_path).stat().st_mode)
            self.key_file = (Path(self.key_path).read_text(), mode)
            code = self.up_exit
        return subprocess.CompletedProcess(argv, code)

    def node(self, key: str = TAILNET_KEY) -> openbao.Tailnet:
        return openbao.Tailnet(
            key, "randirandi-sandbox", run=self.run, popen=self.popen, sleep=no_sleep
        )

    def home(self) -> Path:
        assert self.daemon is not None
        return Path(self.daemon.socket).parent


def test_the_node_joins_with_the_key_from_a_private_file_and_never_an_argument() -> (
    None
):
    programs = Programs()

    with programs.node():
        up = next(c for c in programs.commands if "up" in c)
        assert programs.key_file == (
            TAILNET_KEY + "?ephemeral=true&preauthorized=true",
            0o600,
        )
        assert not Path(programs.key_path).exists()

    flat = " ".join(" ".join(c) for c in programs.commands)
    assert TAILNET_KEY not in flat
    assert up[0] == "/usr/local/bin/tailscale"
    assert up[2:] == [
        "up",
        f"--auth-key=file:{programs.key_path}",
        "--advertise-tags=tag:randirandi-runtime",
        "--hostname=randirandi-sandbox",
        "--accept-dns=false",
        "--accept-routes=false",
        "--shields-up",
        "--timeout=60s",
    ]


def test_the_daemon_runs_in_userspace_with_a_proxy_and_state_in_memory() -> None:
    programs = Programs()

    with programs.node():
        pass

    daemon = programs.commands[0]
    assert daemon[0] == "/usr/local/bin/tailscaled"
    assert "--tun=userspace-networking" in daemon
    assert "--outbound-http-proxy-listen=127.0.0.1:1055" in daemon
    assert "--state=mem:" in daemon
    home = next(a for a in daemon if a.startswith("--socket="))
    assert home.startswith("--socket=" + str(Path(programs.home())))


def test_a_key_that_has_its_own_options_keeps_them() -> None:
    programs = Programs()

    with programs.node("tskey-auth-made-up?ephemeral=false"):
        pass

    assert programs.key_file is not None
    assert programs.key_file[0] == "tskey-auth-made-up?ephemeral=false"


def test_the_node_logs_out_stops_and_removes_its_directory() -> None:
    programs = Programs()

    with programs.node():
        home = programs.home()
        assert home.is_dir()
        assert stat.S_IMODE(home.stat().st_mode) == 0o700

    assert any("logout" in c for c in programs.commands)
    assert programs.daemon is not None
    assert programs.daemon.stopped == ["terminate"]
    assert not home.exists()


def test_the_node_is_left_when_the_read_inside_it_fails() -> None:
    programs = Programs()

    with pytest.raises(RuntimeError), programs.node():
        home = programs.home()
        raise RuntimeError("the read failed")

    assert any("logout" in c for c in programs.commands)
    assert not home.exists()


def test_a_refused_join_still_logs_out_stops_and_cleans_up() -> None:
    programs = Programs(up_exit=1)

    with (
        pytest.raises(ImproperlyConfigured, match="exited 1") as refusal,
        programs.node(),
    ):
        pass

    assert programs.daemon is not None
    assert programs.daemon.stopped == ["terminate"]
    assert any("logout" in c for c in programs.commands)
    assert not programs.home().exists()
    assert not Path(programs.key_path).exists()
    assert TAILNET_KEY not in str(refusal.value)


def test_a_daemon_that_does_not_start_is_refused_and_cleaned_up() -> None:
    programs = Programs(daemon_dies=True)

    with (
        pytest.raises(ImproperlyConfigured, match="tailnet could not be joined"),
        programs.node(),
    ):
        pass

    assert [c for c in programs.commands if "up" in c] == []
    assert not programs.home().exists()


# The settings, loaded in a process of their own with a made-up identity,
# OpenBao played by the fake above and the tailnet by its fake. It prints what
# holds, as yes and no, and never a value.
SETTINGS_PROBE = """
import os, sys
sys.path.insert(0, os.environ["PROBE_ROOT"])
from tests.test_openbao import (
    APP_PASSWORD, SECRET_ID, TAILNET_KEY, SECRETS, FakeOpenBao, FakeTailnet,
)
from randirandi import openbao
fake = FakeOpenBao({**SECRETS, "RANDIRANDI_ACCESS_GATE_PASSWORD": "made-up-" * 4})
openbao._ask = fake
openbao.Tailnet = FakeTailnet
import django
django.setup()
from django.conf import settings
held = set(SECRETS.values()) | {SECRET_ID, TAILNET_KEY}
print("asked", ",".join(fake.paths()))
print("tailnet", ",".join(FakeTailnet.events))
database = settings.DATABASES["default"]
print("database password is the app's", database["PASSWORD"] == APP_PASSWORD)
print("secret key fetched", settings.SECRET_KEY == SECRETS["RANDIRANDI_SECRET_KEY"])
gate = settings.ACCESS_GATE_PASSWORD
print("gate on", bool(settings.SWITCHES.access_gate and len(gate) == 32))
print("environment clean", not held & set(os.environ.values()))
left = set(openbao.SECRETS_OF_THE_IDENTITY) & set(os.environ)
print("secrets of the identity gone", not left)
print("no setting holds them all", not hasattr(settings, "_environ"))
"""


def probe_settings(
    probe: str = SETTINGS_PROBE, **more: str
) -> subprocess.CompletedProcess[str]:
    environ = {
        "PATH": os.environ["PATH"],
        "PROBE_ROOT": str(ROOT),
        "DJANGO_SETTINGS_MODULE": "randirandi.settings",
        "RANDIRANDI_ALLOWED_HOSTS": "harbourview.sandbox.example",
        "RANDIRANDI_ORGANIZATION_DOMAIN": "sandbox.example",
        "RANDIRANDI_SENDER": "Fictional <post@sandbox.example>",
        "RANDIRANDI_DB_HOST": "none",
        "RANDIRANDI_DB_NAME": "randirandi",
        "RANDIRANDI_DB_USER": "randirandi_app",
        **identity(),
        **more,
    }
    return subprocess.run(  # noqa: S603
        [sys.executable, "-c", probe],
        cwd=ROOT,
        env=environ,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_the_settings_read_their_secrets_from_what_was_fetched() -> None:
    done = probe_settings()

    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.splitlines() == [
        f"asked {LOGIN_PATH},{READ_PATH},{END_PATH}",
        "tailnet join,leave",
        "database password is the app's True",
        "secret key fetched True",
        "gate on True",
        "environment clean True",
        "secrets of the identity gone True",
        "no setting holds them all True",
    ]


def test_a_password_handed_over_with_the_user_is_the_one_used() -> None:
    # The one run of the migrations: the owner of the tables, with a password
    # made for that run, and no identity.
    environ = {
        "PATH": os.environ["PATH"],
        "DJANGO_SETTINGS_MODULE": "randirandi.settings",
        "RANDIRANDI_ENVIRONMENT": "sandbox",
        "RANDIRANDI_ALLOWED_HOSTS": "harbourview.sandbox.example",
        "RANDIRANDI_ORGANIZATION_DOMAIN": "sandbox.example",
        "RANDIRANDI_SENDER": "Fictional <post@sandbox.example>",
        "RANDIRANDI_SECRET_KEY": "made-up-for-one-run",
        "RANDIRANDI_DB_HOST": "none",
        "RANDIRANDI_DB_NAME": "randirandi",
        "RANDIRANDI_DB_USER": "randirandi_owner",
        "RANDIRANDI_DB_PASSWORD": "made-up-for-one-run",
    }
    code = (
        "import django; django.setup(); from django.conf import settings; "
        "d = settings.DATABASES['default']; "
        "print(d['USER'], d['PASSWORD'] == 'made-up-for-one-run')"
    )

    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        cwd=ROOT,
        env=environ,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.split() == ["randirandi_owner", "True"]


GATE_ITEM = '{**SECRETS, "RANDIRANDI_ACCESS_GATE_PASSWORD": "made-up-" * 4}'


def test_a_deployed_sandbox_starts_opened_on_purpose() -> None:
    probe = SETTINGS_PROBE.replace(
        GATE_ITEM, '{**SECRETS, "RANDIRANDI_SANDBOX_OPEN": "on"}'
    )
    assert probe != SETTINGS_PROBE

    done = probe_settings(probe)

    assert done.returncode == 0, done.stderr[-2000:]
    assert "gate on False" in done.stdout.splitlines()
    for value in (*SECRETS.values(), SECRET_ID, TAILNET_KEY):
        assert value not in done.stderr


def test_a_deployed_sandbox_without_gate_or_opening_does_not_start() -> None:
    probe = SETTINGS_PROBE.replace(GATE_ITEM, "SECRETS")
    assert probe != SETTINGS_PROBE

    done = probe_settings(probe)

    assert done.returncode != 0
    assert "A deployed sandbox starts with its access gate or opened" in done.stderr
    for value in (*SECRETS.values(), SECRET_ID, TAILNET_KEY):
        assert value not in done.stderr


# Django reads the settings a second time when the first reading failed. It
# gets the same answer, and OpenBao is not asked again.
TWICE_PROBE = """
import os, sys
sys.path.insert(0, os.environ["PROBE_ROOT"])
from tests.test_openbao import LOGIN_PATH, SECRETS, FakeOpenBao, FakeTailnet
from randirandi import openbao
fake = FakeOpenBao({**SECRETS, "RANDIRANDI_ACCESS_GATE_PASSWORD": "made-up-" * 4})
if os.environ.get("PROBE_REFUSES"):
    fake.instead[LOGIN_PATH] = [(400, {"errors": ["invalid role or secret ID"]})]
openbao._ask = fake
openbao.Tailnet = FakeTailnet
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
for _ in range(2):
    try:
        settings.SECRET_KEY
    except ImproperlyConfigured as refusal:
        print(refusal)
print("asked", ",".join(fake.paths()))
"""


def test_a_refusal_is_the_same_at_a_second_reading_of_the_settings() -> None:
    done = probe_settings(TWICE_PROBE, PROBE_REFUSES="1")

    refusal = (
        "The secrets were not fetched: OpenBao answered 400 when the AppRole logged in."
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.splitlines() == [refusal, refusal, f"asked {LOGIN_PATH}"]


def test_what_else_stops_the_start_is_said_at_a_second_reading_too() -> None:
    done = probe_settings(TWICE_PROBE, RANDIRANDI_ALLOWED_HOSTS="")

    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.splitlines() == [
        "RANDIRANDI_ALLOWED_HOSTS is not set.",
        "RANDIRANDI_ALLOWED_HOSTS is not set.",
        f"asked {LOGIN_PATH},{READ_PATH},{END_PATH}",
    ]


@pytest.mark.parametrize("state,enabled", [("closed", True), ("open", False)])
def test_production_settings_apply_explicit_state_with_password_kept_in_openbao(
    state: str, enabled: bool
) -> None:
    probe = (
        SETTINGS_PROBE.replace(
            GATE_ITEM,
            '{**SECRETS, "RANDIRANDI_ACCESS_GATE_PASSWORD": "made-up-" * 4, '
            '"RANDIRANDI_SMTP_USER": "made-up-project", '
            '"RANDIRANDI_SMTP_PASSWORD": "made-up-smtp-password"}',
        )
        + '\nprint("effective password", bool(settings.ACCESS_GATE_PASSWORD))\n'
    )
    result = probe_settings(
        probe,
        RANDIRANDI_ENVIRONMENT="production",
        RANDIRANDI_ACCESS_GATE_STATE=state,
    )
    assert result.returncode == 0, result.stderr
    assert f"gate on {enabled}" in result.stdout
    assert f"effective password {enabled}" in result.stdout
    assert "environment clean True" in result.stdout
    assert "made-up-smtp-password" not in result.stdout + result.stderr

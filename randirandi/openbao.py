# SPDX-License-Identifier: AGPL-3.0-only
"""The secrets, fetched from OpenBao when the process starts.

A deployed container holds three things: the role id of its AppRole (not a
secret), the AppRole's secret id and a key to join the owner's tailnet. With
the key the process joins the tailnet for the length of one read, logs in at
OpenBao's own door with the AppRole, reads its environment's one entry and
keeps the values in memory. They are not written to disk and not put into the
process environment, so a process started from this one does not get them.
Both secrets are taken out of the environment for the same reason, and the
login, the tailnet node and the daemon end as soon as the entry is read.

With no identity in the environment, on the laptop and in the tests, nothing
is fetched and the environment is all the settings read.

The origin, the mount, the tailnet tag and the entry's name are fixed here:
nothing in the environment can send the secret id anywhere else.

Nothing here prints a value: not a key, not a login and not a secret.
"""

import contextlib
import http.client
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, Protocol, Self

from django.core.exceptions import ImproperlyConfigured

logger = logging.getLogger(__name__)

# The secret id is sent to this address and to no other: OpenBao's door on
# the owner's tailnet, reached through the node this process joins.
ORIGIN = "https://family-01.tail154c99.ts.net:18463"
LOGIN_PATH = "/v1/auth/randirandi/login"
END_PATH = "/v1/auth/token/revoke-self"
TAG = "tag:randirandi-runtime"
ENVIRONMENTS = ("production", "sandbox")

# tailscaled's own outbound proxy, on this machine only.
PROXY = "127.0.0.1:1055"
TAILSCALE_DIR = "/usr/local/bin"

# The identity. The first is not a secret; the other two are.
ROLE_ID = "RANDIRANDI_OPENBAO_ROLE_ID"
SECRET_ID = "RANDIRANDI_OPENBAO_SECRET_ID"  # noqa: S105
TAILNET_KEY = "RANDIRANDI_TAILNET_KEY"
IDENTITY = (ROLE_ID, SECRET_ID, TAILNET_KEY)
SECRETS_OF_THE_IDENTITY = (SECRET_ID, TAILNET_KEY)

TIMEOUT_SECONDS = 15
TRIES = 3
WAIT_SECONDS = 2.0
READ_LIMIT = 1_000_001

UNKNOWN_FORM = (
    "The secrets were not fetched: OpenBao answered in a form this app does not know."
)
TAILNET_DOWN = "The secrets were not fetched: the tailnet could not be joined."


def entry_path(environment: str) -> str:
    return f"/v1/kv/data/randirandi/{environment}/runtime"


class Ask(Protocol):
    """One question to OpenBao: the status, and what it answered."""

    def __call__(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, str] | None = None,
        token: str | None = None,
    ) -> tuple[int, Any]: ...


class Daemon(Protocol):
    """What the node asks of the program it started."""

    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    def wait(self, timeout: float) -> int: ...


type TailnetFactory = Callable[[str, str], AbstractContextManager[object]]


class Held(Mapping[str, str]):
    """The environment with the secrets over it. Shows names, never values."""

    def __init__(self, environ: Mapping[str, str], secrets: Mapping[str, str]) -> None:
        self._values = {**environ, **secrets}
        self._secrets = len(secrets)

    def __getitem__(self, name: str) -> str:
        return self._values[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"<the environment, with {self._secrets} secrets from OpenBao>"


class Tailnet:
    """tailscaled in userspace for the length of the read: an ephemeral,
    tagged join with the key from a 0600 file (never an argument), a proxy on
    this machine, then logout and stop. Its files are in a private directory
    that is removed on the way out, also when the join failed."""

    def __init__(
        self,
        key: str,
        hostname: str,
        *,
        run: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
        popen: Callable[..., Daemon] = subprocess.Popen,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._key = key
        self._hostname = hostname
        self._run = run
        self._popen = popen
        self._sleep = sleep
        self._home = ""
        self._daemon: Daemon | None = None

    def _cli(
        self, *args: str, timeout: float = 30
    ) -> subprocess.CompletedProcess[bytes]:
        return self._run(
            [
                f"{TAILSCALE_DIR}/tailscale",
                f"--socket={self._home}/tailscaled.sock",
                *args,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )

    def __enter__(self) -> Self:
        self._home = tempfile.mkdtemp(prefix="randirandi-tailnet-")
        socket = Path(self._home) / "tailscaled.sock"
        try:
            daemon = self._popen(
                [
                    f"{TAILSCALE_DIR}/tailscaled",
                    "--tun=userspace-networking",
                    f"--outbound-http-proxy-listen={PROXY}",
                    "--state=mem:",
                    f"--statedir={self._home}/state",
                    f"--socket={socket}",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._daemon = daemon
            for _ in range(40):
                if socket.exists() or daemon.poll() is not None:
                    break
                self._sleep(0.25)
            if daemon.poll() is not None or not socket.exists():
                raise ImproperlyConfigured(TAILNET_DOWN)
            key = self._key
            key += "" if "?" in key else "?ephemeral=true&preauthorized=true"
            path = Path(self._home) / "key"
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w") as handle:
                handle.write(key)
            try:
                joined = self._cli(
                    "up",
                    f"--auth-key=file:{path}",
                    f"--advertise-tags={TAG}",
                    f"--hostname={self._hostname}",
                    "--accept-dns=false",
                    "--accept-routes=false",
                    "--shields-up",
                    "--timeout=60s",
                    timeout=90,
                )
            finally:
                path.unlink()
            if joined.returncode != 0:
                raise ImproperlyConfigured(
                    f"{TAILNET_DOWN[:-1]} (tailscale up exited {joined.returncode})."
                )
        except BaseException:
            self._close()
            raise
        return self

    def _close(self) -> None:
        daemon = self._daemon
        self._daemon = None
        try:
            if daemon is not None and daemon.poll() is None:
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    self._cli("logout", timeout=20)
                daemon.terminate()
                try:
                    daemon.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    daemon.kill()
                    daemon.wait(timeout=10)
        finally:
            if self._home:
                shutil.rmtree(self._home, ignore_errors=True)
                self._home = ""

    def __exit__(self, *exc: object) -> None:
        self._close()


# What this process's one read of OpenBao gave: the secrets, or the refusal.
_once: list[Mapping[str, str] | ImproperlyConfigured] = []


def at_start(environment: str) -> Mapping[str, str]:
    """What this process reads its settings from. OpenBao is asked once for
    each process, whatever it answers: Django reads the settings a second
    time when the first reading failed, and gets the same answer."""
    if not _once:
        try:
            _once.append(load(os.environ, environment))
        except ImproperlyConfigured as refusal:
            _once.append(refusal)
    read = _once[0]
    if isinstance(read, ImproperlyConfigured):
        raise read
    return read


def load(
    environ: MutableMapping[str, str],
    environment: str,
    *,
    ask: Ask | None = None,
    tailnet: TailnetFactory | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Mapping[str, str]:
    """What the settings read: the environment, and with an identity in it
    the secrets of this environment from OpenBao as well."""
    # Out of the environment first, so that nothing started from here gets
    # them, whatever follows.
    secret_id = environ.pop(SECRET_ID, "")
    tailnet_key = environ.pop(TAILNET_KEY, "")
    given = {
        ROLE_ID: environ.get(ROLE_ID, ""),
        SECRET_ID: secret_id,
        TAILNET_KEY: tailnet_key,
    }
    if not any(given.values()):
        return environ
    missing = [name for name in IDENTITY if not given[name]]
    if missing:
        raise ImproperlyConfigured(
            "Half an identity is in the environment: "
            + ", ".join(missing)
            + " is not set. With none of the three, nothing is fetched."
        )
    if environment not in ENVIRONMENTS:
        raise ImproperlyConfigured(
            "The secrets were not fetched: the environment is neither production "
            "nor sandbox."
        )

    join = tailnet or Tailnet
    try:
        with join(tailnet_key, f"randirandi-{environment}"):
            secrets = fetch(
                environ[ROLE_ID],
                secret_id,
                environment,
                ask=ask or _ask,
                sleep=sleep,
            )
    except OSError, subprocess.SubprocessError:
        raise ImproperlyConfigured(TAILNET_DOWN) from None
    twice = sorted(name for name in secrets if environ.get(name))
    if twice:
        raise ImproperlyConfigured(
            "In the environment and in OpenBao: "
            + ", ".join(twice)
            + ". A secret rests in OpenBao and nowhere else."
        )
    return Held(environ, secrets)


def fetch(
    role_id: str,
    secret_id: str,
    environment: str,
    *,
    ask: Ask,
    sleep: Callable[[float], None],
) -> dict[str, str]:
    """Logs in, reads the environment's entry and ends the login."""
    told = _call(
        ask,
        sleep,
        "when the AppRole logged in",
        "POST",
        LOGIN_PATH,
        body={"role_id": role_id, "secret_id": secret_id},
    )
    auth = told.get("auth") if isinstance(told, dict) else None
    token = auth.get("client_token") if isinstance(auth, dict) else None
    if not isinstance(token, str) or not token:
        raise ImproperlyConfigured(UNKNOWN_FORM)
    try:
        told = _call(
            ask,
            sleep,
            "when the secrets were read",
            "GET",
            entry_path(environment),
            token=token,
        )
        return _secrets(told)
    finally:
        _end(ask, token)


def _secrets(told: Any) -> dict[str, str]:
    outer = told.get("data") if isinstance(told, dict) else None
    fields = outer.get("data") if isinstance(outer, dict) else None
    if not isinstance(fields, dict):
        raise ImproperlyConfigured(UNKNOWN_FORM)
    secrets: dict[str, str] = {}
    for name, value in fields.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise ImproperlyConfigured(UNKNOWN_FORM)
        secrets[name] = value
    if not secrets:
        raise ImproperlyConfigured(
            "The secrets were not fetched: OpenBao holds none for this environment."
        )
    return secrets


def _call(
    ask: Ask,
    sleep: Callable[[float], None],
    when: str,
    method: str,
    path: str,
    *,
    body: Mapping[str, str] | None = None,
    token: str | None = None,
) -> Any:
    """Asks, and asks again when OpenBao is away or busy. A refusal is not
    asked twice. What it said is never repeated: only its status."""
    answer = "did not answer"
    for attempt in range(TRIES):
        if attempt:
            sleep(WAIT_SECONDS * attempt)
        try:
            status, told = ask(method, path, body=body, token=token)
        except OSError, http.client.HTTPException:
            answer = "did not answer"
            continue
        if status == 200:
            return told
        answer = f"answered {status}"
        if status < 500 and status != 429:
            break
    raise ImproperlyConfigured(
        f"The secrets were not fetched: OpenBao {answer} {when}."
    )


def _end(ask: Ask, token: str) -> None:
    """Ends the login the fetch made. If that fails the app still starts: the
    login ends by itself, at the time set on the role."""
    try:
        status, _ = ask("POST", END_PATH, token=token)
    except OSError, http.client.HTTPException:
        status = 0
    if status not in (200, 204):
        logger.warning(
            "the login to OpenBao was not ended (%s); it ends by itself",
            status or "no answer",
        )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the secret id or the login to another address."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _opener() -> urllib.request.OpenerDirector:
    # Only through the tailnet node's proxy: none named in the environment.
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"https": f"http://{PROXY}"}), _NoRedirect
    )


def _ask(
    method: str,
    path: str,
    *,
    body: Mapping[str, str] | None = None,
    token: str | None = None,
) -> tuple[int, Any]:
    headers = {"Accept": "application/json", "User-Agent": "randirandi"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if token is not None:
        headers["X-Vault-Token"] = token
    request = urllib.request.Request(  # noqa: S310
        ORIGIN + path,
        data=None if body is None else json.dumps(dict(body)).encode(),
        method=method,
        headers=headers,
    )
    try:
        with _opener().open(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status, _json(response.read(READ_LIMIT))
    except urllib.error.HTTPError as error:
        with error:
            return error.code, _json(error.read(READ_LIMIT))


def _json(raw: bytes) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return None

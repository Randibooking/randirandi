# SPDX-License-Identifier: AGPL-3.0-only
"""TLS-only SMTP settings; credentials stay in the process's OpenBao mapping."""

import contextlib
import logging
import re
import smtplib
import time
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextvars import ContextVar
from email.utils import make_msgid, parseaddr
from typing import Any

from django.core import mail
from django.core.exceptions import ImproperlyConfigured
from django.core.mail import EmailMessage
from django.core.mail.backends import smtp
from django.core.mail.backends.base import BaseEmailBackend
from django.core.mail.utils import DNS_NAME
from django.utils.encoding import punycode

logger = logging.getLogger(__name__)

# How long the first mail route (Scaleway) may take to accept a message before
# the second (Proton) is tried: the owner's "within about a minute" on the page
# werkbank/projects/randirandi/second-mail-route-2026-12-16/index.html
# (16 December 2026), after Scaleway's mail service took minutes to accept
# messages (incidents `2026-12-16-randirandi-mail-failed`, `-booking-mail`).
# Budgets: only a sign-in code, sent inside `waiting_until`, gives the first
# route up to this long. Every other mail (booking, notices, the job worker)
# keeps the configured 10 s per socket step, because the worker sends in turn
# and cannot wait a minute for each mail.
FIRST_WAIT = 60.0

CONSOLE = {"BACKEND": "django.core.mail.backends.console.EmailBackend"}

# The moment (time.monotonic()) until which an SMTP connection opened in this
# thread may wait for the provider; None: the configured timeout alone.
_wait_until: ContextVar[float | None] = ContextVar(
    "randirandi_smtp_wait_until", default=None
)


@contextlib.contextmanager
def waiting_until(deadline: float) -> Iterator[None]:
    """Within the block, an SMTP connection opened in this thread waits for the
    provider until `deadline` (a `time.monotonic()` moment) when that is
    longer than its configured timeout, never shorter. The deadline holds for
    the whole conversation, not for each step. The sandbox router's own SMTP
    connection is opened in the same thread, so it waits as well.

    On 16 December 2026 Scaleway's mail service took longer than the
    configured 10 seconds to accept four login codes in a row, and the member
    never got one (incident `2026-12-16-randirandi-mail-failed`). A login code
    is worth sending for as long as it can be used, so its sender waits that
    long and no longer."""
    token = _wait_until.set(deadline)
    try:
        yield
    finally:
        _wait_until.reset(token)


def _until(base: type[smtplib.SMTP], deadline: float) -> type[smtplib.SMTP]:
    """`base` whose every read and write gets the time left to `deadline` as
    its socket timeout. smtplib does all of its talking through `send` and
    `getreply` (the TLS handshake runs with the timeout the last of them set),
    and turns a timeout in either into `SMTPServerDisconnected`."""

    class Until(base):  # type: ignore[misc,valid-type]
        def _left(self) -> None:
            left = deadline - time.monotonic()
            if left <= 0:
                self.close()
                raise smtplib.SMTPServerDisconnected("The wait for the provider ended.")
            if self.sock is not None:
                self.sock.settimeout(left)

        def send(self, s: Any) -> None:
            self._left()
            super().send(s)

        def getreply(self) -> tuple[int, bytes]:
            self._left()
            reply: tuple[int, bytes] = super().getreply()
            return reply

    return Until


class SmtpBackend(smtp.EmailBackend):
    """Django's SMTP backend, with each message's Message-ID on the domain of
    its own From address, and a longer wait inside `waiting_until`.

    Django names the Message-ID after the machine (`socket.getfqdn()`); in a
    container that is a bare host name with no domain. On 21 November 2026
    every login code to Hotmail and Outlook.com went to junk with SPF, DKIM
    and DMARC passing, and this header was the one difference left in the
    message itself. A Message-ID the message already has is kept, and so is
    Django's when the From address has no usable domain. The id is set on
    the message itself, so sending the same message again keeps it.
    """

    # The waiting_until deadline this connection keeps, decided when it opens.
    _deadline: float | None = None

    @property
    def connection_class(self) -> type[smtplib.SMTP]:
        base: type[smtplib.SMTP] = super().connection_class
        # A test that replaces smtplib with a stand-in gets the stand-in.
        if self._deadline is None or not isinstance(base, type):
            return base
        return _until(base, self._deadline)

    def open(self) -> bool | None:
        deadline = _wait_until.get()
        if (
            self.connection is None
            and deadline is not None
            and self.timeout is not None
            and deadline - time.monotonic() > self.timeout
        ):
            self._deadline = deadline
            # Connecting, before any read or write, waits the time left too.
            self.timeout = deadline - time.monotonic()
        return super().open()

    def close(self) -> None:
        try:
            super().close()
        finally:
            # A reopened connection decides its wait afresh.
            self._deadline = None

    def send_messages(self, email_messages: Sequence[EmailMessage]) -> int:
        for message in email_messages:
            _give_message_id(message)
        return super().send_messages(email_messages)


def _give_message_id(message: EmailMessage) -> None:
    headers = message.extra_headers
    if any(name.lower() == "message-id" for name in headers):
        return
    # The From header Django writes: an explicit one wins, as there.
    sender = str(headers.get("From", message.from_email))
    _local, at, domain = parseaddr(sender)[1].rpartition("@")
    if not at or not domain:
        return
    # A domain IDNA refuses is not usable: Django's own Message-ID stays.
    with contextlib.suppress(UnicodeError):
        headers["Message-ID"] = make_msgid(domain=punycode(domain))


class TwoRouteBackend(BaseEmailBackend):
    """Hands each message to the first mail route and, when that has not
    accepted it within `FIRST_WAIT`, or refuses it or fails, to the second.

    Per message: a stalled message never makes the others go twice. Inside
    `waiting_until(deadline)` the first route waits `min(FIRST_WAIT, time
    left)` and the second the time left after that; neither waits less than
    its own configured timeout. Outside it each keeps its configured timeout.
    Both attempts carry the same Message-ID, set on the message before the
    first.

    Budgets: sign-in codes, sent inside `waiting_until`, give the first route
    (Scaleway) up to `FIRST_WAIT` = 60 s. Every other mail (booking, notices,
    the worker) keeps the configured 10 s per socket step on each route; the
    worker sends in turn and cannot wait a minute for each mail.

    A refusal from the first route also goes to the second. Once the first
    route has accepted a message, a failure while closing its connection is
    not a failure of the send. When the deadline of `waiting_until` has passed
    after the first route, the code is dead and the second route is not
    started. With `fail_silently`, both routes failing returns 0.

    A first route that timed out after it had been sent the message's data may
    still deliver it, so a member can get the same mail twice. That is
    accepted (owner, 16 December 2026: a late mail is better than none).

    Logs name the route and the milliseconds, and the class of the first
    route's failure; never an address, a code or a body.
    """

    # Set by Django's base class from the `fail_silently` it is given.
    _fail_silently: bool

    def __init__(
        self,
        *,
        first: Mapping[str, Any],
        second: Mapping[str, Any],
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.first = dict(first)
        self.second = dict(second)

    def send_messages(self, email_messages: Sequence[EmailMessage]) -> int:
        sent = 0
        for message in email_messages:
            _give_message_id(message)
            if not any(n.lower() == "message-id" for n in message.extra_headers):
                message.extra_headers["Message-ID"] = make_msgid(domain=DNS_NAME)
            sent += self._send_one(message)
        return sent

    def _send_one(self, message: EmailMessage) -> int:
        started = time.monotonic()
        deadline = _wait_until.get()
        first_wait = (
            contextlib.nullcontext()
            if deadline is None
            else waiting_until(min(started + FIRST_WAIT, deadline))
        )
        try:
            with first_wait:
                if self._through("first", self.first, message):
                    logger.info(
                        "email handed over by the first route in %d ms",
                        _ms(started),
                    )
                    return 1
            reason = "refused"
        except Exception as error:  # noqa: BLE001 — only its class is logged
            # The exception text may hold a recipient or authentication material.
            reason = type(error).__name__
        logger.warning(
            "first mail route failed after %d ms (%s); trying the second",
            _ms(started),
            reason,
        )
        if deadline is not None and time.monotonic() >= deadline:
            logger.warning(
                "the code's wait ended after %d ms; the second route is not tried",
                _ms(started),
            )
            if self._fail_silently:
                return 0
            raise smtplib.SMTPServerDisconnected("The wait for the provider ended.")
        second_started = time.monotonic()
        try:
            handed = self._through("second", self.second, message)
        except Exception as error:
            logger.warning(
                "second mail route failed after %d ms (%s)",
                _ms(second_started),
                type(error).__name__,
            )
            if self._fail_silently:
                return 0
            raise
        if handed:
            logger.info(
                "email handed over by the second route in %d ms",
                _ms(second_started),
            )
            return 1
        logger.warning("second mail route refused the message")
        return 0

    @staticmethod
    def _through(alias: str, options: Mapping[str, Any], message: EmailMessage) -> int:
        # An alias marks the backend as made by the mailer, not directly.
        route = SmtpBackend(alias=alias, **options)
        try:
            # Opened here, so that send_messages leaves the closing to us: a
            # failure of QUIT after the message was accepted is not a failure.
            route.open()
            return route.send_messages([message]) or 0
        finally:
            with contextlib.suppress(Exception):
                route.close()


def _ms(started: float) -> int:
    return round((time.monotonic() - started) * 1000)


class SandboxRouter(BaseEmailBackend):
    """A sandbox that prints every message but those for real people it may
    reach, which are sent: the operator's own addresses, and the email of an
    active member an administrator added . A message with any other recipient is printed
    whole: it is never split.

    Members are read from the database for each message, so a member's later
    disabling or blocking stops real mail at once; nothing is cached. A
    member from an import (the made-up ones) is never mailed, and neither is
    an address that any other member also has without an add of their own.
    The permission ends when the member's email is changed after the add.
    The router exists only when RANDIRANDI_SANDBOX_MAIL_TO is not empty (it
    carries the SMTP settings); the deployed sandbox has the operator's list.
    """

    def __init__(self, *, allowed: Collection[str], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.allowed = {address.lower() for address in allowed}

    def send_messages(self, email_messages: Sequence[EmailMessage]) -> int:
        real = [message for message in email_messages if self._real(message)]
        printed = [message for message in email_messages if message not in real]
        sent = 0
        for alias, group in (("console", printed), ("smtp", real)):
            if group:
                with mail.mailers[alias] as connection:
                    sent += connection.send_messages(group) or 0
        return sent

    def _real(self, message: EmailMessage) -> bool:
        recipients = {address.lower() for address in message.recipients()}
        if not recipients:
            return False
        others = recipients - self.allowed
        return not others or others <= self._added_by_administrator(others)

    @staticmethod
    def _added_by_administrator(addresses: Collection[str]) -> set[str]:
        """The addresses that belong to an active member an administrator added
        (an "added member" audit event targets the member), where no other
        member, in any organization, has the address without such an event.
        Origin alone proves nothing: the first-administrator command sets it
        on any active member."""
        # Imported here: the settings module imports this one before the
        # models can load.
        from randirandi.core.audit_types import AuditAction
        from randirandi.core.models import AuditEvent, Member, MemberStatus

        members = list(
            Member.across_organizations.filter(email__in=addresses).values_list(
                "pk", "organization_id", "email", "status"
            )
        )
        # The permission is to the address the administrator typed. It ends when
        # an "changed member email" event follows the add: audit events hold ids
        # only, so the order of the two events (their ids) is what is compared.
        first_add: dict[tuple[int, int], int] = {}
        last_change: dict[tuple[int, int], int] = {}
        for action, organization, object_id, event_id in (
            AuditEvent.across_organizations.filter(
                action__in=[AuditAction.ADD_MEMBER, AuditAction.CHANGE_MEMBER_EMAIL],
                object_kind="member",
                object_id__in=[pk for pk, *_ in members],
            )
            .order_by("pk")
            .values_list("action", "organization_id", "object_id", "pk")
        ):
            if action == AuditAction.ADD_MEMBER:
                first_add.setdefault((organization, object_id), event_id)
            else:
                last_change[(organization, object_id)] = event_id
        added = {
            key
            for key, event_id in first_add.items()
            if last_change.get(key, 0) < event_id
        }
        found: set[str] = set()
        refused: set[str] = set()
        for pk, organization, email, status in members:
            if (organization, pk) not in added:
                refused.add(email)
            elif status == MemberStatus.ACTIVE:
                found.add(email)
        return found - refused


def mailers(
    environ: Mapping[str, str],
    *,
    console: bool,
    sandbox_to: Collection[str] = (),
) -> dict[str, Any]:
    if console and not sandbox_to:
        return {"default": CONSOLE}
    smtp = _smtp(environ)
    if console:
        return {
            "default": {
                "BACKEND": f"{__name__}.SandboxRouter",
                "OPTIONS": {"allowed": sorted(sandbox_to)},
            },
            "console": CONSOLE,
            "smtp": smtp,
        }
    return {"default": smtp}


def _smtp(environ: Mapping[str, str]) -> dict[str, Any]:
    first = _route(environ, "RANDIRANDI_SMTP", default_host="smtp.tem.scaleway.com")
    names = ("HOST", "SECURITY", "PORT", "USER", "PASSWORD")
    if not any(environ.get(f"RANDIRANDI_SECOND_SMTP_{name}") for name in names):
        return first
    second = _route(environ, "RANDIRANDI_SECOND_SMTP", default_host=None)
    return {
        "BACKEND": f"{__name__}.TwoRouteBackend",
        "OPTIONS": {"first": first["OPTIONS"], "second": second["OPTIONS"]},
    }


def _route(
    environ: Mapping[str, str], prefix: str, *, default_host: str | None
) -> dict[str, Any]:
    """One route's `SmtpBackend` settings from `<prefix>_HOST`, `_SECURITY`,
    `_PORT`, `_USER` and `_PASSWORD`. A route without a default host needs it."""
    host = environ.get(f"{prefix}_HOST", default_host or "")
    if default_host is None and not host:
        raise ImproperlyConfigured(f"{prefix}_HOST is required with the others.")
    if not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]{0,251}[a-zA-Z0-9])?", host):
        raise ImproperlyConfigured(f"{prefix}_HOST must be a hostname.")
    security = environ.get(f"{prefix}_SECURITY", "starttls")
    if security not in {"starttls", "tls"}:
        raise ImproperlyConfigured(f"{prefix}_SECURITY must be starttls or tls.")
    value = environ.get(f"{prefix}_PORT", "465" if security == "tls" else "587")
    if not re.fullmatch(r"[0-9]{1,5}", value) or not 1 <= int(value) <= 65535:
        raise ImproperlyConfigured(f"{prefix}_PORT must be a valid port.")
    credentials = {}
    for option, name in (
        ("username", f"{prefix}_USER"),
        ("password", f"{prefix}_PASSWORD"),
    ):
        credential = environ.get(name, "")
        if not credential:
            raise ImproperlyConfigured(
                f"{name} is required when email is really sent."
                if prefix == "RANDIRANDI_SMTP"
                else f"{name} is required with the other second-route settings."
            )
        credentials[option] = credential
    return {
        "BACKEND": f"{__name__}.SmtpBackend",
        "OPTIONS": {
            "host": host,
            "port": int(value),
            "use_tls": security == "starttls",
            "use_ssl": security == "tls",
            "timeout": 10,
            **credentials,
        },
    }

# SPDX-License-Identifier: AGPL-3.0-only
"""Durable email delivery without identity lookup in the request path."""

import contextlib
import logging
import re
import smtplib
import socket
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager
from datetime import timedelta
from threading import Barrier, Event, Thread
from typing import Any
from unittest import mock

import pytest
from django.core import mail
from django.core.mail import EmailMessage
from django.core.mail.backends.locmem import EmailBackend
from django.db import close_old_connections, connection, connections
from django.test import override_settings
from django.utils.module_loading import import_string

from randirandi.core import login_delivery
from randirandi.core.login_codes import LIFETIME, NETWORK_REQUEST_LIMIT, verify_code
from randirandi.core.login_delivery import enqueue_code, send_pending_codes
from randirandi.core.login_identity import identifier_digest
from randirandi.core.member_data import export_member, utc_now
from randirandi.core.models import LoginAttempt, LoginCode, LoginRequest, Member
from randirandi.core.retention import purge_organization
from randirandi.mail_configuration import mailers, waiting_until
from tests import made_up
from tests.capacity_app import application_login
from tests.fresh_code import fresh
from tests.mail_checks import check_system_mail
from tests.operator_erasure import erase

pytestmark = pytest.mark.django_db(transaction=True)
BROWSER = "fictional_browser_binding_only_123456789"
NETWORK = "192.0.2.48"


@pytest.fixture
def made() -> made_up.MadeUp:
    return made_up.everything()


def enqueue(made: made_up.MadeUp, identifier: str | None = None) -> str:
    return enqueue_code(
        organization=made.organization,
        identifier=made.member.email if identifier is None else identifier,
        browser=BROWSER,
        network=NETWORK,
    )


@pytest.mark.parametrize("by_phone", [False, True])
def test_worker_delivers_browser_bound_code_with_application_permissions(
    made: made_up.MadeUp, by_phone: bool
) -> None:
    with application_login():
        challenge = enqueue(made, made.member.phone if by_phone else None)
        assert not mail.outbox
        assert (
            not LoginCode.objects.of(made.organization)
            .filter(challenge=challenge)
            .exists()
        )
        row = LoginRequest.objects.of(made.organization).get(challenge=challenge)
        assert row.browser_digest != BROWSER
        assert row.identifier_digest == identifier_digest(
            made.organization.pk, made.member.phone if by_phone else made.member.email
        )
        assert made.member.email not in str(row.__dict__)
        assert made.member.phone not in str(row.__dict__)
        send_pending_codes()
        assert len(mail.outbox) == 1
        message = mail.outbox[0]
        assert message.to == [made.member.email]
        check_system_mail(message, made.organization, reply=False)
        match = re.search(r"\b[0-9]{6}\b", str(message.body))
        assert match is not None
        proof = verify_code(
            organization=made.organization,
            challenge=challenge,
            browser=BROWSER,
            code=match.group(),
            network=NETWORK,
        )
        assert proof is not None and proof.member == made.member
        assert (
            not LoginRequest.objects.of(made.organization)
            .filter(challenge=challenge)
            .exists()
        )
        send_pending_codes()
        assert len(mail.outbox) == 1


def test_queued_revoked_unknown_or_other_org_identity_never_receives_email(
    made: made_up.MadeUp,
) -> None:
    other = made_up.everything("elsewhere")
    enqueue(made)
    enqueue(made, "unknown@example.test")
    enqueue(made, other.member.email)
    Member.objects.of(made.organization).filter(pk=made.member.pk).update(
        status="disabled"
    )
    send_pending_codes()
    assert not mail.outbox
    assert (
        LoginAttempt.objects.of(made.organization)
        .filter(network=NETWORK, outcome="unknown")
        .count()
        == 3
    )


def test_queue_is_bounded_before_background_identity_lookup(
    made: made_up.MadeUp,
) -> None:
    for _ in range(22):
        enqueue(made, "unknown@example.test")
    assert (
        LoginRequest.objects.of(made.organization).filter(network=NETWORK).count() == 20
    )
    assert (
        LoginAttempt.objects.of(made.organization)
        .filter(network=NETWORK, outcome="limited")
        .count()
        == 2
    )
    send_pending_codes()
    assert (
        not LoginRequest.objects.of(made.organization).filter(network=NETWORK).exists()
    )
    assert not mail.outbox


def test_competing_workers_send_only_once(made: made_up.MadeUp) -> None:
    enqueue(made)
    barrier = Barrier(2)

    def run() -> None:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            send_pending_codes()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: run(), range(2)))
    assert len(mail.outbox) == 1


def test_provider_exception_is_not_logged_or_retried(
    made: made_up.MadeUp,
    caplog: pytest.LogCaptureFixture,
) -> None:
    challenge = enqueue(made)
    with mock.patch(
        "django.core.mail.backends.locmem.EmailBackend.send_messages",
        side_effect=RuntimeError("recipient private@example.test code 987654"),
    ) as send:
        send_pending_codes()
        send_pending_codes()
        assert send.call_count == 1
    assert "login email delivery failed" in caplog.text
    assert "private@example.test" not in caplog.text and "987654" not in caplog.text
    assert (
        not LoginRequest.objects.of(made.organization)
        .filter(challenge=challenge)
        .exists()
    )


def test_stale_queue_expires_and_personal_export_erasure_are_scoped(
    made: made_up.MadeUp,
) -> None:
    other = made_up.everything("elsewhere")
    challenge = enqueue(made)
    other_challenge = enqueue(other)
    exported = export_member(
        actor=made.administrator, member_id=made.member.pk, **fresh(made.administrator)
    )
    assert len(exported["login_requests"]) == 1
    assert set(exported["login_requests"][0]) == {"id", "at", "claimed_at"}
    erase(made, made.member.pk)
    assert (
        not LoginRequest.objects.of(made.organization)
        .filter(challenge=challenge)
        .exists()
    )
    row = LoginRequest.objects.of(other.organization).get(challenge=other_challenge)
    row.at = utc_now(None) - timedelta(minutes=10)
    row.save(update_fields=["at"])
    purge_organization(other.organization)
    assert (
        not LoginRequest.objects.of(other.organization)
        .filter(challenge=other_challenge)
        .exists()
    )
    send_pending_codes()
    assert not mail.outbox


def test_claimed_requests_are_not_counted_twice(made: made_up.MadeUp) -> None:
    moment = utc_now(None)
    challenge = enqueue(made)
    LoginRequest.objects.of(made.organization).filter(challenge=challenge).update(
        identifier_digest="",
        claimed_at=moment,
    )
    LoginAttempt.objects.of(made.organization).bulk_create(
        [
            LoginAttempt(
                organization=made.organization,
                at=moment,
                network=NETWORK,
                kind="request",
                outcome="unknown",
            )
            for _ in range(19)
        ]
    )
    twentieth = enqueue(made)
    assert (
        LoginRequest.objects.of(made.organization).filter(challenge=twentieth).exists()
    )
    twenty_first = enqueue(made)
    assert (
        not LoginRequest.objects.of(made.organization)
        .filter(challenge=twenty_first)
        .exists()
    )


def test_a_request_made_while_another_waits_gets_its_own_sender(
    made: made_up.MadeUp,
) -> None:
    """16 December 2026: a member asked again while Scaleway still held the
    first code. The second request gets a sender of its own on the website,
    with the long wait, instead of the worker's short timeout. Neither sender
    holds a database connection, let alone a transaction, while it waits."""
    first = enqueue(made)
    started: list[Event] = [Event(), Event()]
    release = Event()
    held: list[bool] = []

    def send(backend: EmailBackend, messages: list[EmailMessage]) -> int:
        held.append(connection.connection is not None)
        (started[1] if started[0].is_set() else started[0]).set()
        assert release.wait(10)
        return 1

    with mock.patch(
        "django.core.mail.backends.locmem.EmailBackend.send_messages", new=send
    ):
        try:
            login_delivery.wake_delivery()
            assert started[0].wait(10)
            second = enqueue(made)
            login_delivery.wake_delivery()
            # The second is sent while the first still waits.
            assert started[1].wait(10)
        finally:
            release.set()
            for _ in range(NETWORK_REQUEST_LIMIT):
                assert login_delivery._senders.acquire(timeout=10)
            for _ in range(NETWORK_REQUEST_LIMIT):
                login_delivery._senders.release()
    assert held == [False, False]
    assert not (
        LoginRequest.objects.of(made.organization)
        .filter(challenge__in=[first, second])
        .exists()
    )


@contextmanager
def slow_provider(delay: float, step: float = 0.0) -> Iterator[tuple[int, list[bytes]]]:
    """A fictional SMTP server on this machine that waits `delay` seconds
    before its greeting and `step` seconds before every later reply, and
    accepts one message in plain text. Yields its port and the commands it
    received."""
    commands: list[bytes] = []
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(10)

        def server() -> None:
            connection, _address = listener.accept()
            with contextlib.suppress(OSError), connection:
                connection.settimeout(10)
                stream = connection.makefile("rwb")
                time.sleep(delay)
                stream.write(b"220 fictional SMTP\r\n")
                stream.flush()
                while line := stream.readline():
                    command = line.split()[0].upper() if line.split() else b""
                    commands.append(command)
                    if command == b"DATA":
                        stream.write(b"354 fictional\r\n")
                        stream.flush()
                        while stream.readline() not in (b".\r\n", b""):
                            pass
                        reply = b"250 queued\r\n"
                    elif command == b"QUIT":
                        reply = b"221 bye\r\n"
                    else:
                        reply = b"250 fictional\r\n"
                    time.sleep(step)
                    stream.write(reply)
                    stream.flush()
                    if command == b"QUIT":
                        break

        thread = Thread(target=server, daemon=True)
        thread.start()
        try:
            yield listener.getsockname()[1], commands
        finally:
            thread.join(10)
            assert not thread.is_alive()


def provider_at(port: int, timeout: float) -> dict[str, object]:
    """The production SMTP settings pointed at the fictional server, without
    TLS or login (the server has neither) and with a short configured timeout
    in place of the 10 seconds, so the test does not wait that long."""
    configuration = mailers(
        {
            "RANDIRANDI_SMTP_USER": "fictional-project",
            "RANDIRANDI_SMTP_PASSWORD": "fictional-test-only",
            "RANDIRANDI_SMTP_HOST": "127.0.0.1",
            "RANDIRANDI_SMTP_PORT": str(port),
        },
        console=False,
    )
    options = configuration["default"]["OPTIONS"]
    options.update(use_tls=False, username=None, password=None, timeout=timeout)
    return configuration


def test_the_websites_drain_waits_for_a_slow_provider_and_the_worker_does_not(
    made: made_up.MadeUp, caplog: pytest.LogCaptureFixture
) -> None:
    """16 December 2026: Scaleway took longer than the configured timeout to
    take four login codes, and the member never got one. A provider slower
    than the configured timeout now gets the code from the website's drain;
    the worker's job still gives up, so it never holds up the jobs after it."""
    caplog.set_level(logging.INFO, logger="randirandi.core.login_delivery")
    delay, configured = 1.0, 0.3
    with slow_provider(delay) as (port, commands):
        enqueue(made)
        with override_settings(MAILERS=provider_at(port, configured)):
            send_pending_codes()
    failed = re.search(r"login email delivery failed after ([0-9]+) ms", caplog.text)
    assert failed is not None and int(failed.group(1)) >= configured * 1000
    assert b"DATA" not in commands
    caplog.clear()

    with slow_provider(delay) as (port, commands):
        enqueue(made)
        with override_settings(MAILERS=provider_at(port, configured)):
            send_pending_codes(wait_for_code=True)
    assert commands == [b"EHLO", b"MAIL", b"RCPT", b"DATA", b"QUIT"]
    assert "login email delivery failed" not in caplog.text
    handed = re.search(r"login email handed over in ([0-9]+) ms", caplog.text)
    assert handed is not None and int(handed.group(1)) >= delay * 1000


def test_the_wait_ends_with_the_code_and_is_never_shorter_than_configured() -> None:
    configuration = mailers(
        {
            "RANDIRANDI_SMTP_USER": "fictional-project",
            "RANDIRANDI_SMTP_PASSWORD": "fictional-test-only",
        },
        console=False,
    )
    message = EmailMessage(
        "Code", "Your fictional code", "post@example.test", ["member@example.test"]
    )

    def timeout_used(waiting: AbstractContextManager[None]) -> float:
        with (
            override_settings(MAILERS=configuration),
            mock.patch("smtplib.SMTP") as plain,
        ):
            plain.return_value.sendmail.return_value = {}
            with waiting, mail.mailers["default"] as connection:
                connection.send_messages([message])
            return float(plain.call_args.kwargs["timeout"])

    life = LIFETIME.total_seconds()
    assert timeout_used(contextlib.nullcontext()) == 10
    assert life - 5 < timeout_used(waiting_until(time.monotonic() + life)) <= life
    # A deadline sooner than the configured timeout never shortens it.
    assert timeout_used(waiting_until(time.monotonic() + 2)) == 10
    assert timeout_used(waiting_until(time.monotonic() - 1)) == 10


def test_the_sandbox_routers_own_connection_waits_too() -> None:
    configuration = mailers(
        {
            "RANDIRANDI_SMTP_USER": "fictional-project",
            "RANDIRANDI_SMTP_PASSWORD": "fictional-test-only",
        },
        console=True,
        sandbox_to=["owner@example.test"],
    )
    message = EmailMessage(
        "Code", "Your fictional code", "post@example.test", ["owner@example.test"]
    )
    life = LIFETIME.total_seconds()
    with (
        override_settings(MAILERS=configuration),
        mock.patch("smtplib.SMTP") as plain,
    ):
        plain.return_value.sendmail.return_value = {}
        with (
            waiting_until(time.monotonic() + life),
            mail.mailers["default"] as connection,
        ):
            assert connection.send_messages([message]) == 1
        assert life - 5 < plain.call_args.kwargs["timeout"] <= life


def test_the_wait_ends_with_the_code_also_for_a_provider_slow_at_every_step() -> None:
    """The deadline holds for the whole conversation: a provider that takes
    0.9 s for each reply is given up at the 1 s deadline, during its second
    reply. A limit of the time left set once, per step, would let that reply
    come at 1.8 s and give up only at the third."""
    message = EmailMessage(
        "Code", "Your fictional code", "post@example.test", ["member@example.test"]
    )
    with slow_provider(0.0, step=0.9) as (port, commands):
        started = time.monotonic()
        with (
            override_settings(MAILERS=provider_at(port, 0.3)),
            pytest.raises(smtplib.SMTPServerDisconnected),
            waiting_until(started + 1.0),
            mail.mailers["default"] as connection,
        ):
            connection.send_messages([message])
        given_up = time.monotonic() - started
    assert 1.0 <= given_up < 1.4
    assert commands == [b"EHLO", b"MAIL"]


def two_routes(first_port: int, second_port: int, timeout: float) -> dict[str, Any]:
    """Both routes pointed at fictional servers, without TLS or login."""
    credentials = {
        "RANDIRANDI_SMTP_USER": "fictional-project",
        "RANDIRANDI_SMTP_PASSWORD": "fictional-test-only",
        "RANDIRANDI_SMTP_HOST": "127.0.0.1",
        "RANDIRANDI_SMTP_PORT": str(first_port),
        "RANDIRANDI_SECOND_SMTP_HOST": "127.0.0.1",
        "RANDIRANDI_SECOND_SMTP_PORT": str(second_port),
        "RANDIRANDI_SECOND_SMTP_USER": "fictional-second",
        "RANDIRANDI_SECOND_SMTP_PASSWORD": "fictional-second-only",
    }
    configuration = mailers(credentials, console=False)
    for route in configuration["default"]["OPTIONS"].values():
        route.update(use_tls=False, username=None, password=None, timeout=timeout)
    return configuration


def a_message() -> EmailMessage:
    return EmailMessage(
        "Code", "Your fictional code", "post@example.test", ["member@example.test"]
    )


def test_a_stalled_first_route_hands_the_message_to_the_second(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="randirandi.mail_configuration")
    message = a_message()
    with (
        slow_provider(2.0) as (first, first_commands),
        slow_provider(0.0) as (second, second_commands),
        mock.patch("randirandi.mail_configuration.FIRST_WAIT", 0.5),
        override_settings(MAILERS=two_routes(first, second, 0.1)),
        waiting_until(time.monotonic() + 30),
        mail.mailers["default"] as connection,
    ):
        assert connection.send_messages([message]) == 1
    assert b"DATA" not in first_commands
    assert second_commands == [b"EHLO", b"MAIL", b"RCPT", b"DATA", b"QUIT"]
    assert "message-id" in {name.lower() for name in message.extra_headers}
    assert re.search(r"handed over by the second route in [0-9]+ ms", caplog.text)
    assert "first mail route failed after" in caplog.text
    assert "member@example.test" not in caplog.text
    assert "fictional code" not in caplog.text


def test_a_refusing_first_route_hands_the_message_to_the_second() -> None:
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        refused = closed.getsockname()[1]
    with (
        slow_provider(0.0) as (second, second_commands),
        override_settings(MAILERS=two_routes(refused, second, 1.0)),
        mail.mailers["default"] as connection,
    ):
        assert connection.send_messages([a_message()]) == 1
    assert b"DATA" in second_commands


def test_an_answering_first_route_is_the_only_one_used(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="randirandi.mail_configuration")
    with (
        slow_provider(0.0) as (first, first_commands),
        override_settings(MAILERS=two_routes(first, 1, 1.0)),
        mail.mailers["default"] as connection,
    ):
        assert connection.send_messages([a_message()]) == 1
    assert b"DATA" in first_commands
    assert "handed over by the first route" in caplog.text
    assert "second" not in caplog.text


def test_both_routes_failing_raises() -> None:
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        refused = closed.getsockname()[1]
    with (
        override_settings(MAILERS=two_routes(refused, refused, 1.0)),
        pytest.raises(OSError),
        mail.mailers["default"] as connection,
    ):
        connection.send_messages([a_message()])


def test_the_deadline_is_split_between_the_routes() -> None:
    """Inside waiting_until the first route waits min(FIRST_WAIT, time left)
    and the second the time left after that; outside, each its own 10 s."""

    def timeouts(waiting: AbstractContextManager[None]) -> list[float]:
        with (
            override_settings(MAILERS=two_routes(1, 1, 10)),
            mock.patch("smtplib.SMTP", side_effect=OSError("fictional")) as plain,
            pytest.raises(OSError),
            waiting,
            mail.mailers["default"] as connection,
        ):
            connection.send_messages([a_message()])
        assert plain.call_count == 2
        return [call.kwargs["timeout"] for call in plain.call_args_list]

    assert timeouts(contextlib.nullcontext()) == [10, 10]
    first, second = timeouts(waiting_until(time.monotonic() + 300))
    assert 55 < first <= 60 and 295 < second <= 300
    first, second = timeouts(waiting_until(time.monotonic() + 30))
    assert 25 < first <= 30 and 25 < second <= 30
    # A deadline sooner than a route's own timeout never shortens it.
    assert timeouts(waiting_until(time.monotonic() + 2)) == [10, 10]


def test_a_failing_quit_after_an_accepted_message_is_not_a_failure() -> None:
    with (
        override_settings(MAILERS=two_routes(1, 2, 1.0)),
        mock.patch("smtplib.SMTP") as plain,
    ):
        plain.return_value.sendmail.return_value = {}
        plain.return_value.quit.side_effect = smtplib.SMTPException("fictional")
        with mail.mailers["default"] as connection:
            assert connection.send_messages([a_message()]) == 1
        # Only the first route was opened: no second send.
        assert plain.call_count == 1
        assert plain.return_value.sendmail.call_count == 1


@contextmanager
def silent_after_data(wait: float) -> Iterator[tuple[int, list[bytes]]]:
    """A fictional SMTP server that takes the message's data and then says
    nothing for `wait` seconds: what the first route did on 16 December 2026."""
    commands: list[bytes] = []
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(10)

        def server() -> None:
            connection, _address = listener.accept()
            with contextlib.suppress(OSError), connection:
                connection.settimeout(10)
                stream = connection.makefile("rwb")
                stream.write(b"220 fictional SMTP\r\n")
                stream.flush()
                while line := stream.readline():
                    command = line.split()[0].upper() if line.split() else b""
                    commands.append(command)
                    if command == b"DATA":
                        stream.write(b"354 fictional\r\n")
                        stream.flush()
                        while stream.readline() not in (b".\r\n", b""):
                            pass
                        time.sleep(wait)
                        return
                    stream.write(b"250 fictional\r\n")
                    stream.flush()

        thread = Thread(target=server, daemon=True)
        thread.start()
        try:
            yield listener.getsockname()[1], commands
        finally:
            thread.join(10)
            assert not thread.is_alive()


def test_a_first_route_silent_after_the_data_goes_to_the_second() -> None:
    """The first route has the message's data and may still deliver it, so the
    member can get the same mail twice. Accepted (owner, 16 December 2026)."""
    with (
        silent_after_data(1.5) as (first, first_commands),
        slow_provider(0.0) as (second, second_commands),
        mock.patch("randirandi.mail_configuration.FIRST_WAIT", 0.5),
        override_settings(MAILERS=two_routes(first, second, 0.1)),
        waiting_until(time.monotonic() + 30),
        mail.mailers["default"] as connection,
    ):
        assert connection.send_messages([a_message()]) == 1
    assert b"DATA" in first_commands
    assert b"DATA" in second_commands


def test_both_routes_failing_returns_0_when_failing_silently() -> None:
    backend_path = "randirandi.mail_configuration.TwoRouteBackend"
    options = two_routes(1, 2, 1.0)["default"]["OPTIONS"]
    with mock.patch("smtplib.SMTP", side_effect=OSError("fictional")):
        silent = import_string(backend_path)(
            alias="x",
            _ignore_unknown_kwargs={"fail_silently"},
            fail_silently=True,
            **options,
        )
        assert silent.send_messages([a_message()]) == 0
        loud = import_string(backend_path)(alias="x", **options)
        with pytest.raises(OSError):
            loud.send_messages([a_message()])


def test_a_dead_code_does_not_start_the_second_route(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def late(*_args: object, **_kwargs: object) -> None:
        time.sleep(0.3)
        raise OSError("fictional")

    with (
        override_settings(MAILERS=two_routes(1, 2, 0.1)),
        mock.patch("smtplib.SMTP", side_effect=late) as plain,
        pytest.raises(smtplib.SMTPServerDisconnected),
        waiting_until(time.monotonic() + 0.2),
        mail.mailers["default"] as connection,
    ):
        connection.send_messages([a_message()])
    assert plain.call_count == 1
    assert "second route is not tried" in caplog.text

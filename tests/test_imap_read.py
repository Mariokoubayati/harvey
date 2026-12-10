"""The IMAP reader sees replies whether or not someone opened them first, and
never changes what is read or unread."""

from types import SimpleNamespace

import pytest

from sellbird.integrations import smtp_mail
from sellbird.integrations.mail_provider import MailIdentity


def _raw(uid: int, sender: str, subject: str) -> bytes:
    return (f"From: {sender}\r\nTo: sales@example.org\r\nSubject: {subject}\r\n"
            f"Message-ID: <m{uid}@example.net>\r\nDate: Mon, 7 Dec 2026 10:00:00 +0000\r\n"
            f"\r\nHello from message {uid}.\r\n").encode()


class FakeServer:
    """One inbox: uid -> (raw message, seen). Records what was asked of it."""

    def __init__(self):
        self.messages: dict[int, tuple[bytes, bool]] = {}
        self.validity = b"1"
        self.fetched: list[int] = []
        self.commands: list[str] = []
        self.readonly = None

    def add(self, uid, sender, subject, seen=False):
        self.messages[uid] = (_raw(uid, sender, subject), seen)


def _provider(monkeypatch, server: FakeServer):
    class Conn:
        def __init__(self, *a, **k):
            pass

        def login(self, user, password):
            pass

        def select(self, mailbox, readonly=False):
            server.readonly = readonly
            return "OK", [str(len(server.messages)).encode()]

        def response(self, code):
            return code, [server.validity]

        def uid(self, command, *args):
            server.commands.append(f"{command} {' '.join(str(a) for a in args)}")
            if command == "SEARCH":
                return "OK", [" ".join(str(u) for u in sorted(server.messages)).encode()]
            if command == "FETCH":
                wanted = [int(u) for u in args[0].split(",")]
                parts = []
                for u in wanted:
                    raw, _ = server.messages[u]
                    server.fetched.append(u)
                    parts.append((f"{u} (UID {u} BODY[] {{{len(raw)}}}".encode(), raw))
                    parts.append(b")")
                return "OK", parts
            raise AssertionError(f"unexpected IMAP command {command}")

        def search(self, *a):
            raise AssertionError("reads by date, not by UNSEEN")

        def fetch(self, *a):
            raise AssertionError("fetches by UID")

        def logout(self):
            pass

    monkeypatch.setattr(smtp_mail.imaplib, "IMAP4_SSL", Conn)
    settings = smtp_mail.SmtpSettings(host="smtp.example.org", username="sales@example.org",
                                      password="pw", imap_host="imap.example.org")
    return smtp_mail.SmtpImapProvider(SimpleNamespace(), SimpleNamespace(),
                                      identity=MailIdentity("sales@example.org", "Sam"),
                                      smtp=settings)


@pytest.mark.asyncio
async def test_a_reply_the_owner_already_opened_is_still_read(monkeypatch):
    server = FakeServer()
    server.add(10, "jane@acme.com", "Re: your note", seen=True)
    server.add(11, "warmup@example.net", "hello", seen=False)
    provider = _provider(monkeypatch, server)

    got = await provider.get_replies()

    assert [m.from_email for m in got] == ["jane@acme.com", "warmup@example.net"]
    assert got[0].subject == "Re: your note"
    assert got[0].message_id == "<m10@example.net>"


@pytest.mark.asyncio
async def test_reading_never_marks_anything_read(monkeypatch):
    server = FakeServer()
    server.add(10, "jane@acme.com", "Re: your note")
    provider = _provider(monkeypatch, server)

    await provider.get_replies()

    assert server.readonly is True
    assert any("BODY.PEEK[]" in c for c in server.commands)
    assert not any(c.startswith("STORE") for c in server.commands)
    assert server.commands[0].startswith("SEARCH None SINCE ")


@pytest.mark.asyncio
async def test_each_message_is_downloaded_once(monkeypatch):
    server = FakeServer()
    server.add(10, "jane@acme.com", "Re: one")
    provider = _provider(monkeypatch, server)
    await provider.get_replies()
    server.add(11, "joe@acme.com", "Re: two")

    got = await provider.get_replies()

    assert server.fetched == [10, 11]
    assert [m.from_email for m in got] == ["jane@acme.com", "joe@acme.com"]


@pytest.mark.asyncio
async def test_renumbered_uids_are_read_again(monkeypatch):
    server = FakeServer()
    server.add(10, "jane@acme.com", "Re: one")
    provider = _provider(monkeypatch, server)
    await provider.get_replies()
    server.validity = b"2"

    await provider.get_replies()

    assert server.fetched == [10, 10]


@pytest.mark.asyncio
async def test_messages_that_leave_the_window_are_forgotten(monkeypatch):
    server = FakeServer()
    server.add(10, "jane@acme.com", "Re: one")
    server.add(11, "joe@acme.com", "Re: two")
    provider = _provider(monkeypatch, server)
    await provider.get_replies()
    del server.messages[10]

    got = await provider.get_replies()

    assert [m.from_email for m in got] == ["joe@acme.com"]
    assert set(provider._read_cache) == {"11"}


def test_imap_dates_ignore_the_locale():
    from datetime import datetime
    assert smtp_mail._imap_date(datetime(2026, 12, 3)) == "03-Dec-2026"

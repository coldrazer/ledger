"""Email the hosted service sends: confirm your address, reset your password.

Every message is written to the `outbox` table first, so there is always a record of what was sent and when, and
then handed to a backend chosen by RL_MAIL:

* log  (default) — nothing leaves the machine; the message stays in the outbox and the log. For local runs and tests.
* smtp — RL_SMTP_URL, e.g. smtps://user:password@smtp.example.com:465 or smtp://user:pw@host:587 (STARTTLS).
* ses  — Amazon SES v2 with the task's own credentials (the Terraform role is allowed ses:SendEmail).

RL_MAIL_FROM is the sender. RL_PUBLIC_URL is the address links point at (https://app.example.com).
A backend failure is recorded on the outbox row and logged; it never tells the caller whether an account exists.
"""
import logging
import os
import smtplib
import ssl
from email.message import EmailMessage
from urllib.parse import unquote, urlparse

from . import db

log = logging.getLogger("receipt_ledger.mail")


def backend() -> str:
    return (os.environ.get("RL_MAIL") or "log").strip().lower()


def sender() -> str:
    return os.environ.get("RL_MAIL_FROM") or "Receipt Ledger <no-reply@localhost>"


def link(path: str) -> str:
    return (os.environ.get("RL_PUBLIC_URL") or "http://127.0.0.1:8765").rstrip("/") + path


def send(to: str, subject: str, body: str, c=None) -> int:
    c = c or db.conn()
    with db.tx(c):
        mid = c.insert("outbox", {"to_addr": to, "subject": subject, "body": body, "created_at": db.now()})
    err = None
    try:
        kind = backend()
        if kind == "smtp":
            _smtp(to, subject, body)
        elif kind == "ses":
            _ses(to, subject, body)
        elif kind != "log":
            raise ValueError(f"RL_MAIL={kind} isn't a mail backend (log, smtp, ses)")
        else:
            log.info("mail (not sent, RL_MAIL=log) to=%s subject=%s", to, subject)
    except Exception as e:   # noqa: BLE001 - recorded on the row; the caller must not learn more
        err = f"{type(e).__name__}: {e}"[:500]
        log.error("mail to %s failed: %s", to, err)
    with db.tx(c):
        c.execute("UPDATE outbox SET sent_at=?, error=? WHERE id=?", (None if err else db.now(), err, mid))
    return mid


def _message(to, subject, body):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = sender(), to, subject
    m.set_content(body)
    return m


def _smtp(to, subject, body):
    u = urlparse(os.environ["RL_SMTP_URL"])
    ctx = ssl.create_default_context()
    if u.scheme == "smtps":
        s = smtplib.SMTP_SSL(u.hostname, u.port or 465, context=ctx, timeout=20)
    else:
        s = smtplib.SMTP(u.hostname, u.port or 587, timeout=20)
        s.starttls(context=ctx)
    try:
        if u.username:
            s.login(unquote(u.username), unquote(u.password or ""))
        s.send_message(_message(to, subject, body))
    finally:
        s.quit()


def _ses(to, subject, body):
    import boto3
    boto3.client("sesv2").send_email(
        FromEmailAddress=sender(), Destination={"ToAddresses": [to]},
        Content={"Simple": {"Subject": {"Data": subject}, "Body": {"Text": {"Data": body}}}})


# ---------------------------------------------------------------- the messages
def verify(to, token, c=None):
    return send(to, "Confirm your email for Receipt Ledger",
                "Confirm this address to finish setting up your account:\n\n"
                f"{link('/confirm-email?token=' + token)}\n\nThe link works once, for 24 hours. If you didn't sign up, "
                "ignore this message and nothing happens.", c)


def already(to, token, c=None):
    return send(to, "You already have a Receipt Ledger account",
                "Someone (hopefully you) tried to sign up with this address, but it already has an account.\n\n"
                f"Sign in: {link('/')}\nForgot the password? Set a new one: {link('/reset-password?token=' + token)}\n\n"
                "The reset link works once, for an hour. If this wasn't you, ignore it.", c)


def reset(to, token, c=None):
    return send(to, "Reset your Receipt Ledger password",
                f"Set a new password here:\n\n{link('/reset-password?token=' + token)}\n\nThe link works once, for an hour, "
                "and signs you out everywhere else. If you didn't ask, ignore this message.", c)


def invite(to, token, c=None):
    return send(to, "You've been added to a Receipt Ledger workspace",
                "Choose a password to start using your account:\n\n"
                f"{link('/reset-password?token=' + token)}\n\nThe link works once, for 3 days.", c)

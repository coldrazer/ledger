"""Where secrets live. On a Mac the Gemini key and the mail password go in the login Keychain (through the
Security framework, so the value never appears on a command line); the database keeps only a marker.
Elsewhere, or with RL_NO_KEYCHAIN=1, they stay in the settings table as before."""
import hashlib
import os
import sys

SERVICE = "Receipt Ledger"
KEYS = {"ai_key", "ai_ember_key", "imap_password", "meta_app_secret"}
MARKER = {"keychain": True}
_override = None  # tests install an in-memory backend here


def backend():
    if _override is not None:
        return _override
    if os.environ.get("RL_NO_KEYCHAIN") or sys.platform != "darwin":
        return None
    try:
        from keyring.backends import macOS
        return macOS.Keyring()
    except Exception:
        return None


def account(root, key) -> str:
    """One entry per data folder, so a second install (or a test run) never reads another's secret."""
    return f"{key}:{hashlib.sha256(str(root).encode()).hexdigest()[:12]}"


def put(root, key, value) -> bool:
    b = backend()
    if not b:
        return False
    if value:
        b.set_password(SERVICE, account(root, key), value)
    else:
        try:
            b.delete_password(SERVICE, account(root, key))
        except Exception:
            pass
    return True


def get(root, key):
    b = backend()
    return b.get_password(SERVICE, account(root, key)) if b else None

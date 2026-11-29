"""Where Receipt Ledger keeps its data. Override the root with RL_HOME."""
import os
from pathlib import Path

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_PDF_PAGES = 50  # spec item 68: longer PDFs are refused before they reach the vault
MAX_INPUT_CHARS = 12_000  # addon.md item 5: cap every prompt path; truncation is recorded, never silent
MAX_EMBED_CHARS = 8_000
ALLOWED_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif", ".pdf",
               ".txt", ".csv", ".eml", ".html", ".htm"}


class Paths:
    def __init__(self, root=None):
        self.set_root(root or os.environ.get("RL_HOME") or Path.home() / "ReceiptLedger")

    def set_root(self, root):
        self.root = Path(root).expanduser()
        self.db = self.root / "ledger.db"
        self.vault = self.root / "vault"
        self.thumbs = self.root / "vault" / "thumbs"
        self.derived = self.root / "vault" / "derived"
        self.exports = self.root / "exports"
        self.backups = self.root / "backups"
        self.inbox = self.root / "Inbox"

    def ensure(self):
        for p in (self.root, self.vault, self.thumbs, self.derived, self.exports, self.backups):
            p.mkdir(parents=True, exist_ok=True)
        private(self.root, self.backups, self.exports)
        return self


def private(*dirs):
    """Only this account may read the app folder, its backups and exports: folders 0700, files 0600. Run at start-up
    so copies made by older versions (0644) are tightened too."""
    for d in dirs:
        try:
            os.chmod(d, 0o700)
        except OSError:
            continue
        if d.name in ("backups", "exports"):
            for f in d.rglob("*"):
                try:
                    os.chmod(f, 0o700 if f.is_dir() else 0o600)
                except OSError:
                    pass


paths = Paths()

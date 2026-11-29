"""Docling adapter for PDF text extraction (#2).

Optional OSS pre-pass: layout-aware Docling when installed, pypdf when not.
The app never hard-depends on Docling; callers keep the pypdf result when
this returns None.
"""
# Muse Ember as co-author: Muse Ember (Meta's model), 2026-11-28. Main author: Apex Studio.
import os
import tempfile


def available() -> bool:
    try:
        import docling  # noqa: F401
        return True
    except ImportError:
        return False


def extract_text(data: bytes) -> tuple[str, int] | None:
    """(text, pages) via Docling, or None when unavailable/failing."""
    if not available():
        return None
    try:
        from docling.document_converter import DocumentConverter
    except ImportError:
        return None
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(suffix=".pdf")
        os.write(fd, data)
        os.close(fd)
        converter = DocumentConverter()
        result = converter.convert(tmp)
        doc = result.document if hasattr(result, "document") else result
        text = None
        for fn in ("export_to_text", "export_to_markdown"):
            try:
                text = getattr(doc, fn)()
                break
            except Exception:
                continue
        if not text:
            blocks = []
            for page in getattr(doc, "pages", []) or []:
                blocks.append(getattr(page, "text", "") or "")
            text = "\n".join(b for b in blocks if b)
        try:
            pages = len(getattr(doc, "pages", []) or []) or 1
        except Exception:
            pages = 1
        return (text or "")[:60000], pages
    except Exception:
        return None
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass

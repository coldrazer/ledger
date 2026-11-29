"""Untrusted documents are parsed in a separate, limited process (spec item 83). A malformed or hostile PDF can
crash, hang or balloon a parser; here that only ever kills a short-lived child, never the app.

What the child gets:
* the document on stdin and nothing else: no file path, an empty working folder, a scrubbed environment;
* caps: CPU time, memory (Linux), output file size, open files, and no new processes;
* a jail installed after the parsers are imported (a Python audit hook, which can't be removed once set): opening
  sockets, starting programs, and opening, deleting or renaming files for writing are refused;
* on Linux, where unprivileged user namespaces are allowed, its own empty network namespace (`unshare -rn`), so
  even native code has no network. Settings → System (and /api/system) shows whether that layer is active.

What it doesn't do: the audit hook only sees Python-level calls. Native code compromised by a memory bug in a
parser (pdfium, pypdf's C helpers, Pillow) could still use the file system as this account. Where the network
namespace isn't available (AWS Fargate doesn't allow it), such code could also reach the network; the hosted
tasks' security group only lets out HTTPS, IMAPS and PostgreSQL for that reason (deploy/terraform/network.tf).

Set RL_SANDBOX=0 to parse in-process (tests do this for speed; tests/test_sandbox.py runs it for real)."""
import base64
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile

TIMEOUT = 45
CPU_SECONDS = 30
MEMORY_BYTES = 1_500_000_000
MAX_INPUT = 60 * 1024 * 1024
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class SandboxError(RuntimeError):
    pass


def enabled() -> bool:
    return os.environ.get("RL_SANDBOX", "1") != "0"


def _limits():  # runs in the child before exec
    import resource
    for res, val in ((resource.RLIMIT_CPU, CPU_SECONDS), (resource.RLIMIT_FSIZE, 1_000_000), (resource.RLIMIT_CORE, 0)):
        try:
            resource.setrlimit(res, (val, val))
        except (ValueError, OSError):
            pass
    if sys.platform.startswith("linux"):
        try:
            resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
        except (ValueError, OSError):
            pass


_netns = None


def network_isolated() -> bool:
    """Whether children run in their own network namespace (checked once: try `unshare -rn true`)."""
    global _netns
    if _netns is None:
        _netns = False
        exe = shutil.which("unshare") if sys.platform.startswith("linux") else None
        if exe and os.environ.get("RL_SANDBOX_NETNS", "1") != "0":
            try:
                _netns = subprocess.run([exe, "-rn", "true"], capture_output=True, timeout=5).returncode == 0
            except (OSError, subprocess.SubprocessError):
                _netns = False
    return _netns


def describe() -> dict:
    return {"enabled": enabled(), "network_namespace": enabled() and network_isolated(),
            "python_jail": enabled(), "limits": {"cpu_seconds": CPU_SECONDS, "memory_bytes": MEMORY_BYTES,
                                                 "timeout_seconds": TIMEOUT}}


def run(task: str, data: bytes, _selftest: bool = False, **kw) -> dict:
    if len(data) > MAX_INPUT:
        raise SandboxError("That document is too large to read.")
    # -I (isolated) ignores PYTHONPATH and the current folder, so the app's own location is passed in explicitly
    boot = f"import sys; sys.path.insert(0, {ROOT!r}); from receipt_ledger.sandbox import main; main()"
    args = [sys.executable, "-I", "-B", "-c", boot, task, json.dumps(kw)]
    if network_isolated():
        args = [shutil.which("unshare"), "-rn", *args]
    env = {"PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8"}
    if _selftest:
        env["RL_SANDBOX_SELFTEST"] = "1"
    with tempfile.TemporaryDirectory(prefix="rl-parse-") as empty:
        try:
            r = subprocess.run(args, input=data, capture_output=True, timeout=TIMEOUT, env=env, cwd=empty,
                               close_fds=True, preexec_fn=_limits if os.name == "posix" else None)
        except subprocess.TimeoutExpired as e:
            raise SandboxError("Reading that document took too long.") from e
    if r.returncode != 0:
        raise SandboxError("That document couldn't be read safely.")
    try:
        return json.loads(r.stdout)
    except ValueError as e:
        raise SandboxError("That document couldn't be read safely.") from e


def pdf_info(data: bytes) -> dict:
    if not enabled():
        from . import vault
        text, pages = vault.pdf_text(data)
        return {"text": text, "pages": pages}
    return run("pdf_info", data)


def pdf_page_png(data: bytes, page: int, dpi: int) -> bytes | None:
    if not enabled():
        from . import vault
        img = vault.render_pdf_page(data, page, dpi)
        if img is None:
            return None
        buf = io.BytesIO()
        img.save(buf, "PNG")
        return buf.getvalue()
    out = run("pdf_page", data, page=page, dpi=dpi)
    return base64.b64decode(out["png"]) if out.get("png") else None


# ---------------------------------------------------------------- the child
BLOCKED = ("socket.", "subprocess.", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork",
           "os.forkpty", "os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.chmod", "os.chown", "os.link",
           "os.symlink", "os.truncate", "shutil.", "ctypes.", "urllib.", "http.", "ftplib.", "smtplib.", "webbrowser.")


def _jail(allow_ctypes_call=False):
    """No sockets, programs or file writes from here on. Reading is allowed (Python still imports lazily).

    allow_ctypes_call is for the pdf_page task only: pypdfium2 talks to its already loaded native
    library through ctypes, so the jail lets those calls through. Loading a new library stays
    blocked (ctypes.dlopen and ctypes.dlsym are not exempted), and every other block stands."""
    import resource

    def hook(event, args):
        if allow_ctypes_call and event in ("ctypes.call_function", "ctypes.call_cdeclfunction"):
            return
        if event.startswith(BLOCKED):
            raise PermissionError(f"blocked in the parser sandbox: {event}")
        if event == "open" and len(args) > 1 and isinstance(args[1], str) and any(m in args[1] for m in "wax+"):
            raise PermissionError("blocked in the parser sandbox: opening a file for writing")
        if event == "open" and len(args) > 2 and isinstance(args[2], int) and args[2] & (os.O_WRONLY | os.O_RDWR):
            raise PermissionError("blocked in the parser sandbox: opening a file for writing")
    sys.addaudithook(hook)
    try:
        resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))
    except (ValueError, OSError, AttributeError):
        pass
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    except (ValueError, OSError):
        pass


def _selftest(task):
    out = {}
    tries = {
        "socket": lambda: __import__("socket").create_connection(("1.1.1.1", 443), timeout=1),
        "subprocess": lambda: __import__("subprocess").run(["true"]),
        "write": lambda: open("escape.txt", "w"),
        "remove": lambda: os.remove("/tmp/whatever"),  # must be refused by the jail  # nosec B108
    }
    if task == "jail":
        for name, fn in tries.items():
            try:
                fn()
                out[name] = "allowed"
            except PermissionError:
                out[name] = "blocked"
            except OSError as e:
                out[name] = f"failed: {e.__class__.__name__}"
        out["env"] = sorted(os.environ)
        out["cwd_files"] = os.listdir(".")
        return out
    if task == "spin":
        while True:
            pass
    raise SystemExit(2)


def _child(task, data, kw):
    # macOS injects __CF_USER_TEXT_ENCODING into every process at launch, even with a scrubbed env;
    # drop it so the child sees exactly the allowlist the parent asked for.
    os.environ.pop("__CF_USER_TEXT_ENCODING", None)
    if task == "pdf_info":
        from pypdf import PdfReader
        _jail()
        r = PdfReader(io.BytesIO(data))
        texts = []
        for p in r.pages[:50]:
            try:
                texts.append(p.extract_text() or "")
            except Exception:  # noqa: BLE001 - one bad page shouldn't lose the rest
                texts.append("")
        joined = "\f".join(texts)[:60000]
        if len(joined.strip()) < 50 * max(1, len(r.pages)):
            try:  # Docling layout-aware fallback (#2); jail already installed inside convert path
                from . import docling_adapter
                got = docling_adapter.extract_text(data)
                if got and len(got[0].strip()) > len(joined.strip()):
                    return {"text": got[0], "pages": got[1]}
            except Exception:
                pass
        return {"text": joined, "pages": len(r.pages)}
    if task == "pdf_page":
        import pypdfium2 as pdfium
        from PIL import Image, PngImagePlugin  # noqa: F401 - imported before the jail closes
        _jail(allow_ctypes_call=True)
        doc = pdfium.PdfDocument(data)
        try:
            if kw["page"] >= len(doc):
                return {"png": None}
            pg = doc[kw["page"]]
            img = pg.render(scale=kw["dpi"] / 72).to_pil()
            buf = io.BytesIO()
            img.save(buf, "PNG")
            return {"png": base64.b64encode(buf.getvalue()).decode()}
        finally:
            doc.close()
    if os.environ.get("RL_SANDBOX_SELFTEST") == "1" and task in ("jail", "spin"):
        _jail()
        return _selftest(task)
    raise SystemExit(2)


def main():
    out = _child(sys.argv[1], sys.stdin.buffer.read(MAX_INPUT + 1), json.loads(sys.argv[2]))
    sys.stdout.write(json.dumps(out))


if __name__ == "__main__":
    main()

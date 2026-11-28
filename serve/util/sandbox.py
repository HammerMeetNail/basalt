"""Untrusted documents and pictures are read in a child process that can reach nothing worth taking.

The child is this Python, isolated (-I), started with only its three pipes open. Before it imports Pillow, pypdf or
the readers that use them, it confines itself: Landlock leaves it read access to /usr, the Python files and serve/
alone (no API key, conversations, config, model, GPU or /proc), no exec, no TCP, and no signals or tracing outside its
own domain; rlimits cap its memory, CPU time and files, and stop it starting any process or thread. Landlock doesn't
cover UDP or named UNIX sockets. It answers with a length-prefixed JSON header and a byte tail, never pickle, and the
server checks every value before it uses one. Where the jail can't be built (another OS, a kernel without Landlock 6,
a Python without POSIX_SPAWN_CLOSEFROM), these inputs are refused rather than read in the server."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import selectors
import signal
import struct
import sys
import threading
import time
from collections import OrderedDict

from serve import ROOT

GiB, MiB = 1 << 30, 1 << 20

# per task: address space, CPU seconds, wall seconds, the largest answer the server reads back
LIMITS = {
    "pdf": {"mem": 3 * GiB, "cpu": 120, "wall": 150, "out": 512 * MiB},
    "office": {"mem": 2 * GiB, "cpu": 60, "wall": 75, "out": 256 * MiB},
    "image": {"mem": 3 * GiB, "cpu": 60, "wall": 75, "out": 320 * MiB},
    "probe": {"mem": 1 * GiB, "cpu": 20, "wall": 30, "out": 1 * MiB},
}
CHILDREN = 4                                    # children at once, so their memory caps bound the total
_slots = threading.BoundedSemaphore(CHILDREN)
_PDF_KNOBS = ("MAX_PAGES", "MIN_SCAN_PIXELS", "SPARSE_TEXT", "MIN_PICTURE_PIXELS")
_OFFICE_KNOBS = ("MAX_PART_BYTES", "MAX_OFFICE_BYTES", "MAX_OFFICE_ENTRIES", "MAX_OFFICE_PARTS")
_PNG = b"\x89PNG\r\n\x1a\n"
_BOOT = "import sys; sys.path.insert(0, sys.argv[1]); from serve.util import sandbox; sandbox.child_main()"

# Landlock (linux/landlock.h): the syscalls, the rights this jail handles, and the ones it grants beneath a root
_SYS_CREATE, _SYS_ADD, _SYS_RESTRICT = 444, 445, 446
_FS_ALL = (1 << 16) - 1                         # execute .. ioctl_dev: every file right of ABI 5
_FS_READ = (1 << 2) | (1 << 3)                  # read_file, read_dir
_NET_TCP = (1 << 0) | (1 << 1)                  # bind_tcp, connect_tcp
_SCOPED = (1 << 0) | (1 << 1)                   # abstract unix sockets, signals
_ABI_NEEDED = 6
_PR_SET_NO_NEW_PRIVS, _PR_SET_PDEATHSIG = 38, 1


class Stopped(Exception):
    """The child ran out of time, answered too much, or ended without an answer."""

    def __init__(self, why: str, detail: str = ""):
        super().__init__(why)
        self.why, self.detail = why, detail


# ------------------------------------------------------------------------------------------------ the server's side
def read_pdf(data: bytes, name: str, want) -> tuple[int, str | None, tuple]:
    """documents._read_pdf in the jail: (pages, the pages read, items)."""
    from serve.api import documents
    what = f"document {name!r}"
    reply, _ = _call("pdf", data, {"name": name, "want": want, **_knobs(documents, _PDF_KNOBS)}, what)
    v = reply.get("value")
    try:
        pages, read, items = v["pages"], v["read"], v["items"]
        if isinstance(pages, bool) or not isinstance(pages, int) or not 0 <= pages <= 1 << 20:
            raise TypeError("pages")
        if read is not None and not (isinstance(read, str) and len(read) <= 1 << 16 and re.fullmatch(r"[0-9,-]+", read)):
            raise TypeError("read")
        if not isinstance(items, list) or len(items) > 2 * pages + 2:
            raise TypeError("items")
        out = []
        for it in items:
            if it.get("type") == "text" and isinstance(it.get("text"), str):
                out.append(documents._text_item(it["text"]))
            elif it.get("type") == "image_url" and _data_image(it.get("image_url")):
                out.append({"type": "image_url", "image_url": it["image_url"]})
            else:
                raise TypeError("item")
    except (KeyError, TypeError, AttributeError):
        raise ValueError(f"{what} could not be read (the reader's answer was malformed)") from None
    for line in reply.get("log") or []:
        if isinstance(line, str) and line.startswith("[server] document: ") and line.isprintable():
            print(line[:500], flush=True)
    return pages, read, tuple(out)


_offices: OrderedDict = OrderedDict()
_images: OrderedDict = OrderedDict()
_cache_lock = threading.Lock()


def read_office(data: bytes, name: str) -> tuple[str, str] | None:
    """documents._office_kind and _read_office in the jail: (text, the frame's count attribute), or None when the bytes
    are not a Word, PowerPoint or Excel file."""
    if not data.startswith(b"PK\x03\x04"):
        return None
    from serve.api import documents
    knobs = _knobs(documents, _OFFICE_KNOBS)
    key = (hashlib.sha256(data).digest(), tuple(sorted(knobs.items())))
    hit = _cached(_offices, key)
    if hit is not None:
        return hit[0]
    what = f"document {name!r}"
    reply, tail = _call("office", data, {"name": name, **knobs}, what)
    v = reply.get("value")
    try:
        kind = v["kind"]
        if kind is None and not tail:
            out = None
        elif kind in ("docx", "pptx", "xlsx") and isinstance(v.get("count"), str) and \
                re.fullmatch(r'|slides="\d{1,7}"|sheets="\d{1,7}"', v["count"]):
            out = (tail.decode("utf-8"), v["count"])
        else:
            raise TypeError("kind")
    except (KeyError, TypeError, AttributeError, UnicodeDecodeError):
        raise ValueError(f"{what} could not be read (the reader's answer was malformed)") from None
    _keep(_offices, key, (out,), len(tail), 32)
    return out


def normalize_image(data: bytes) -> bytes | None:
    """Vision.normalize's Pillow work in the jail: a PNG, or None to send the bytes as they came (an upright JPEG)."""
    from serve.engine import vision
    knobs = {"max_pixels": vision.IMAGE_MAX_PIXELS, "formats": list(vision.PILLOW_FORMATS)}
    key = (hashlib.sha256(data).digest(), knobs["max_pixels"], tuple(knobs["formats"]))
    hit = _cached(_images, key)
    if hit is not None:
        return hit[0]
    reply, tail = _call("image", data, knobs, "the image")
    same = (reply.get("value") or {}).get("same")
    if same is True and not tail:
        out = None
    elif same is False and tail[:8] == _PNG:
        out = bytes(tail)
    else:
        raise ValueError("the image could not be read (the reader's answer was malformed)")
    _keep(_images, key, (out,), len(tail), 64)
    return out


def _knobs(module, names) -> dict:
    return {k: int(getattr(module, k)) for k in names}


def _data_image(url) -> bool:
    return isinstance(url, str) and url.isascii() and url.startswith(("data:image/png;base64,", "data:image/jpeg;base64,"))


def _cached(cache: OrderedDict, key):
    with _cache_lock:
        hit = cache.get(key)
        if hit is not None:
            cache.move_to_end(key)
        return hit


def _keep(cache: OrderedDict, key, value, size: int, entries: int, budget: int = 256 * MiB):
    with _cache_lock:
        cache[key] = value + (size,)
        while len(cache) > entries or sum(v[-1] for v in cache.values()) > budget:
            cache.popitem(last=False)


def _call(task: str, data: bytes, args: dict, what: str) -> tuple[dict, bytes]:
    """The child's answer to a task; its refusals and failures as ValueError, named for `what`."""
    why = status()
    if why:
        raise ValueError(f"{what} was not read: documents and pictures are read only in a sandbox, and {why}")
    lim = LIMITS[task]
    try:
        reply, tail = _run(task, data, args)
    except Stopped as e:
        if e.detail:
            print(f"[server] error: sandbox: {task} stopped ({e.why}): {e.detail}", flush=True)
        if e.why == "time":
            raise ValueError(f"{what} took longer than {lim['wall']} s to read") from None
        if e.why == "size":
            raise ValueError(f"{what} gave more than {lim['out'] >> 20} MiB back") from None
        raise ValueError(f"{what} could not be read (the reader stopped)") from None
    if reply.get("ok") is True:
        return reply, tail
    kind = reply.get("why")
    if kind == "value":
        raise ValueError(_printable(reply.get("error"), 2000) or f"{what} could not be read")
    if kind == "memory":
        raise ValueError(f"{what} needs more than {lim['mem'] >> 30} GiB to read")
    print(f"[server] error: sandbox: {task}: {_printable(reply.get('error'), 300)}", flush=True)
    raise ValueError(f"{what} could not be read")


def _printable(text, limit: int) -> str:
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", text)[:limit] if isinstance(text, str) else ""


_state = {"why": None, "at": 0.0}
_state_lock = threading.Lock()
RECHECK_S = 60                                  # a failed check is tried again after this, in case it was passing


def status() -> str:
    """"" while the jail works here; else why these inputs are refused. Checked with a probe child: once when it
    holds, again after RECHECK_S when it did not."""
    with _state_lock:
        was = _state["why"]
        if was is None or (was and time.monotonic() - _state["at"] > RECHECK_S):
            _state["why"], _state["at"] = _check(), time.monotonic()
            lim = LIMITS["pdf"]
            if _state["why"] and _state["why"] != was:
                print(f"[server] error: sandbox: off, {_state['why']}: documents and pictures other than PNG, BMP and "
                      "GIF are refused", flush=True)
            elif not _state["why"]:
                print(f"[server] sandbox: on: documents and pictures are read in a child that reads only /usr, Python "
                      f"and serve/, with no TCP, processes or signals, at most {lim['mem'] >> 30} GiB and "
                      f"{lim['wall']} s", flush=True)
        return _state["why"]


def _check() -> str:
    """Why the jail can't hold here, or ""."""
    if sys.platform != "linux":
        return "it needs Linux"
    if not hasattr(os, "POSIX_SPAWN_CLOSEFROM"):
        return "this Python can't close the server's descriptors in the child"
    paths = [p for p in ("/run/secrets", "/var/lib/basalt", "/etc/basalt", "/etc/hostname", "/dev/nvidiactl",
                         f"/proc/{os.getpid()}/environ", str(ROOT / "bin")) if os.path.exists(p)]
    try:
        reply, _ = _run("probe", b"", {"paths": paths, "write_dir": "/tmp"})
    except Stopped as e:
        return f"its probe stopped ({e.why})"
    if reply.get("ok") is not True:
        return _printable(reply.get("error"), 300) or "its probe failed"
    escaped = sorted(k for k, v in (reply.get("value") or {}).items() if v is not False)
    return f"its probe reached {', '.join(escaped)}" if escaped else ""


def _run(task: str, payload: bytes, args: dict) -> tuple[dict, bytes]:
    """Start a child for `task`, hand it `payload`, and return its answer (header, tail). Stopped on time, size or a
    child that ends without one."""
    lim = LIMITS[task]
    head = json.dumps({"task": task, "args": args, "size": len(payload), "ppid": os.getpid(),
                       "limits": {"mem": lim["mem"], "cpu": lim["cpu"]}}).encode() + b"\n"
    with _slots:
        return _exchange(head, payload, lim)


def _exchange(head: bytes, payload: bytes, lim: dict) -> tuple[dict, bytes]:
    mine, theirs = [], []                               # the server's pipe ends, and the child's
    try:
        for child_reads in (True, False, False):          # its stdin, stdout, stderr
            r, w = os.pipe2(os.O_CLOEXEC)
            mine.append(w if child_reads else r)
            theirs.append(r if child_reads else w)
        w_in, r_out, r_err = mine
        argv = [sys.executable, "-I", "-B", "-c", _BOOT, str(ROOT)]
        env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}
        actions = [(os.POSIX_SPAWN_DUP2, theirs[0], 0), (os.POSIX_SPAWN_DUP2, theirs[1], 1),
                   (os.POSIX_SPAWN_DUP2, theirs[2], 2), (os.POSIX_SPAWN_CLOSEFROM, 3)]
        defaults = (signal.SIGPIPE, signal.SIGXCPU, signal.SIGXFSZ, signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
        pid = os.posix_spawn(sys.executable, argv, env, file_actions=actions, setsigdef=defaults, setsigmask=())
    except OSError as e:
        for fd in mine:
            os.close(fd)
        raise Stopped("start", str(e)) from None
    finally:
        for fd in theirs:
            os.close(fd)
    out, err, why, code = bytearray(), bytearray(), "", None
    deadline = time.monotonic() + lim["wall"]
    sel = selectors.DefaultSelector()
    feeder = None
    try:
        feeder = threading.Thread(target=_feed, args=(w_in, head, payload), daemon=True, name="sandbox-feed")
        feeder.start()
        mine.remove(w_in)                               # the feeder closes it
        sel.register(r_out, selectors.EVENT_READ, "out")
        sel.register(r_err, selectors.EVENT_READ, "err")
        streams = 2
        while streams and not why:
            left = deadline - time.monotonic()
            if left <= 0:
                why = "time"
                break
            for key, _ in sel.select(min(left, 1.0)):
                chunk = os.read(key.fd, 1 << 20)
                if not chunk:
                    sel.unregister(key.fd)
                    streams -= 1
                elif key.data == "out":
                    out += chunk
                    if len(out) > lim["out"]:
                        why = "size"
                        break
                elif len(err) < 1 << 16:
                    err += chunk[:(1 << 16) - len(err)]
        code = _reap(pid, 0 if why else deadline)
    finally:
        if code is None:                                # left early: the child must not outlive the request
            _reap(pid, 0)
        sel.close()
        for fd in mine:
            os.close(fd)
        if feeder is not None:
            feeder.join(5)
    last = _printable(err.decode("utf-8", "replace").strip().rsplit("\n", 1)[-1], 300)
    if why:
        raise Stopped(why, last if why != "size" else "")
    if code in (-signal.SIGXCPU, -signal.SIGKILL):
        raise Stopped("time", last)
    if code != 0:
        raise Stopped("ended", f"exit {code}" + (f": {last}" if last else ""))
    try:
        n = struct.unpack(">I", bytes(out[:4]))[0]
        if 4 + n > len(out):
            raise ValueError("framing")
        reply = json.loads(bytes(out[4:4 + n]))
        tail = bytes(out[4 + n:])
        if not isinstance(reply, dict) or reply.get("tail") != len(tail):
            raise ValueError("framing")
    except (struct.error, ValueError, RecursionError):
        raise Stopped("ended", "a malformed answer") from None
    return reply, tail


def _feed(fd: int, head: bytes, payload: bytes):
    try:
        _write_all(fd, head)
        _write_all(fd, payload)
    except OSError:                                     # the child stopped reading: its answer says why
        pass
    finally:
        os.close(fd)


def _reap(pid: int, deadline: float) -> int:
    """The child's exit: its code, or minus the signal that ended it. Killed once `deadline` has passed."""
    while True:
        done, status_ = os.waitpid(pid, os.WNOHANG)
        if done:
            return os.waitstatus_to_exitcode(status_)
        if time.monotonic() >= deadline:
            os.kill(pid, signal.SIGKILL)
            return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
        time.sleep(0.005)


def _write_all(fd: int, data) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view[:1 << 20]):]


# ------------------------------------------------------------------------------------------------ the child's side
_answer_fd = -1
_inherited: list[int] = []                      # descriptors past stdio that came with the child, before it opened any


def child_main() -> None:
    """Read the task, confine this process, run the task, answer. Never returns."""
    global _answer_fd, _inherited
    _inherited = [fd for fd in range(3, 1024) if _is_open(fd)]
    _answer_fd = os.dup(1)
    os.dup2(2, 1)                                       # stray writes to stdout go where the server discards them
    sys.stdout = io.StringIO()
    code = 0
    try:
        head = json.loads(_read_line(0, 1 << 16))
        task, args = head["task"], head["args"]
        data = _read_exact(0, int(head["size"]))
        why = _confine(head["limits"], int(head["ppid"]))
        tail = b""
        if why:
            reply = {"ok": False, "why": "jail", "error": why}
        else:
            try:
                value, tail = _TASKS[task](data, args)
                reply = {"ok": True, "value": value}
            except MemoryError:
                reply, tail = {"ok": False, "why": "memory"}, b""
            except ValueError as e:
                reply, tail = {"ok": False, "why": "value", "error": str(e)[:2000]}, b""
            except Exception as e:  # noqa: BLE001  any other failure of a reader on a hostile input
                reply, tail = {"ok": False, "why": "error", "error": type(e).__name__}, b""
        reply["log"] = sys.stdout.getvalue().splitlines()[-8:]
        reply["tail"] = len(tail)
        body = json.dumps(reply).encode()
        _write_all(_answer_fd, struct.pack(">I", len(body)))
        _write_all(_answer_fd, body)
        _write_all(_answer_fd, tail)
    except BaseException:  # noqa: BLE001  no answer: the server reports the exit
        code = 70
    os._exit(code)


def _is_open(fd: int) -> bool:
    try:
        os.fstat(fd)
        return True
    except OSError:
        return False


def _read_line(fd: int, limit: int) -> bytes:
    buf = bytearray()
    while not buf.endswith(b"\n"):
        chunk = os.read(fd, 1)
        if not chunk or len(buf) >= limit:
            raise EOFError("no task")
        buf += chunk
    return bytes(buf)


def _read_exact(fd: int, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = os.read(fd, min(n - len(buf), 1 << 20))
        if not chunk:
            raise EOFError("short payload")
        buf += chunk
    return bytes(buf)


def _confine(limits: dict, ppid: int) -> str:
    """Confine this process for good: "" when done, else why it could not be."""
    import ctypes
    import resource
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_SET_PDEATHSIG, int(signal.SIGKILL), 0, 0, 0) != 0 or os.getppid() != ppid:
        return "the server is gone"
    try:
        os.nice(10)                                     # the engine's CPU workers come first
    except OSError:
        pass
    cpu = int(limits["cpu"])
    try:
        for res, soft, hard in ((resource.RLIMIT_AS, limits["mem"], limits["mem"]), (resource.RLIMIT_CPU, cpu, cpu + 5),
                                (resource.RLIMIT_FSIZE, 0, 0), (resource.RLIMIT_NOFILE, 64, 64),
                                (resource.RLIMIT_NPROC, 0, 0), (resource.RLIMIT_CORE, 0, 0),
                                (resource.RLIMIT_MEMLOCK, 0, 0)):
            resource.setrlimit(res, (int(soft), int(hard)))
    except (OSError, ValueError) as e:
        return f"setrlimit: {e}"
    roots = {os.path.realpath(p) for p in ("/usr", sys.prefix, sys.base_prefix, sys.exec_prefix, str(ROOT / "serve"))
             if os.path.isdir(p)}
    return _landlock(libc, sorted(roots))


def _landlock(libc, roots) -> str:
    import ctypes

    class Ruleset(ctypes.Structure):
        _fields_ = [("fs", ctypes.c_uint64), ("net", ctypes.c_uint64), ("scoped", ctypes.c_uint64)]

    class Beneath(ctypes.Structure):
        _pack_ = 1
        _fields_ = [("allowed", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]

    call = libc.syscall
    call.restype = ctypes.c_long
    abi = call(ctypes.c_long(_SYS_CREATE), None, ctypes.c_size_t(0), ctypes.c_uint32(1))
    if abi < _ABI_NEEDED:
        return f"Landlock is unavailable ({os.strerror(ctypes.get_errno())})" if abi < 0 else \
            f"Landlock ABI {abi} is too old (needs {_ABI_NEEDED})"
    attr = Ruleset(_FS_ALL, _NET_TCP, _SCOPED)
    ruleset = call(ctypes.c_long(_SYS_CREATE), ctypes.byref(attr), ctypes.c_size_t(ctypes.sizeof(attr)),
                   ctypes.c_uint32(0))
    if ruleset < 0:
        return f"landlock_create_ruleset: {os.strerror(ctypes.get_errno())}"
    try:
        for root in roots:
            fd = os.open(root, os.O_PATH | os.O_CLOEXEC)
            try:
                rule = Beneath(_FS_READ, fd)
                if call(ctypes.c_long(_SYS_ADD), ctypes.c_int(ruleset), ctypes.c_int(1), ctypes.byref(rule),
                        ctypes.c_uint32(0)) != 0:
                    return f"landlock_add_rule {root}: {os.strerror(ctypes.get_errno())}"
            finally:
                os.close(fd)
        if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            return f"no_new_privs: {os.strerror(ctypes.get_errno())}"
        if call(ctypes.c_long(_SYS_RESTRICT), ctypes.c_int(ruleset), ctypes.c_uint32(0)) != 0:
            return f"landlock_restrict_self: {os.strerror(ctypes.get_errno())}"
    finally:
        os.close(ruleset)
    return ""


def _task_pdf(data: bytes, args: dict):
    from serve.api import documents
    for k in _PDF_KNOBS:
        setattr(documents, k, int(args[k]))
    pages, read, items = documents._read_pdf(data, args["name"], args["want"])
    return {"pages": pages, "read": read, "items": list(items)}, b""


def _task_office(data: bytes, args: dict):
    from serve.api import documents
    for k in _OFFICE_KNOBS:
        setattr(documents, k, int(args[k]))
    kind = documents._office_kind(data)
    if kind is None:
        return {"kind": None}, b""
    body, count = documents._read_office(data, args["name"], kind)
    return {"kind": kind, "count": count}, body.encode("utf-8")


def _task_image(data: bytes, args: dict):
    from serve.engine import vision
    vision.IMAGE_MAX_PIXELS, vision.PILLOW_FORMATS = int(args["max_pixels"]), tuple(args["formats"])
    if data[:3] == b"\xff\xd8\xff" and not vision.Vision._exif_rotated(data):
        return {"same": True}, b""
    return {"same": False}, vision.Vision._converted(data)


def _task_probe(data: bytes, args: dict):
    """What the jail lets through, each False when it is held: reads, a write, a process, TCP, a signal, the server's
    descriptors. Tests also ask it to allocate or spin."""
    import errno
    import socket

    def reached(fn) -> bool:
        try:
            fn()
            return True
        except OSError as e:
            return e.errno not in (errno.EACCES, errno.EPERM, errno.EAGAIN)

    def read(path):
        if os.path.isdir(path):
            os.listdir(path)
        else:
            with open(path, "rb") as f:
                f.read(1)

    def write():
        path = os.path.join(args["write_dir"], f".sandbox-probe-{os.getpid()}")
        with open(path, "xb") as f:
            f.write(b"x")
        os.unlink(path)

    def fork():
        pid = os.fork()
        if pid == 0:
            os._exit(0)
        os.waitpid(pid, 0)

    def tcp():
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(2)
            s.connect(("127.0.0.1", 9))

    out = {f"read {p}": reached(lambda p=p: read(p)) for p in args.get("paths", [])}
    out["write"] = reached(write) if args.get("write_dir") else False
    out["process"] = reached(fork)
    out["tcp"] = reached(tcp)
    out["signal"] = reached(lambda: os.kill(os.getppid(), 0))
    out["descriptors"] = _inherited or False
    if args.get("alloc_mib"):
        bytearray(int(args["alloc_mib"]) << 20)
    if args.get("spin_s"):
        end = time.monotonic() + float(args["spin_s"])
        while time.monotonic() < end:
            pass
    return out, b""


_TASKS = {"pdf": _task_pdf, "office": _task_office, "image": _task_image, "probe": _task_probe}

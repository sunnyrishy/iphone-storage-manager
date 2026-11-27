"""Device backends: a real iPhone over USB (pymobiledevice3 / AFC) and a mock phone for demos and tests."""
from __future__ import annotations

import asyncio
import hashlib
import os
import posixpath
import random
import struct
import sys
import threading
import zlib
from pathlib import Path
from typing import Callable, Iterator, Optional

CHUNK = 4 * 1024 * 1024

# Folders where deleting is allowed. Everything else on the phone is shown as read-only.
DELETABLE_ROOTS = ("/DCIM", "/Recordings", "/Downloads", "/Books", "/general_storage", "/PublicStaging")


def is_deletable(path: str) -> bool:
    return any(path == r or path.startswith(r + "/") for r in DELETABLE_ROOTS)


def valid_device_path(path: str) -> bool:
    return (
        isinstance(path, str)
        and path.startswith("/")
        and path == posixpath.normpath(path)
        and ".." not in path.split("/")
        and "\x00" not in path
    )


class DeviceError(Exception):
    """Raised with a user-facing message and a short machine-readable state."""

    def __init__(self, state: str, message: str):
        super().__init__(message)
        self.state = state
        self.message = message


# ---------------------------------------------------------------------------
# Real iPhone
# ---------------------------------------------------------------------------
class RealBackend:
    name = "usb"

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True, name="afc-loop").start()
        self.lockdown = None
        self.afc = None
        self._conn_lock = threading.Lock()

    # -- plumbing ----------------------------------------------------------
    def _run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result()

    async def _connect(self):
        if self.afc is not None:
            return
        try:
            from pymobiledevice3.lockdown import create_using_usbmux
            from pymobiledevice3.services.afc import AfcService
        except ImportError as e:  # pragma: no cover
            raise DeviceError("missing_lib", "pymobiledevice3 is not installed. Run: pip install pymobiledevice3") from e
        try:
            lockdown = await create_using_usbmux(connection_type="USB", autopair=True, pair_timeout=3)
            afc = AfcService(lockdown)
            await afc.__aenter__()
        except DeviceError:
            raise
        except BaseException as e:  # noqa: BLE001
            raise self._translate(e) from e
        self.lockdown, self.afc = lockdown, afc

    @staticmethod
    def _translate(e: BaseException) -> DeviceError:
        n = type(e).__name__
        if n == "ConnectionFailedToUsbmuxdError":
            if sys.platform.startswith("win"):
                msg = "Windows has no Apple USB service running. Install Apple Devices from the Microsoft Store (or iTunes), restart this helper, then plug in your iPhone."
            elif sys.platform == "darwin":
                msg = "The Mac USB service is not responding. Unplug and replug the iPhone, then restart this helper."
            else:
                msg = "The usbmuxd service is not running. Install it (sudo apt install usbmuxd) and start it, then restart this helper."
            return DeviceError("no_driver", msg)
        if n in ("NoDeviceConnectedError", "DeviceNotFoundError") or (n == "ConnectionFailedError"):
            return DeviceError("no_device", "No iPhone found. Plug it in with a USB cable and unlock it.")
        if n == "PasswordRequiredError":
            return DeviceError("locked", "Your iPhone is locked. Unlock it, then try again.")
        if n in ("PairingDialogResponsePendingError", "TimeoutError", "CancelledError", "NotPairedError"):
            return DeviceError("trust", "Tap Trust on your iPhone and enter your passcode, then try again.")
        if n == "UserDeniedPairingError":
            return DeviceError("denied", "Trust was declined. Unplug the cable, plug it back in, and tap Trust.")
        return DeviceError("error", f"{n}: {e}")

    async def _reset(self):
        afc, lk = self.afc, self.lockdown
        self.afc = self.lockdown = None
        for obj, fn in ((afc, "aclose"), (lk, "close")):
            try:
                if obj is not None:
                    await getattr(obj, fn)()
            except BaseException:  # noqa: BLE001
                pass

    def _call(self, make_coro: Callable):
        """Run an AFC coroutine, reconnecting once if the cable was pulled."""
        for attempt in (0, 1):
            async def go():
                await self._connect()
                return await make_coro(self.afc)

            try:
                return self._run(go())
            except DeviceError:
                raise
            except BaseException as e:  # noqa: BLE001
                n = type(e).__name__
                if n.startswith("Afc"):  # a real file error (missing file, permission), not a dead link
                    raise
                self._run(self._reset())
                if attempt == 0 and n in ("ConnectionTerminatedError", "BrokenPipeError", "ConnectionResetError", "ConnectionAbortedError", "IncompleteReadError"):
                    continue
                raise self._translate(e) from e
        raise DeviceError("error", "Lost connection to the iPhone.")

    # -- public API --------------------------------------------------------
    def info(self) -> dict:
        async def go(afc):
            ld = self.lockdown
            vals = ld.all_values
            disk = {}
            try:
                disk = await ld.get_value(domain="com.apple.disk_usage") or {}
            except BaseException:  # noqa: BLE001
                pass
            total = disk.get("TotalDataCapacity") or disk.get("TotalDiskCapacity")
            free = disk.get("AmountDataAvailable") or disk.get("TotalDataAvailable")
            if not total:
                di = await afc.get_device_info()
                total, free = int(di.get("FSTotalBytes", 0)), int(di.get("FSFreeBytes", 0))
            return {
                "name": vals.get("DeviceName") or "iPhone",
                "model": vals.get("ProductType"),
                "ios": vals.get("ProductVersion"),
                "udid": vals.get("UniqueDeviceID"),
                "total": int(total or 0),
                "free": int(free or 0),
                "mock": False,
            }

        return self._call(go)

    def scan(self, on_progress: Callable[[int, str], None], cancelled: Callable[[], bool]) -> list:
        """Return [[path, size, mtime, kind]], kind 'f' = file, 'p' = read-only system folder total."""
        out: list = []

        async def go(afc):
            sem = asyncio.Semaphore(8)

            async def st(p):
                async with sem:
                    try:
                        return p, await afc.stat(p)
                    except BaseException:  # noqa: BLE001
                        return p, None

            async def visit(d):
                if cancelled():
                    return
                try:
                    names = await afc.listdir(d)
                except BaseException:  # noqa: BLE001
                    return
                res = await asyncio.gather(*[st(posixpath.join(d, n)) for n in names if n not in (".", "..", "")])
                subdirs = []
                for p, s in res:
                    if s is None:
                        continue
                    if s.get("st_ifmt") == "S_IFDIR":
                        subdirs.append(p)
                    else:
                        out.append([p, int(s["st_size"]), int(s["st_mtime"].timestamp()), "f"])
                on_progress(len(out), d)
                for sd in subdirs:
                    await visit(sd)

            top = await afc.listdir("/")
            for name in sorted(top):
                if cancelled():
                    break
                p = "/" + name
                try:
                    s = await afc.stat(p)
                except BaseException:  # noqa: BLE001
                    continue
                if s.get("st_ifmt") != "S_IFDIR":
                    out.append([p, int(s["st_size"]), int(s["st_mtime"].timestamp()), "f"])
                elif is_deletable(p):
                    await visit(p)
                else:
                    # Read-only system folder: list its children with sizes so you can see where the space is.
                    mtime = int(s["st_mtime"].timestamp())
                    try:
                        kids = await afc.listdir(p)
                    except BaseException:  # noqa: BLE001
                        kids = []
                    added = 0
                    for k in sorted(kids):
                        kp = p + "/" + k
                        try:
                            ks = await afc.stat(kp)
                            if ks.get("st_ifmt") == "S_IFDIR":
                                size = (await afc.get_size_of_path_contents(kp)).get("st_size", 0)
                            else:
                                size = ks["st_size"]
                        except BaseException:  # noqa: BLE001
                            continue
                        out.append([kp, int(size), mtime, "p"])
                        added += 1
                    if not added:
                        out.append([p, 0, mtime, "p"])
                    on_progress(len(out), p)

        self._call(go)
        return out

    def stat(self, path: str) -> dict:
        async def go(afc):
            s = await afc.stat(path)
            return {"size": int(s["st_size"]), "mtime": int(s["st_mtime"].timestamp()), "dir": s.get("st_ifmt") == "S_IFDIR"}

        return self._call(go)

    def read(self, path: str, offset: int = 0) -> Iterator[bytes]:
        handle = self._call(lambda afc: afc.fopen(path, "r"))
        try:
            while True:
                data = self._call(lambda afc: afc.pread(handle, CHUNK, offset))
                if not data:
                    break
                yield data
                offset += len(data)
                if len(data) < CHUNK:
                    break
        finally:
            try:
                self._call(lambda afc: afc.fclose(handle))
            except BaseException:  # noqa: BLE001
                pass

    def read_range(self, path: str, start: int, end: int) -> Iterator[bytes]:
        """Yield bytes [start, end] inclusive, in 1 MB pieces, for streaming previews."""
        handle = self._call(lambda afc: afc.fopen(path, "r"))
        try:
            pos = start
            while pos <= end:
                want = min(1024 * 1024, end - pos + 1)
                data = self._call(lambda afc: afc.pread(handle, want, pos))
                if not data:
                    break
                yield data
                pos += len(data)
        finally:
            try:
                self._call(lambda afc: afc.fclose(handle))
            except BaseException:  # noqa: BLE001
                pass

    def sha1(self, path: str) -> Optional[bytes]:
        try:
            h = self._call(lambda afc: afc.get_file_hash(path))
            return bytes(h) if h and len(h) == 20 else None
        except BaseException:  # noqa: BLE001
            return None

    def delete(self, path: str) -> None:
        self._call(lambda afc: afc.rm_single(path))

    def exists(self, path: str) -> bool:
        try:
            self.stat(path)
            return True
        except BaseException as e:  # noqa: BLE001
            if type(e).__name__ == "AfcFileNotFoundError":
                return False
            raise

    def write_new(self, path: str, chunks: Iterator[bytes]) -> None:
        """Create a file on the phone from an iterator of byte chunks (used by the delete self-test)."""
        folder = posixpath.dirname(path)
        try:
            self._call(lambda afc: afc.makedirs(folder))
        except BaseException:  # noqa: BLE001
            pass
        handle = self._call(lambda afc: afc.fopen(path, "w"))
        try:
            for data in chunks:
                self._call(lambda afc: afc.fwrite(handle, data))
        finally:
            self._call(lambda afc: afc.fclose(handle))


# ---------------------------------------------------------------------------
# Mock phone (for the demo mode and automated tests)
# ---------------------------------------------------------------------------
def _png(w: int, h: int, seed: int) -> bytes:
    rnd = random.Random(seed)
    c1 = [rnd.randint(40, 230) for _ in range(3)]
    c2 = [rnd.randint(40, 230) for _ in range(3)]
    rows = bytearray()
    for y in range(h):
        rows.append(0)
        t = y / max(h - 1, 1)
        for x in range(w):
            u = x / max(w - 1, 1)
            for k in range(3):
                rows.append(int(c1[k] * (1 - t) * (1 - u) + c2[k] * t * u + 40 * u * (1 - t)) & 255)

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(bytes(rows), 6)) + chunk(b"IEND", b"")


class MockBackend:
    name = "mock"
    TOTAL = 128 * 1000**3
    BASE_USED = 96 * 1000**3  # pretend the rest of the phone (apps, system) uses this

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        if not (self.root / "DCIM").exists():
            self._populate()

    def _populate(self) -> None:
        rnd = random.Random(7)
        for d in ("DCIM/100APPLE", "DCIM/101APPLE", "Recordings", "Downloads", "PhotoData", "iTunes_Control"):
            (self.root / d).mkdir(parents=True, exist_ok=True)
        n = 0
        for folder, count in (("DCIM/100APPLE", 46), ("DCIM/101APPLE", 38)):
            for i in range(count):
                n += 1
                w, h = rnd.choice([(320, 240), (240, 320), (400, 300)])
                data = _png(w, h, n)
                data += os.urandom(rnd.randint(80_000, 2_400_000))
                ext = rnd.choice(["PNG", "PNG", "PNG"])
                p = self.root / folder / f"IMG_{1000 + n}.{ext}"
                p.write_bytes(data)
                os.utime(p, (1_700_000_000 + n * 86400, 1_700_000_000 + n * 86400))
        for i in range(9):
            p = self.root / "DCIM/101APPLE" / f"IMG_{2000 + i}.MOV"
            p.write_bytes(os.urandom(rnd.randint(4_000_000, 22_000_000)))
            os.utime(p, (1_705_000_000 + i * 86400 * 3, 1_705_000_000 + i * 86400 * 3))
        for i in range(4):
            (self.root / "Recordings" / f"Voice {i + 1:03d}.m4a").write_bytes(os.urandom(rnd.randint(300_000, 2_000_000)))
        (self.root / "Downloads" / "conference-talk.pdf").write_bytes(os.urandom(3_200_000))
        (self.root / "PhotoData" / "Photos.sqlite").write_bytes(os.urandom(5_000_000))
        (self.root / "iTunes_Control" / "iTunes.db").write_bytes(os.urandom(900_000))

    def _p(self, path: str) -> Path:
        assert valid_device_path(path)
        return self.root / path.lstrip("/")

    def info(self) -> dict:
        used_files = sum(f.stat().st_size for f in self.root.rglob("*") if f.is_file())
        return {
            "name": "Demo iPhone (mock)",
            "model": "iPhone15,2",
            "ios": "18.0",
            "udid": "MOCK",
            "total": self.TOTAL,
            "free": self.TOTAL - self.BASE_USED - used_files,
            "mock": True,
        }

    def scan(self, on_progress, cancelled) -> list:
        out = []
        for top in sorted(self.root.iterdir()):
            p = "/" + top.name
            if top.is_file():
                out.append([p, top.stat().st_size, int(top.stat().st_mtime), "f"])
            elif is_deletable(p):
                for f in sorted(top.rglob("*")):
                    if f.is_file():
                        out.append(["/" + f.relative_to(self.root).as_posix(), f.stat().st_size, int(f.stat().st_mtime), "f"])
                        if len(out) % 20 == 0:
                            on_progress(len(out), p)
            else:
                kids = sorted(top.iterdir())
                for k in kids:
                    size = sum(f.stat().st_size for f in k.rglob("*") if f.is_file()) if k.is_dir() else k.stat().st_size
                    out.append(["/" + k.relative_to(self.root).as_posix(), size, int(k.stat().st_mtime), "p"])
                if not kids:
                    out.append([p, 0, int(top.stat().st_mtime), "p"])
            if cancelled():
                break
        on_progress(len(out), "/")
        return out

    def stat(self, path: str) -> dict:
        s = self._p(path).stat()
        return {"size": s.st_size, "mtime": int(s.st_mtime), "dir": self._p(path).is_dir()}

    def read(self, path: str, offset: int = 0) -> Iterator[bytes]:
        with open(self._p(path), "rb") as f:
            f.seek(offset)
            while True:
                b = f.read(1024 * 1024)
                if not b:
                    return
                yield b

    def read_range(self, path: str, start: int, end: int) -> Iterator[bytes]:
        with open(self._p(path), "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                b = f.read(min(1024 * 1024, left))
                if not b:
                    return
                left -= len(b)
                yield b

    def sha1(self, path: str) -> Optional[bytes]:
        h = hashlib.sha1()
        with open(self._p(path), "rb") as f:
            for b in iter(lambda: f.read(1 << 20), b""):
                h.update(b)
        return h.digest()

    def delete(self, path: str) -> None:
        self._p(path).unlink()

    def exists(self, path: str) -> bool:
        return self._p(path).exists()

    def write_new(self, path: str, chunks: Iterator[bytes]) -> None:
        f = self._p(path)
        f.parent.mkdir(parents=True, exist_ok=True)
        with open(f, "wb") as out:
            for c in chunks:
                out.write(c)

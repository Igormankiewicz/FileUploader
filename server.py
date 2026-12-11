#!/usr/bin/env python3
"""LAN file collection: clients SEND files, the host DOWNLOADS them.

Every client device that uploads gets its own slot, keyed by its source IP:
re-sending from the same IP replaces that IP's file, other IPs are untouched.
The host (this machine, via http://127.0.0.1:PORT) sees a list of client IPs
and can download (or delete) the file from each one. Clients cannot list or
download anything — sending is all they can do. Enforced server-side.

Run:  python3 server.py        (or ./run.sh)
"""

import asyncio
import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import threading
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
CHUNK = 1024 * 1024  # 1 MiB streaming chunks
RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)$")


def sanitize_filename(name: str | None) -> str:
    """Client filename -> safe display/download name. Never used as a disk path."""
    base = Path(name or "").name
    base = base.replace("\r", "").replace("\n", "").replace("\x00", "").strip()
    return base or "file"


def clean_sender_name(raw: str | None) -> str:
    """Typed display name -> tidy single line, max 80 chars ('' if none given)."""
    raw = (raw or "").replace("\x00", "").replace("\r", " ").replace("\n", " ")
    return " ".join(raw.split())[:80].strip()


def content_disposition(name: str) -> str:
    fallback = "".join(
        c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in name
    ) or "file"
    encoded = quote(name, safe="!#$&+.^_`|~-")
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def is_host(request: Request) -> bool:
    """The host is this server machine itself (loopback: 127.0.0.1 / ::1)."""
    host = client_ip(request)
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def ip_dir_name(ip: str) -> str:
    """'192.168.1.50' / 'fe80::1' -> safe directory name (metadata keeps the real IP)."""
    return re.sub(r"[^A-Za-z0-9]", "_", ip) or "unknown"


class Storage:
    """One file per client IP under data/clients/<ip>/, replaced atomically."""

    def __init__(self, data_dir: Path, max_bytes: int = 0):
        self.data_dir = Path(data_dir)
        self.clients_dir = self.data_dir / "clients"
        self.clients_dir.mkdir(parents=True, exist_ok=True)
        self.max_bytes = max_bytes  # 0 = unlimited
        self.lock = threading.Lock()          # guards per-IP slots
        self.upload_lock = threading.Lock()   # one upload at a time

    def _slot(self, ip: str) -> Path:
        return self.clients_dir / ip_dir_name(ip)

    def _read_entry(self, slot: Path) -> dict | None:
        meta_path = slot / "metadata.json"
        if not (slot / "file").exists() or not meta_path.exists():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not (isinstance(meta, dict) and "ip" in meta):
            return None
        meta.setdefault("sender_name", "")  # files sent before names existed
        return meta

    def get_for_ip(self, ip: str) -> dict | None:
        with self.lock:
            return self._read_entry(self._slot(ip))

    def list_all(self) -> list[dict]:
        with self.lock:
            entries = [
                meta
                for slot in sorted(self.clients_dir.iterdir(), key=lambda p: p.name)
                if slot.is_dir() and (meta := self._read_entry(slot))
            ]
        return sorted(entries, key=lambda m: (m["uploaded_at"], m["ip"]))

    def commit(self, ip: str, temp_path: Path, metadata: dict) -> None:
        with self.lock:
            slot = self._slot(ip)
            slot.mkdir(parents=True, exist_ok=True)
            os.replace(temp_path, slot / "file")
            meta_tmp = slot / f".meta-{uuid.uuid4().hex}.tmp"
            meta_tmp.write_text(json.dumps(metadata), encoding="utf-8")
            os.replace(meta_tmp, slot / "metadata.json")

    def delete_for_ip(self, ip: str) -> bool:
        with self.lock:
            slot = self._slot(ip)
            existed = (slot / "file").exists()
            shutil.rmtree(slot, ignore_errors=True)
            return existed

    def snapshot(self) -> list[tuple[dict, Path]]:
        """(metadata, file path) for every client file, taken under the lock."""
        with self.lock:
            out = []
            for slot in sorted(self.clients_dir.iterdir(), key=lambda p: p.name):
                if not slot.is_dir():
                    continue
                meta = self._read_entry(slot)
                if meta:
                    out.append((meta, slot / "file"))
            return sorted(out, key=lambda t: (t[0]["uploaded_at"], t[0]["ip"]))

    def open_for_ip(self, ip: str):
        """Open that IP's file (snapshot handle) + metadata, or (None, None)."""
        with self.lock:
            slot = self._slot(ip)
            meta = self._read_entry(slot)
            if meta is None:
                return None, None
            return open(slot / "file", "rb"), meta


def parse_range(header: str, size: int):
    """Single-range parser. Returns (start, end) inclusive, or None if invalid."""
    m = RANGE_RE.match(header.strip())
    if not m or size == 0:
        return None
    start_s, end_s = m.groups()
    if start_s == "" and end_s == "":
        return None
    if start_s == "":
        start = max(size - int(end_s), 0)
        end = size - 1
    else:
        start = int(start_s)
        end = min(int(end_s), size - 1) if end_s else size - 1
    if start > end or start >= size:
        return None
    return start, end


def sender_label(meta: dict) -> str:
    """Label used to rename duplicate files: typed name, else the IP.

    'Jan Kowalski' -> 'JanKowalski'; no name -> '192_168_1_50'.
    """
    label = re.sub(r"[^\w-]", "", meta.get("sender_name") or "", flags=re.UNICODE)
    if label:
        return label[:60]
    return re.sub(r"[^A-Za-z0-9_-]", "_", meta.get("ip") or "unknown")


def _suffix_of(filename: str) -> str:
    """Everything from the first dot: 'main.py'->'.py', 'a.tar.gz'->'.tar.gz'."""
    idx = filename.find(".")
    return filename[idx:] if idx > 0 else ""


def zip_entry_names(metas: list[dict]) -> list[str]:
    """Flat ZIP entry names for all files.

    Unique filenames keep their name. When a filename repeats (e.g. two
    'main.py'), every copy is renamed to '<sender-label><suffix>' — the
    typed name if given, otherwise the client IP. Further collisions (same
    name typed twice, or colliding with a unique file) get '-<ip>' and then
    a counter appended, so all entries stay unique.
    """
    groups: dict[str, list[int]] = {}
    for i, meta in enumerate(metas):
        groups.setdefault(meta["name"].casefold(), []).append(i)

    names: list[str | None] = [None] * len(metas)
    used: set[str] = set()

    # 1) Filenames that occur once keep their original name.
    for idxs in groups.values():
        if len(idxs) == 1:
            i = idxs[0]
            clean = metas[i]["name"].replace("\\", "_")
            names[i] = clean
            used.add(clean.casefold())

    # 2) Repeated filenames are renamed after the sender (name, else IP).
    for idxs in groups.values():
        if len(idxs) == 1:
            continue
        for i in idxs:
            meta = metas[i]
            suffix = _suffix_of(meta["name"])
            label = sender_label(meta)
            candidate = f"{label}{suffix}"
            if candidate.casefold() in used:
                ip_label = re.sub(r"[^A-Za-z0-9_-]", "_", meta.get("ip") or "unknown")
                candidate = f"{label}-{ip_label}{suffix}"
            stem_end = len(candidate) - len(suffix) if suffix else len(candidate)
            counter = 2
            while candidate.casefold() in used:
                candidate = f"{candidate[:stem_end]}-{counter}{suffix}"
                counter += 1
            names[i] = candidate
            used.add(candidate.casefold())

    return [n or "file" for n in names]


ZIP_ROOT = "files"


def build_zip(entries: list[tuple[dict, Path]], zip_path: Path) -> None:
    """Bundle every client's file flat into one folder (sync; run in a thread)."""
    names = zip_entry_names([meta for meta, _ in entries])
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{ZIP_ROOT}/", "")  # explicit folder entry for extractors
        for (_, path), final_name in zip(entries, names):
            zf.write(path, f"{ZIP_ROOT}/{final_name}")


def create_app(
    data_dir: Path | None = None,
    max_bytes: int | None = None,
) -> FastAPI:
    if data_dir is None:
        data_dir = Path(os.environ.get("DATA_DIR", BASE_DIR / "data"))
    if max_bytes is None:
        max_bytes = int(os.environ.get("MAX_UPLOAD_BYTES", "0") or 0)
    store = Storage(data_dir, max_bytes)
    app = FastAPI(title="Tel Aviv Impressed — LAN File Collection")
    app.state.store = store

    def host_only() -> JSONResponse:
        return JSONResponse(
            {"detail": "Only the host can download. Clients can send (upload) files."},
            status_code=403,
        )

    def client_only() -> JSONResponse:
        return JSONResponse(
            {"detail": "The host downloads files; only client devices can send them."},
            status_code=403,
        )

    @app.get("/")
    async def index():
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/status")
    async def status(request: Request):
        host = is_host(request)
        ip = client_ip(request)
        return {
            "role": "host" if host else "client",
            "is_host": host,
            "ip": ip,
            "can_upload": not host,
            "can_download": host,
            # A client sees only its own slot; the host uses /api/files.
            "own_file": None if host else store.get_for_ip(ip),
        }

    @app.get("/api/files")
    async def files(request: Request):
        if not is_host(request):
            return host_only()
        return {"files": store.list_all()}

    @app.get("/download-all")
    async def download_all(request: Request):
        if not is_host(request):
            return host_only()
        entries = store.snapshot()
        if not entries:
            return JSONResponse(
                {"detail": "No client has sent a file yet."}, status_code=404
            )
        zip_path = store.data_dir / f".batch-{uuid.uuid4().hex}.zip"
        try:
            await asyncio.to_thread(build_zip, entries, zip_path)
        except FileNotFoundError:
            zip_path.unlink(missing_ok=True)
            return JSONResponse(
                {"detail": "A file changed while preparing the download; try again."},
                status_code=409,
            )
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        handle = open(zip_path, "rb")

        def stream_zip():
            try:
                while chunk := handle.read(CHUNK):
                    yield chunk
            finally:
                handle.close()
                zip_path.unlink(missing_ok=True)

        return StreamingResponse(
            stream_zip(),
            media_type="application/zip",
            headers={
                "Content-Disposition": content_disposition(f"files-{stamp}.zip"),
            },
        )

    @app.post("/upload")
    async def upload(
        request: Request,
        file: UploadFile = File(...),
        sender_name: str = Form(""),
    ):
        if is_host(request):
            return client_only()
        if not file.filename:
            return JSONResponse({"detail": "No file received."}, status_code=400)
        if not store.upload_lock.acquire(blocking=False):
            return JSONResponse(
                {"detail": "Another upload is already in progress. Try again shortly."},
                status_code=409,
            )
        ip = client_ip(request)
        temp_path = store.data_dir / f".tmp-{uuid.uuid4().hex}"
        try:
            free = shutil.disk_usage(store.data_dir).free
            digest = hashlib.sha256()
            size = 0
            with open(temp_path, "wb") as out:
                while chunk := await file.read(CHUNK):
                    size += len(chunk)
                    if store.max_bytes and size > store.max_bytes:
                        return JSONResponse(
                            {"detail": "File exceeds the maximum upload size."},
                            status_code=413,
                        )
                    if size > free:
                        return JSONResponse(
                            {"detail": "Not enough disk space on the server."},
                            status_code=507,
                        )
                    digest.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            metadata = {
                "ip": ip,
                "sender_name": clean_sender_name(sender_name),
                "name": sanitize_filename(file.filename),
                "size": size,
                "sha256": digest.hexdigest(),
                "uploaded_at": datetime.now(timezone.utc).isoformat(),
            }
            store.commit(ip, temp_path, metadata)
            return {"ok": True, "file": metadata}
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise
        finally:
            temp_path.unlink(missing_ok=True)
            store.upload_lock.release()

    @app.get("/download")
    async def download(request: Request, ip: str | None = None):
        if not is_host(request):
            return host_only()
        if not ip:
            return JSONResponse(
                {"detail": "Missing ?ip= parameter: which client's file?"}, status_code=400
            )
        handle, meta = store.open_for_ip(ip)
        if handle is None:
            return JSONResponse(
                {"detail": f"No file from {ip}."}, status_code=404
            )
        size = os.fstat(handle.fileno()).st_size
        start, end, status_code = 0, size - 1, 200
        headers = {
            "Content-Disposition": content_disposition(meta["name"]),
            "Accept-Ranges": "bytes",
        }
        range_header = request.headers.get("range")
        if range_header:
            parsed = parse_range(range_header, size)
            if parsed is None:
                handle.close()
                return JSONResponse(
                    {"detail": "Range not satisfiable."},
                    status_code=416,
                    headers={"Content-Range": f"bytes */{size}"},
                )
            start, end = parsed
            status_code = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            handle.seek(start)
        length = max(end - start + 1, 0)
        headers["Content-Length"] = str(length)

        def stream():
            try:
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(CHUNK, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk
            finally:
                handle.close()

        return StreamingResponse(
            stream(), status_code=status_code, headers=headers,
            media_type="application/octet-stream",
        )

    @app.delete("/file")
    async def delete_file(request: Request, ip: str | None = None):
        if not is_host(request):
            return host_only()
        if not ip:
            return JSONResponse(
                {"detail": "Missing ?ip= parameter: which client's file?"}, status_code=400
            )
        return {"deleted": store.delete_for_ip(ip), "ip": ip}

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


app = create_app()


def lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"


def main() -> None:
    import uvicorn

    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    url = f"http://{lan_ip()}:{port}"
    print(f"\n  File collection is live:\n")
    print(f"    Clients (send a file) : {url}")
    print(f"    Host (download files) : http://127.0.0.1:{port}   <- open this page on THIS computer")
    print("  Each client IP gets its own slot; re-sending replaces that IP's file.\n")
    try:
        import qrcode

        qr = qrcode.QRCode(border=1)
        qr.add_data(url)
        qr.print_ascii(invert=True)
        print("  Clients: point a phone camera at the QR code to send a file.\n")
    except Exception:
        pass  # QR code is optional decoration
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()

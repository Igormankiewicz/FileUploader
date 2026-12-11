# LAN File Collection

Clients **send** files; the host **downloads** them. Each client device gets
its own slot keyed by its IP address — the host sees a list of IPs and can
download (or delete) the different file from each IP.

- **Client** (any phone/laptop/tablet on the LAN): open the printed address,
  optionally type your name in the name box (remembered on that device;
  if left blank, your IP is used instead), then drag & drop a file to send
  it. Sending again from the same device/IP replaces that IP's previous
  file. Clients cannot list, download, or delete anything — sending is all
  they can do (enforced by the server, 403).
- **Host** (the computer running the server): open `http://127.0.0.1:8000`
  in a browser on that machine to see the list of client IPs, each with its
  file's name/size/time/checksum (sender name shown prominently, else IP), and download or delete per IP — or click
  **Download all (.zip)** to grab every client's file in one ZIP archive.
  All files go flat into a single `files/` folder; if a filename repeats
  (e.g. two `main.py`), those copies are renamed after their sender —
  `JanKowalski.py`, `MarcelKowalski.py` — using the IP (`192_168_1_50.py`)
  when no name was typed. The host page has no upload form.

Note: a client's identity is its source IP as seen by the server. On a
normal home/office Wi-Fi every device has its own IP; if a device's IP
changes (DHCP), it simply gets a new slot.

## Run it

Double-click **`run.command`** (macOS), or in a terminal:

```bash
./run.sh
```

The terminal prints two addresses:

```
Clients (send a file) : http://192.168.x.x:8000
Host (download files) : http://127.0.0.1:8000
```

plus a QR code clients can scan to reach the send page. Keep the terminal
window open while sharing; close it (or Ctrl-C) to stop.

First run creates `.venv/` and installs dependencies (needs Python 3.10+).

## How it works

```
Client A (192.168.1.50) ──upload──▶ data/clients/192_168_1_50/file ──download──▶ Host dashboard
Client B (192.168.1.51) ──upload──▶ data/clients/192_168_1_51/file ──download──▶ (127.0.0.1 only)
```

Uploads stream to a temp file first and swap in atomically when complete,
so a cancelled/failed upload never corrupts that client's previous file.

| Endpoint | Who | What |
|---|---|---|
| `GET /` | both | Page adapted to the visitor's role |
| `GET /api/status` | both | Your role, your IP, and (clients) your own sent file |
| `POST /upload` | clients only | Send/replace your IP's file, with optional `sender_name` form field (403 for host) |
| `GET /api/files` | host only | List of `{ip, sender_name, name, size, sha256, uploaded_at}` |
| `GET /download?ip=<ip>` | host only | Download that IP's file (Range/resume supported) |
| `GET /download-all` | host only | One ZIP, all files flat in `files/`; duplicate filenames renamed `<Name>.<ext>` (or `<IP>.<ext>`) |
| `DELETE /file?ip=<ip>` | host only | Delete that IP's file |

## Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `PORT` | `8000` | Port to listen on |
| `HOST` | `0.0.0.0` | Interface to bind (LAN-wide) |
| `DATA_DIR` | `./data` | Where per-IP files are stored |
| `MAX_UPLOAD_BYTES` | `0` | Max upload size in bytes (`0` = unlimited) |

Example: `PORT=9000 MAX_UPLOAD_BYTES=1073741824 ./run.sh`

## Files

```
server.py          FastAPI app (roles, per-IP storage, endpoints above)
static/            Web page (index.html, app.js, style.css) — role-aware
data/clients/<ip>/ file + metadata.json per client IP (created at runtime, git-ignored)
tests/test_api.py  pytest suite (host/client roles, per-IP isolation)
```

## Tests

```bash
source .venv/bin/activate   # or run ./run.sh once to create it
pytest tests/
```

## Security note

Built for a trusted home/office LAN with plain HTTP. Anyone on the LAN can
send a file into their IP's slot (replacing their own previous file), and
only the host machine (loopback) can list/download/delete. Do not
port-forward it to the internet.

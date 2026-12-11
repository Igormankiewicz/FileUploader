import hashlib
import io
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from server import create_app  # noqa: E402

HOST_IP = "127.0.0.1"        # the host machine (loopback) — can only download
CLIENT_A = "192.168.1.50"    # a client device — can only send
CLIENT_B = "192.168.1.51"    # another client device


@pytest.fixture()
def env(tmp_path):
    app = create_app(data_dir=tmp_path / "data")
    return {
        "data": tmp_path / "data",
        "host": TestClient(app, client=(HOST_IP, 50000)),
        "a": TestClient(app, client=(CLIENT_A, 50000)),
        "b": TestClient(app, client=(CLIENT_B, 50000)),
        "c": TestClient(app, client=("192.168.1.52", 50000)),
    }


def upload(client, data: bytes, filename: str, sender_name=None):
    kwargs = {"files": {"file": (filename, io.BytesIO(data))}}
    if sender_name is not None:  # a plain form field, not a file
        kwargs["data"] = {"sender_name": sender_name}
    return client.post("/upload", **kwargs)


def test_roles(env):
    h = env["host"].get("/api/status").json()
    assert (h["role"], h["is_host"], h["can_upload"], h["can_download"]) == (
        "host", True, False, True)
    a = env["a"].get("/api/status").json()
    assert (a["role"], a["is_host"], a["can_upload"], a["can_download"]) == (
        "client", False, True, False)
    assert a["ip"] == CLIENT_A
    assert a["own_file"] is None
    # Host starts with an empty list; a client may not list at all.
    assert env["host"].get("/api/files").json() == {"files": []}
    assert env["a"].get("/api/files").status_code == 403


def test_host_cannot_upload(env):
    assert upload(env["host"], b"nope", "nope.txt").status_code == 403
    assert env["host"].get("/api/files").json() == {"files": []}


def test_each_client_ip_gets_its_own_file(env):
    payload_a = b"from A\x00" * 100
    payload_b = b"from B" * 100
    assert upload(env["a"], payload_a, "a.bin").status_code == 200
    assert upload(env["b"], payload_b, "b.bin").status_code == 200

    files = env["host"].get("/api/files").json()["files"]
    by_ip = {f["ip"]: f for f in files}
    assert set(by_ip) == {CLIENT_A, CLIENT_B}
    assert by_ip[CLIENT_A]["name"] == "a.bin"
    assert by_ip[CLIENT_A]["sha256"] == hashlib.sha256(payload_a).hexdigest()
    assert by_ip[CLIENT_B]["name"] == "b.bin"

    # Host downloads each IP's file by ?ip=
    assert env["host"].get("/download", params={"ip": CLIENT_A}).content == payload_a
    assert env["host"].get("/download", params={"ip": CLIENT_B}).content == payload_b


def test_client_reupload_replaces_only_own_slot(env):
    upload(env["a"], b"a-v1", "a.txt")
    upload(env["b"], b"b-v1", "b.txt")
    upload(env["a"], b"a-v2-longer", "a2.txt")

    by_ip = {f["ip"]: f for f in env["host"].get("/api/files").json()["files"]}
    assert by_ip[CLIENT_A]["name"] == "a2.txt"
    assert env["host"].get("/download", params={"ip": CLIENT_A}).content == b"a-v2-longer"
    assert env["host"].get("/download", params={"ip": CLIENT_B}).content == b"b-v1"

    # Clients only ever see their own slot, never each other's.
    assert env["a"].get("/api/status").json()["own_file"]["name"] == "a2.txt"
    assert env["b"].get("/api/status").json()["own_file"]["name"] == "b.txt"


def test_client_can_only_send(env):
    upload(env["a"], b"a-bytes", "a.txt")
    # No downloading (own or anyone's), no listing, no deleting.
    assert env["a"].get("/download", params={"ip": CLIENT_A}).status_code == 403
    assert env["a"].get("/download", params={"ip": CLIENT_B}).status_code == 403
    assert env["a"].get("/api/files").status_code == 403
    assert env["a"].delete("/file", params={"ip": CLIENT_A}).status_code == 403
    # ...and the file is still there for the host.
    assert env["host"].get("/download", params={"ip": CLIENT_A}).content == b"a-bytes"


def test_host_delete_one_ip(env):
    upload(env["a"], b"a", "a.txt")
    upload(env["b"], b"b", "b.txt")
    r = env["host"].delete("/file", params={"ip": CLIENT_B})
    assert r.json() == {"deleted": True, "ip": CLIENT_B}
    assert env["host"].get("/download", params={"ip": CLIENT_B}).status_code == 404
    assert env["host"].get("/download", params={"ip": CLIENT_A}).status_code == 200
    assert [f["ip"] for f in env["host"].get("/api/files").json()["files"]] == [CLIENT_A]


def test_download_needs_ip_and_existing_file(env):
    assert env["host"].get("/download").status_code == 400
    assert env["host"].get("/download", params={"ip": CLIENT_A}).status_code == 404
    assert env["host"].delete("/file").status_code == 400


def test_unicode_filename_and_range(env):
    upload(env["a"], b"0123456789", "rapport — ünïcode.pdf")
    assert env["a"].get("/api/status").json()["own_file"]["name"] == "rapport — ünïcode.pdf"
    r = env["host"].get("/download", params={"ip": CLIENT_A})
    assert "filename*=UTF-8''" in r.headers["content-disposition"]
    r = env["host"].get(
        "/download", params={"ip": CLIENT_A}, headers={"Range": "bytes=2-5"})
    assert r.status_code == 206
    assert r.content == b"2345"
    assert r.headers["content-range"] == "bytes 2-5/10"


def test_empty_file_and_no_temp_leftovers(env, tmp_path):
    assert upload(env["a"], b"", "empty.txt").status_code == 200
    assert env["host"].get("/download", params={"ip": CLIENT_A}).content == b""
    leftovers = [p.name for p in (tmp_path / "data").iterdir()]
    assert leftovers == ["clients"]  # upload temp files always cleaned up


def test_max_bytes(tmp_path):
    app = create_app(data_dir=tmp_path / "d", max_bytes=10)
    client = TestClient(app, client=(CLIENT_A, 50000))
    host = TestClient(app, client=(HOST_IP, 50000))
    assert upload(client, b"this is way more than ten bytes", "big.bin").status_code == 413
    assert host.get("/api/files").json() == {"files": []}  # nothing half-saved


def download_all(env) -> dict[str, bytes]:
    r = env["host"].get("/download-all")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/zip"
    assert "files-" in r.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        assert "files/" in zf.namelist()  # explicit singular root folder
        return {
            name: zf.read(name) for name in zf.namelist() if not name.endswith("/")
        }


def test_download_all_zip_flat(env):
    # Unique filenames land flat in one folder, names unchanged.
    upload(env["a"], b"aaa", "a.txt")
    upload(env["b"], b"bbb", "b.txt")
    assert download_all(env) == {
        "files/a.txt": b"aaa",
        "files/b.txt": b"bbb",
    }


def test_download_all_duplicate_names_use_typed_name(env):
    # Two main.py files -> renamed after each sender's typed name.
    upload(env["a"], b"jan code", "main.py", sender_name="Jan Kowalski")
    upload(env["b"], b"marcel code", "main.py", sender_name="Marcel Kowalski")
    assert download_all(env) == {
        "files/JanKowalski.py": b"jan code",
        "files/MarcelKowalski.py": b"marcel code",
    }


def test_download_all_duplicate_names_fall_back_to_ip(env):
    upload(env["a"], b"a code", "main.py")                      # no name field
    upload(env["b"], b"b code", "main.py", sender_name="   ")  # blank name
    assert download_all(env) == {
        "files/192_168_1_50.py": b"a code",
        "files/192_168_1_51.py": b"b code",
    }


def test_download_all_same_typed_name_disambiguated_by_ip(env):
    upload(env["a"], b"first jan", "main.py", sender_name="Jan Kowalski")
    upload(env["b"], b"second jan", "main.py", sender_name="Jan Kowalski")
    assert download_all(env) == {
        "files/JanKowalski.py": b"first jan",
        "files/JanKowalski-192_168_1_51.py": b"second jan",
    }


def test_download_all_rename_avoids_existing_unique_name(env):
    upload(env["a"], b"original", "JanKowalski.py")  # unique: keeps its name
    upload(env["b"], b"b code", "main.py", sender_name="Jan Kowalski")
    upload(env["c"], b"c code", "main.py", sender_name="Marcel Kowalski")
    assert download_all(env) == {
        "files/JanKowalski.py": b"original",
        "files/JanKowalski-192_168_1_51.py": b"b code",
        "files/MarcelKowalski.py": b"c code",
    }


def test_sender_name_stored_per_ip(env):
    r = upload(env["a"], b"x", "x.txt", sender_name="  Jan   Kowalski\n")
    assert r.status_code == 200
    assert env["a"].get("/api/status").json()["own_file"]["sender_name"] == "Jan Kowalski"
    upload(env["b"], b"y", "y.txt")
    assert env["b"].get("/api/status").json()["own_file"]["sender_name"] == ""
    by_ip = {f["ip"]: f for f in env["host"].get("/api/files").json()["files"]}
    assert by_ip[CLIENT_A]["sender_name"] == "Jan Kowalski"


def test_legacy_metadata_without_sender_name(env):
    # Files sent before the name feature have no sender_name key; the API
    # must still return the field (empty) so the host page can fall back to IP.
    import json

    upload(env["a"], b"x", "x.txt", sender_name="Jan Kowalski")
    meta_path = env["data"] / "clients" / "192_168_1_50" / "metadata.json"
    meta = json.loads(meta_path.read_text())
    del meta["sender_name"]
    meta_path.write_text(json.dumps(meta))
    entry = env["host"].get("/api/files").json()["files"][0]
    assert entry["sender_name"] == ""


def test_download_all_is_host_only_and_404_when_empty(env):
    assert env["host"].get("/download-all").status_code == 404  # nothing sent yet
    upload(env["a"], b"x", "x.txt")
    assert env["a"].get("/download-all").status_code == 403
    assert env["b"].get("/download-all").status_code == 403
    # After host deletes the only file, batch download is 404 again.
    env["host"].delete("/file", params={"ip": CLIENT_A})
    assert env["host"].get("/download-all").status_code == 404


def test_index_page(env):
    r = env["host"].get("/")
    assert r.status_code == 200
    assert "File Collection" in r.text
    assert "download-all-btn" in r.text
    assert "name-input" in r.text

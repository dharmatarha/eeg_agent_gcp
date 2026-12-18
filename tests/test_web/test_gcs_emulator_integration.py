from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
import threading
import urllib.parse
import zipfile

from google.cloud import storage
import pytest

from src.web.gcs_data import list_gcs_data_tree
from src.web.storage import GcsArtifactStore, reset_gcs_client_cache
from vm_daemon.staging import stage_in_dataset, stage_out_run


class _InMemoryGcsState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.objects: dict[tuple[str, str], dict] = {}


def _make_handler(state: _InMemoryGcsState):
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send_json(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            parts = parsed.path.strip("/").split("/")
            # List objects: /storage/v1/b/<bucket>/o
            if len(parts) == 5 and parts[:3] == ["storage", "v1", "b"] and parts[4] == "o":
                bucket = urllib.parse.unquote(parts[3])
                prefix = (qs.get("prefix") or [""])[0]
                delimiter = (qs.get("delimiter") or [None])[0]
                items = []
                prefixes = set()
                with state.lock:
                    for (b, name), obj in sorted(state.objects.items()):
                        if b != bucket or not name.startswith(prefix):
                            continue
                        rest = name[len(prefix) :]
                        if delimiter and delimiter in rest:
                            prefixes.add(prefix + rest.split(delimiter, 1)[0] + delimiter)
                            continue
                        items.append(
                            {
                                "kind": "storage#object",
                                "name": name,
                                "bucket": bucket,
                                "size": str(len(obj["data"])),
                                "contentType": obj["content_type"],
                                "generation": "1",
                            }
                        )
                payload = {"kind": "storage#objects", "items": items}
                if prefixes:
                    payload["prefixes"] = sorted(prefixes)
                self._send_json(200, payload)
                return

            # Get object metadata or media: /storage/v1/b/<bucket>/o/<obj>
            if len(parts) == 6 and parts[:3] == ["storage", "v1", "b"] and parts[4] == "o":
                bucket = urllib.parse.unquote(parts[3])
                obj_name = urllib.parse.unquote(parts[5])
                with state.lock:
                    obj = state.objects.get((bucket, obj_name))
                if obj is None:
                    self._send_json(404, {"error": {"code": 404, "message": "Not Found"}})
                    return
                if (qs.get("alt") or [""])[0] == "media" or parsed.path.startswith("/download/"):
                    data = obj["data"]
                    self.send_response(200)
                    self.send_header("Content-Type", obj["content_type"])
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                else:
                    self._send_json(
                        200,
                        {
                            "kind": "storage#object",
                            "name": obj_name,
                            "bucket": bucket,
                            "size": str(len(obj["data"])),
                            "contentType": obj["content_type"],
                            "generation": "1",
                        },
                    )
                return

            # Download endpoint alias: /download/storage/v1/b/<bucket>/o/<obj>
            if len(parts) == 7 and parts[:4] == ["download", "storage", "v1", "b"] and parts[5] == "o":
                bucket = urllib.parse.unquote(parts[4])
                obj_name = urllib.parse.unquote(parts[6])
                with state.lock:
                    obj = state.objects.get((bucket, obj_name))
                if obj is None:
                    self._send_json(404, {"error": {"code": 404, "message": "Not Found"}})
                    return
                data = obj["data"]
                self.send_response(200)
                self.send_header("Content-Type", obj["content_type"])
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            self._send_json(404, {"error": {"code": 404, "message": f"Unhandled GET {parsed.path}"}})

        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            parts = parsed.path.strip("/").split("/")
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length) if length > 0 else b""

            # /upload/storage/v1/b/<bucket>/o
            if len(parts) == 6 and parts[:4] == ["upload", "storage", "v1", "b"] and parts[5] == "o":
                bucket = urllib.parse.unquote(parts[4])
                upload_type = (qs.get("uploadType") or ["media"])[0]
                ctype = self.headers.get("Content-Type", "")
                obj_name = (qs.get("name") or [""])[0]
                obj_ctype = ctype or "application/octet-stream"
                payload_bytes = body

                if upload_type == "multipart" and "boundary=" in ctype:
                    boundary = ctype.split("boundary=", 1)[1].strip().strip('"').encode("ascii")
                    raw_parts = body.split(b"--" + boundary)
                    # part[1] = JSON metadata, part[2] = file payload
                    if len(raw_parts) >= 3:
                        meta_hdr, _, meta_body = raw_parts[1].partition(b"\r\n\r\n")
                        _ = meta_hdr
                        meta = json.loads(meta_body.rstrip(b"\r\n").decode("utf-8"))
                        obj_name = meta.get("name") or obj_name
                        file_hdr, _, file_body = raw_parts[2].partition(b"\r\n\r\n")
                        payload_bytes = file_body[:-2] if file_body.endswith(b"\r\n") else file_body
                        for line in file_hdr.decode("latin1").splitlines():
                            if line.lower().startswith("content-type:"):
                                obj_ctype = line.split(":", 1)[1].strip()
                                break
                if not obj_name:
                    self._send_json(400, {"error": {"code": 400, "message": "Missing object name"}})
                    return

                with state.lock:
                    state.objects[(bucket, obj_name)] = {
                        "data": payload_bytes,
                        "content_type": obj_ctype,
                    }
                self._send_json(
                    200,
                    {
                        "kind": "storage#object",
                        "name": obj_name,
                        "bucket": bucket,
                        "size": str(len(payload_bytes)),
                        "contentType": obj_ctype,
                        "generation": "1",
                    },
                )
                return

            self._send_json(404, {"error": {"code": 404, "message": f"Unhandled POST {parsed.path}"}})

        def do_DELETE(self):
            parsed = urllib.parse.urlparse(self.path)
            parts = parsed.path.strip("/").split("/")
            if len(parts) == 6 and parts[:3] == ["storage", "v1", "b"] and parts[4] == "o":
                bucket = urllib.parse.unquote(parts[3])
                obj_name = urllib.parse.unquote(parts[5])
                with state.lock:
                    existed = state.objects.pop((bucket, obj_name), None) is not None
                if not existed:
                    self._send_json(404, {"error": {"code": 404, "message": "Not Found"}})
                    return
                self.send_response(204)
                self.end_headers()
                return
            self._send_json(404, {"error": {"code": 404, "message": "Not Found"}})

    return _Handler


@pytest.fixture
def gcs_emulator(monkeypatch):
    state = _InMemoryGcsState()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    monkeypatch.setenv("STORAGE_EMULATOR_HOST", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    reset_gcs_client_cache()
    try:
        client = storage.Client()
        yield client, state
    finally:
        reset_gcs_client_cache()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_gcs_artifact_store_tree_and_vm_staging_over_http(gcs_emulator, tmp_path):
    client, _state = gcs_emulator
    bucket_name = "test-eeg-bucket"
    bucket = client.bucket(bucket_name)

    # 1. Exercise GcsArtifactStore CRUD over real HTTP
    store = GcsArtifactStore(bucket_name=bucket_name, prefix="output", client=client)
    uri = store.write_text("run_emu_1", "final_report.md", "# Report\nOK")
    assert uri == "gs://test-eeg-bucket/output/run_emu_1/final_report.md"
    assert store.read_text("run_emu_1", "final_report.md") == "# Report\nOK"

    png_bytes = b"\x89PNG\r\n\x1a\nfake"
    store.write_bytes("run_emu_1", "plot_1.png", png_bytes, content_type="image/png")
    assert store.read_bytes("run_emu_1", "plot_1.png") == png_bytes
    assert store.exists("run_emu_1", "plot_1.png") is True
    assert store.exists("run_emu_1", "missing.png") is False
    assert store.list_files("run_emu_1") == ["final_report.md", "plot_1.png"]

    with pytest.raises(FileNotFoundError):
        store.read_text("run_emu_1", "missing.txt")

    assert store.delete_run_artifacts("run_emu_1") == 2
    assert store.list_files("run_emu_1") == []

    # 2. Exercise list_gcs_data_tree over HTTP
    bucket.blob("datasets/ds_emu/sub-001/eeg/sub-001_eeg.fif").upload_from_string(b"FIFDATA")
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("sub-001/eeg/sub-001_task-rest_eeg.vhdr", "Common Infos\n")
    bucket.blob("datasets/bids_bundle.zip").upload_from_string(zip_buf.getvalue())

    tree = list_gcs_data_tree(bucket_name, prefix="datasets", client=client)
    names = {node["name"] for node in tree}
    assert {"ds_emu", "bids_bundle.zip"} <= names

    # 3. Exercise vm_daemon stage_in_dataset and stage_out_run over HTTP
    scratch_root = tmp_path / "scratch"
    stage_in_res = stage_in_dataset(
        scratch_root=str(scratch_root),
        run_id="run_stage_http",
        dataset_rel_path="bids_bundle.zip",
        gcs_data_bucket=bucket_name,
        gcs_data_prefix="datasets",
        extract_archive=True,
        sandbox_uid=os.getuid(),
        sandbox_gid=os.getgid(),
        storage_client=client,
    )
    assert stage_in_res["container_data_path"] == "/mnt/data/bids_bundle"
    assert os.path.isfile(scratch_root / "data" / "bids_bundle" / "sub-001" / "eeg" / "sub-001_task-rest_eeg.vhdr")

    out_dir = scratch_root / "output" / "run_stage_http"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "plot_1.png").write_bytes(png_bytes)

    stage_out_res = stage_out_run(
        scratch_root=str(scratch_root),
        run_id="run_stage_http",
        gcs_output_bucket=bucket_name,
        gcs_output_prefix="output",
        upload_outputs=True,
        cleanup_scratch=True,
        cleanup_data=True,
        storage_client=client,
    )
    assert stage_out_res["uploaded_files"] == ["plot_1.png"]
    assert stage_out_res["cleaned_output"] is True
    assert stage_out_res["cleaned_data"] is True
    assert not os.path.exists(out_dir)
    assert not any((scratch_root / "data").iterdir())
    assert store.read_bytes("run_stage_http", "plot_1.png") == png_bytes


def test_backend_entrypoint_downloads_chroma_from_gcs_emulator(gcs_emulator, tmp_path):
    import subprocess
    import sys

    client, _state = gcs_emulator
    bucket = client.bucket("test-eeg-bucket")
    bucket.blob("rag/chroma_data/chroma.sqlite3").upload_from_string(b"SQLite format 3\x00gcs")
    bucket.blob("rag/chroma_data/hnsw/index.bin").upload_from_string(b"HNSW-INDEX-BYTES")

    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    entrypoint = os.path.join(repo_root, "docker", "entrypoint.backend.sh")
    chroma_out = tmp_path / "chroma_out"
    env = {
        **os.environ,
        "PYTHON_BIN": sys.executable,
        "CHROMA_DATA_DIR": str(chroma_out),
        "CHROMA_GCS_URI": "gs://test-eeg-bucket/rag/chroma_data",
    }
    proc = subprocess.run(
        [entrypoint, sys.executable, "-c", "print('BOOTSTRAPPED')"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "BOOTSTRAPPED" in proc.stdout
    assert (chroma_out / "chroma.sqlite3").read_bytes() == b"SQLite format 3\x00gcs"
    assert (chroma_out / "hnsw" / "index.bin").read_bytes() == b"HNSW-INDEX-BYTES"
    assert (chroma_out / ".chroma_ready").is_file()

    # Second run skips re-download because chroma.sqlite3 already exists
    proc2 = subprocess.run(
        [entrypoint, sys.executable, "-c", "print('SECOND_BOOT')"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc2.returncode == 0, proc2.stderr
    assert "Downloading" not in proc2.stderr
    assert "SECOND_BOOT" in proc2.stdout

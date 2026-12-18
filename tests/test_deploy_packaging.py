import os
import subprocess
import yaml

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def test_shell_scripts_syntax_valid():
    scripts = [
        os.path.join(PROJECT_ROOT, "docker", "entrypoint.backend.sh"),
        os.path.join(PROJECT_ROOT, "deploy", "render_and_deploy.sh"),
        os.path.join(PROJECT_ROOT, "vm_daemon", "deploy", "bootstrap_vm_host.sh"),
    ]
    for script in scripts:
        proc = subprocess.run(["bash", "-n", script], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"bash -n failed for {script}: {proc.stderr}"


def test_cloudbuild_yaml_valid():
    cb_path = os.path.join(PROJECT_ROOT, "deploy", "cloudbuild.yaml")
    with open(cb_path, "r", encoding="utf-8") as f:
        doc = yaml.safe_load(f)
    step_ids = [s["id"] for s in doc["steps"]]
    assert step_ids == ["build-ingress", "build-frontend", "build-backend", "build-sandbox"]
    assert all(s.get("waitFor") == ["-"] for s in doc["steps"])
    assert len(doc["images"]) == 4


def test_nginx_conf_has_iap_websocket_and_healthz():
    nginx_path = os.path.join(PROJECT_ROOT, "docker", "ingress", "nginx.conf")
    with open(nginx_path, "r", encoding="utf-8") as f:
        conf = f.read()
    assert "listen 8080;" in conf
    assert "location = /healthz" in conf
    assert "location /api/" in conf
    assert "proxy_pass http://127.0.0.1:8000;" in conf
    assert "proxy_pass http://127.0.0.1:3000;" in conf
    assert "map $http_x_forwarded_proto $forwarded_proto" in conf
    assert "proxy_set_header X-Forwarded-Proto $forwarded_proto;" in conf
    assert "proxy_set_header X-Goog-Authenticated-User-Email" in conf
    assert "proxy_set_header X-Goog-Authenticated-User-Id" in conf
    assert "proxy_set_header Upgrade $http_upgrade;" in conf
    assert "gzip off;" in conf


def test_render_and_deploy_dry_run_and_missing_env(tmp_path):
    script = os.path.join(PROJECT_ROOT, "deploy", "render_and_deploy.sh")

    # Missing env vars fails clearly
    clean_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    fail_proc = subprocess.run(
        [script, "--dry-run"],
        cwd=PROJECT_ROOT,
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert fail_proc.returncode != 0
    assert "Missing required environment variables" in fail_proc.stderr

    out_yaml = tmp_path / "service.rendered.yaml"
    render_env = {
        **clean_env,
        "SERVICE_NAME": "eeg-agent-test",
        "IMAGE_TAG": "v1.2.3",
        "PROJECT_ID": "test-proj",
        "REGION": "europe-west4",
        "ZONE": "europe-west4-a",
        "SQL_CONN_NAME": "test-proj:europe-west4:eeg-pg",
        "VPC_NAME": "eeg-vpc",
        "CLOUDRUN_SUBNET": "eeg-subnet",
        "CONTROL_PLANE_EMAIL": "cp@test-proj.iam.gserviceaccount.com",
        "BUCKET_NAME": "test-proj-bucket",
        "AR_REPO": "eeg-repo",
        "VM_NAME": "eeg-vm",
        "VM_PRIVATE_IP": "10.10.2.2",
        "DEV_USER_EMAIL": "researcher@example.org",
    }
    ok_proc = subprocess.run(
        [script, "--dry-run", "--output", str(out_yaml)],
        cwd=PROJECT_ROOT,
        env=render_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_proc.returncode == 0, ok_proc.stderr
    rendered = yaml.safe_load(out_yaml.read_text(encoding="utf-8"))
    assert rendered["kind"] == "Service"
    assert rendered["metadata"]["name"] == "eeg-agent-test"
    containers = {c["name"]: c for c in rendered["spec"]["template"]["spec"]["containers"]}
    assert set(containers.keys()) == {"ingress", "frontend", "backend"}
    assert containers["ingress"]["dependsOn"] == ["frontend", "backend"]
    assert containers["backend"]["startupProbe"]["httpGet"]["path"] == "/healthz"
    assert containers["backend"]["startupProbe"]["failureThreshold"] == 36
    backend_env = {e["name"]: e for e in containers["backend"]["env"]}
    assert backend_env["CHROMA_GCS_URI"]["value"].startswith("gs://")


def test_backend_entrypoint_copies_chroma_dir_and_execs(tmp_path):
    src_chroma = tmp_path / "baked_chroma"
    dst_chroma = tmp_path / "tmp_chroma"
    src_chroma.mkdir()
    (src_chroma / "chroma.sqlite3").write_bytes(b"SQLite format 3\x00test")
    (src_chroma / "nested.bin").write_bytes(b"abc")

    entrypoint = os.path.join(PROJECT_ROOT, "docker", "entrypoint.backend.sh")
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "CHROMA_SOURCE_DIR": str(src_chroma),
        "CHROMA_DATA_DIR": str(dst_chroma),
    }
    proc = subprocess.run(
        [entrypoint, "python3", "-c", "import os; print(os.environ['CHROMA_DATA_DIR'])"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert str(dst_chroma) in proc.stdout
    assert (dst_chroma / "chroma.sqlite3").read_bytes() == b"SQLite format 3\x00test"
    assert (dst_chroma / "nested.bin").read_bytes() == b"abc"

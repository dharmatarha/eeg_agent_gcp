# Development Infrastructure Setup Guide (GCP)

This guide walks step-by-step through provisioning an isolated **development environment** for **EEG-ADK (`eeg_agent_gcp`)** on Google Cloud Platform (GCP), implementing the architecture defined in [Cloud Architecture on GCP](cloud_architecture_gcp.md).

It is designed around **low idle cost** and **strict security isolation**:
* The Compute Engine sandbox VM has **no public IP**, holds **zero LLM API keys**, blocks the GCE Metadata Server from inside Docker (`169.254.169.254`), and stays powered down (`$0` compute spend) whenever not running an analysis.
* Cloud Run runs as a single same-origin multi-container service behind **Direct Cloud IAP** with **Direct VPC Egress (`private-ranges-only`)**, eliminating both a Global HTTPS Load Balancer and a Cloud NAT gateway during development.

---

## Prerequisites & Local Tooling

Install and authenticate the following tools on your development workstation:
1. **Google Cloud CLI (`gcloud`):** Authenticated to a billing-enabled GCP **dev project** (avoid deploying dev resources into a shared production project).
   ```bash
   gcloud auth login
   gcloud auth application-default login
   ```
2. **Cloud SQL Auth Proxy (`cloud-sql-proxy`):** Required for hybrid local development against Cloud SQL PostgreSQL.
3. **Python 3.10+** and **Node.js 20+** (for running the backend and Next.js frontend locally).
4. **Docker** (optional locally; you can build images remotely via **Cloud Build**).
5. **Owner / Project Admin IAM permissions** (or equivalent VPC, IAM, Secret Manager, Cloud Run, Cloud SQL, Compute, and Storage admin roles) to bootstrap the dev project once.

---

## Shared Shell Environment Variables

Export these variables once in your terminal session. Every command below uses these exact names for consistency. Replace `your-gcp-dev-project-id` and `researcher@example.org` with your values:

```bash
export PROJECT_ID="your-gcp-dev-project-id"
export PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
export REGION="europe-west4"                # Any region supporting Cloud Run Direct IAP + highmem VMs (e.g. us-central1)
export ZONE="${REGION}-a"

export VPC_NAME="eeg-agent-dev-vpc"
export CLOUDRUN_SUBNET="eeg-cloudrun-egress-subnet"
export CLOUDRUN_SUBNET_CIDR="10.10.1.0/24"
export VM_SUBNET="eeg-sandbox-vm-subnet"
export VM_SUBNET_CIDR="10.10.2.0/28"

export DATA_BUCKET_NAME="${PROJECT_ID}-eeg-data-dev"
export OUTPUT_BUCKET_NAME="${PROJECT_ID}-eeg-output-dev"
export BUCKET_NAME="${DATA_BUCKET_NAME}"    # Backward-compatible alias for single-bucket examples
export AR_REPO="eeg-agent"
export SQL_INSTANCE="eeg-agent-dev-pg"
export VM_NAME="eeg-sandbox-dev"
export SERVICE_NAME="eeg-agent-dev"

export CONTROL_PLANE_SA="eeg-control-plane-sa"
export SANDBOX_VM_SA="eeg-sandbox-vm-sa"
export CONTROL_PLANE_EMAIL="${CONTROL_PLANE_SA}@${PROJECT_ID}.iam.gserviceaccount.com"
export SANDBOX_VM_EMAIL="${SANDBOX_VM_SA}@${PROJECT_ID}.iam.gserviceaccount.com"

# Dev researcher email(s) granted Direct IAP access
export DEV_USER_EMAIL="researcher@example.org"

gcloud config set project "${PROJECT_ID}"
gcloud config set compute/region "${REGION}"
gcloud config set compute/zone "${ZONE}"
```

> **Region Co-Location:** Keep Cloud Run, Cloud SQL, Compute Engine, Artifact Registry, and the GCS bucket in the exact same region (`${REGION}`) so inter-service network transfers stay free and low-latency.

---

## Step 1: Enable Required GCP APIs

```bash
gcloud services enable \
  run.googleapis.com \
  compute.googleapis.com \
  sqladmin.googleapis.com \
  storage.googleapis.com \
  artifactregistry.googleapis.com \
  secretmanager.googleapis.com \
  iam.googleapis.com \
  iamcredentials.googleapis.com \
  iap.googleapis.com \
  cloudbuild.googleapis.com
```

---

## Step 2: Private VPC, Subnets & Firewall Rules (Zero Cloud NAT)

Create a custom-mode VPC with two subnets: one for Cloud Run **Direct VPC Egress** and one for the **private Compute Engine sandbox VM**.

```bash
# 1. Custom VPC
gcloud compute networks create "${VPC_NAME}" \
  --subnet-mode=custom

# 2. Cloud Run Direct VPC Egress subnet (requires /26 or larger; /24 leaves headroom)
gcloud compute networks subnets create "${CLOUDRUN_SUBNET}" \
  --network="${VPC_NAME}" \
  --region="${REGION}" \
  --range="${CLOUDRUN_SUBNET_CIDR}"

# 3. Private Sandbox VM subnet with Private Google Access enabled (no Cloud NAT needed)
gcloud compute networks subnets create "${VM_SUBNET}" \
  --network="${VPC_NAME}" \
  --region="${REGION}" \
  --range="${VM_SUBNET_CIDR}" \
  --enable-private-ip-google-access
```

> **Why Zero Cloud NAT Works:** Keep the VPC's default `0.0.0.0/0 -> default-internet-gateway` route intact. Because the Sandbox VM has **no external IP** and `eeg-sandbox-vm-subnet` has **Private Google Access** enabled, Google routes the VM's Artifact Registry pulls, Secret Manager reads, and GCS transfers over Google's private backbone (`private.googleapis.com`), while public internet egress from the VM remains impossible. Meanwhile, Cloud Run uses `--vpc-egress=private-ranges-only`, so LLM/web-search requests exit via Google's managed Cloud Run network rather than the VPC.

Create least-privilege firewall rules targeting only the sandbox VM network tag (`eeg-sandbox-vm`):

```bash
# Allow Cloud Run Direct VPC Egress subnet to reach Jupyter (:8888) and VM Control Daemon (:8890)
gcloud compute firewall-rules create "allow-cloudrun-to-eeg-sandbox" \
  --network="${VPC_NAME}" \
  --direction=INGRESS \
  --action=ALLOW \
  --rules=tcp:8888,tcp:8890 \
  --source-ranges="${CLOUDRUN_SUBNET_CIDR}" \
  --target-tags="eeg-sandbox-vm"

# Allow IAP-for-TCP SSH (:22) from Google IAP range for dev maintenance without a public IP
gcloud compute firewall-rules create "allow-iap-ssh-to-eeg-sandbox" \
  --network="${VPC_NAME}" \
  --direction=INGRESS \
  --action=ALLOW \
  --rules=tcp:22 \
  --source-ranges="35.235.240.0/20" \
  --target-tags="eeg-sandbox-vm"
```

---

## Step 3: Artifact Registry & Least-Privilege IAM Service Accounts

### 3.1 Artifact Registry Docker Repository

```bash
gcloud artifacts repositories create "${AR_REPO}" \
  --repository-format=docker \
  --location="${REGION}" \
  --description="EEG-ADK Cloud Run and Sandbox container images"
```

### 3.2 Dedicated Service Accounts & Custom VM Starter Role

Create separate identities for the **Control Plane (Cloud Run)** and the **Compute Sandbox (VM)** so untrusted LLM-generated Python code cannot inherit LLM secrets, Cloud SQL access, or IAM token-signing rights.

```bash
# Create service accounts
gcloud iam service-accounts create "${CONTROL_PLANE_SA}" \
  --display-name="EEG-ADK Control Plane (Cloud Run)"

gcloud iam service-accounts create "${SANDBOX_VM_SA}" \
  --display-name="EEG-ADK Sandbox Compute VM"

# Minimal custom role allowing Cloud Run to wake/inspect the sandbox VM (not delete or SSH into it)
gcloud iam roles create eegSandboxStarter \
  --project="${PROJECT_ID}" \
  --title="EEG Sandbox VM Starter" \
  --description="Least-privilege Compute permissions to inspect and start the sandbox VM" \
  --permissions="compute.instances.get,compute.instances.start,compute.zoneOperations.get" \
  --stage=GA
```

Bind project and self-signing permissions for `eeg-control-plane-sa`:

```bash
# Cloud SQL client (for Unix socket Auth Proxy)
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${CONTROL_PLANE_EMAIL}" \
  --role="roles/cloudsql.client"

# VM inspect & start capability
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${CONTROL_PLANE_EMAIL}" \
  --role="projects/${PROJECT_ID}/roles/eegSandboxStarter"

# Keyless V4 Signed URL signing via IAM signBlob on itself
gcloud iam service-accounts add-iam-policy-binding "${CONTROL_PLANE_EMAIL}" \
  --member="serviceAccount:${CONTROL_PLANE_EMAIL}" \
  --role="roles/iam.serviceAccountTokenCreator"

# Optional: grant Vertex AI inference access if using LLM_PROVIDER=vertexai / EMBEDDING_PROVIDER=vertexai (ADC)
# gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
#   --member="serviceAccount:${CONTROL_PLANE_EMAIL}" \
#   --role="roles/aiplatform.user"
```

Bind Artifact Registry and logging permissions for `eeg-sandbox-vm-sa` (bucket and secret bindings are added in Steps 4–5):

```bash
gcloud artifacts repositories add-iam-policy-binding "${AR_REPO}" \
  --location="${REGION}" \
  --member="serviceAccount:${SANDBOX_VM_EMAIL}" \
  --role="roles/artifactregistry.reader"

gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${SANDBOX_VM_EMAIL}" \
  --role="roles/logging.logWriter"
```

---

## Step 4: Cloud Storage Buckets (Dual-Bucket Isolation), CORS & Lifecycle Rules

Create separate regional buckets for **raw datasets + RAG** (`DATA_BUCKET_NAME`) and **run outputs** (`OUTPUT_BUCKET_NAME`) so the Sandbox VM identity holds **strictly read-only** access (`roles/storage.objectViewer`) to raw recordings and the RAG archive, with **Soft Delete** protecting against accidental deletion:

```bash
gcloud storage buckets create "gs://${DATA_BUCKET_NAME}" \
  --location="${REGION}" \
  --uniform-bucket-level-access \
  --public-access-prevention \
  --soft-delete-duration=14d

gcloud storage buckets create "gs://${OUTPUT_BUCKET_NAME}" \
  --location="${REGION}" \
  --uniform-bucket-level-access \
  --public-access-prevention \
  --soft-delete-duration=7d
```

Grant least-privilege bucket IAM bindings (avoid project-wide bucket permissions):

```bash
# Control Plane reads/writes both buckets
gcloud storage buckets add-iam-policy-binding "gs://${DATA_BUCKET_NAME}" \
  --member="serviceAccount:${CONTROL_PLANE_EMAIL}" \
  --role="roles/storage.objectUser"
gcloud storage buckets add-iam-policy-binding "gs://${OUTPUT_BUCKET_NAME}" \
  --member="serviceAccount:${CONTROL_PLANE_EMAIL}" \
  --role="roles/storage.objectUser"

# Sandbox VM is STRICTLY READ-ONLY on raw datasets & RAG archive, write-capable on outputs
gcloud storage buckets add-iam-policy-binding "gs://${DATA_BUCKET_NAME}" \
  --member="serviceAccount:${SANDBOX_VM_EMAIL}" \
  --role="roles/storage.objectViewer"
gcloud storage buckets add-iam-policy-binding "gs://${OUTPUT_BUCKET_NAME}" \
  --member="serviceAccount:${SANDBOX_VM_EMAIL}" \
  --role="roles/storage.objectUser"
```

Configure **CORS** (for direct browser V4 Signed URL / Resumable uploads including `x-goog-content-length-range`) and a **lifecycle rule** (to clean up abandoned multipart/resumable uploads):

```bash
cat <<'EOF' > /tmp/eeg-gcs-cors.json
[
  {
    "origin": [
      "http://localhost:3000",
      "https://*.run.app"
    ],
    "method": ["PUT", "POST", "GET", "HEAD", "OPTIONS"],
    "responseHeader": [
      "Content-Type",
      "Content-Length",
      "Content-Range",
      "ETag",
      "Location",
      "Range",
      "x-goog-resumable",
      "x-goog-content-length-range"
    ],
    "maxAgeSeconds": 3600
  }
]
EOF

cat <<'EOF' > /tmp/eeg-gcs-lifecycle.json
{
  "rule": [
    {
      "action": {"type": "AbortIncompleteMultipartUpload"},
      "condition": {"age": 7}
    }
  ]
}
EOF

gcloud storage buckets update "gs://${DATA_BUCKET_NAME}" \
  --cors-file=/tmp/eeg-gcs-cors.json \
  --lifecycle-file=/tmp/eeg-gcs-lifecycle.json
```

> **Production CORS Tightening:** Once your Cloud Run URL is known (`https://eeg-agent-dev-<hash>-<region>.a.run.app`), replace the wildcard `"https://*.run.app"` origin with your exact Cloud Run URL and remove `"http://localhost:3000"` in staging/production buckets.

Expected GCS folder prefixes:
* `gs://${DATA_BUCKET_NAME}/datasets/` — Uploaded EEG files & BIDS datasets (read-only mount to Cloud Run `/workspace/data` via GCS FUSE with `implicit-dirs`; staged into `/scratch/data` on the VM).
* `gs://${DATA_BUCKET_NAME}/rag/chroma_data.tar.gz` — Single-archive RAG snapshot produced via `python3 scripts/package_rag_archive.py --gcs-uri gs://${DATA_BUCKET_NAME}/rag/chroma_data.tar.gz` for ~2s Cloud Run cold starts (with `rag/chroma_data/` prefix supported as fallback).
* `gs://${OUTPUT_BUCKET_NAME}/output/{run_id}/` — `final_report.md`, `analysis_pipeline.py`, `run_memory.json`, `plot_*.png`, and staged intermediates.

---

## Step 5: Secret Manager Setup (Strict Trust-Tier Separation)

Create secrets and bind `roles/secretmanager.secretAccessor` per secret—**never** grant project-wide Secret Manager access to the Sandbox VM.

```bash
# Generate random internal service tokens
export KG_AUTH_TOKEN_VAL="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
export DAEMON_TOKEN_VAL="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
export ADMIN_API_KEY_VAL="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"

# Control-Plane-Only secrets (replace with your real Google Gemini API key)
printf '%s' "REPLACE_WITH_YOUR_GOOGLE_API_KEY" | \
  gcloud secrets create eeg-google-api-key --data-file=-

printf '%s' "${ADMIN_API_KEY_VAL}" | \
  gcloud secrets create eeg-admin-api-key --data-file=-

# Shared Control-Plane <-> Sandbox VM secrets
printf '%s' "${KG_AUTH_TOKEN_VAL}" | \
  gcloud secrets create eeg-kg-auth-token --data-file=-

printf '%s' "${DAEMON_TOKEN_VAL}" | \
  gcloud secrets create eeg-sandbox-daemon-token --data-file=-

# Bind Control Plane access to ALL four secrets above (and eeg-database-url in Step 6)
for SECRET in eeg-google-api-key eeg-admin-api-key eeg-kg-auth-token eeg-sandbox-daemon-token; do
  gcloud secrets add-iam-policy-binding "${SECRET}" \
    --member="serviceAccount:${CONTROL_PLANE_EMAIL}" \
    --role="roles/secretmanager.secretAccessor"
done

# Bind Sandbox VM access STRICTLY to sandbox kernel/daemon auth tokens ONLY
for SECRET in eeg-kg-auth-token eeg-sandbox-daemon-token; do
  gcloud secrets add-iam-policy-binding "${SECRET}" \
    --member="serviceAccount:${SANDBOX_VM_EMAIL}" \
    --role="roles/secretmanager.secretAccessor"
done
```

---

## Step 6: Cloud SQL PostgreSQL Setup

Create a managed PostgreSQL 16 instance for `runs_index` and LangGraph checkpoints. For development, `db-f1-micro` keeps costs minimal (~$8–$10/mo); upgrade to `db-custom-1-3840` for production concurrency.

```bash
export DB_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"

gcloud sql instances create "${SQL_INSTANCE}" \
  --database-version=POSTGRES_16 \
  --tier=db-f1-micro \
  --region="${REGION}" \
  --storage-type=SSD \
  --storage-size=10GB \
  --backup-start-time=03:00 \
  --availability-type=ZONAL

gcloud sql databases create eeg_agent --instance="${SQL_INSTANCE}"

gcloud sql users create eeg_app \
  --instance="${SQL_INSTANCE}" \
  --password="${DB_PASSWORD}"

export SQL_CONN_NAME="$(gcloud sql instances describe "${SQL_INSTANCE}" --format='value(connectionName)')"
echo "Cloud SQL Connection Name: ${SQL_CONN_NAME}"

# Store Cloud Run Unix socket connection URL in Secret Manager (Control Plane ONLY)
printf 'postgresql://eeg_app:%s@/eeg_agent?host=/cloudsql/%s' "${DB_PASSWORD}" "${SQL_CONN_NAME}" | \
  gcloud secrets create eeg-database-url --data-file=-

gcloud secrets add-iam-policy-binding eeg-database-url \
  --member="serviceAccount:${CONTROL_PLANE_EMAIL}" \
  --role="roles/secretmanager.secretAccessor"
```

---

## Step 7: Private Sandbox Compute Engine VM & Host Hardening

### 7.1 Choose Machine & Scratch Disk Profile

* **Development (`e2-highmem-4`):** 4 vCPUs, 32 GB RAM + `pd-ssd` 100 GB scratch disk (lower hourly cost while testing).
* **Production Recommended (`n4-highmem-8`):** 8 vCPUs, 64 GB RAM (Intel Emerald Rapids) + **`hyperdisk-balanced`** 150 GB scratch disk.
* **Production Cost-Optimized (`e2-highmem-8`):** 8 vCPUs, 64 GB RAM + **`pd-ssd`** 150 GB scratch disk.

> **GCP Disk Compatibility Note:** Neither `n4-highmem-8` nor `e2-highmem-8` supports Local SSD. Always use `hyperdisk-balanced` (with `n4`) or `pd-ssd` / `pd-balanced` (with `e2`).

### 7.2 Provision the Private VM (`cos-stable` + Containerized `vm_daemon` — Recommended)

Because the VM has **no public IP** and **no Cloud NAT**, booting **Container-Optimized OS (`cos-stable`)** with the declarative `vm_daemon/deploy/cloud-init.cos.yaml` template eliminates external APT/PyPI dependencies completely, pulls both `sandbox` and `vm-daemon` from regional Artifact Registry over Private Google Access, enforces IPv4/IPv6 `DOCKER-USER` metadata blocks + Docker `--memory` cgroup limits, and re-fetches Secret Manager tokens into volatile `/run/eeg-sandbox/env` on **every** boot:

```bash
export DEV_MACHINE_TYPE="e2-highmem-4"   # Switch to n4-highmem-8 / e2-highmem-8 for production
export DEV_DISK_TYPE="pd-ssd"            # Use hyperdisk-balanced with n4-highmem-8
export IMAGE_TAG="$(git rev-parse --short=12 HEAD)"
export SANDBOX_CONTAINER_MEMORY="26g"    # Reserve ~6 GB for OS/Docker/daemon; use 54g on 64 GB prod VM
export SANDBOX_IDLE_TIMEOUT_MINUTES="25"

# 1. Build all 5 images (ingress, frontend, backend, sandbox, vm-daemon)
gcloud builds submit --config=deploy/cloudbuild.yaml \
  --substitutions="_REGION=${REGION},_AR_REPO=${AR_REPO},_IMAGE_TAG=${IMAGE_TAG}" .

# 2. Render cloud-init.cos.yaml
envsubst '${REGION} ${PROJECT_ID} ${AR_REPO} ${IMAGE_TAG} ${SANDBOX_CONTAINER_MEMORY} ${SANDBOX_IDLE_TIMEOUT_MINUTES}' \
  < vm_daemon/deploy/cloud-init.cos.yaml > /tmp/cloud-init.rendered.yaml

# 3. Reserve static internal IP and create the hardened private cos-stable VM
gcloud compute addresses create "${VM_NAME}-ip" \
  --region="${REGION}" --subnet="${VM_SUBNET}"
export VM_PRIVATE_IP="$(gcloud compute addresses describe "${VM_NAME}-ip" --region="${REGION}" --format='value(address)')"

gcloud compute instances create "${VM_NAME}" \
  --zone="${ZONE}" \
  --machine-type="${DEV_MACHINE_TYPE}" \
  --subnet="${VM_SUBNET}" \
  --private-network-ip="${VM_PRIVATE_IP}" \
  --no-address \
  --tags="eeg-sandbox-vm" \
  --service-account="${SANDBOX_VM_EMAIL}" \
  --scopes="https://www.googleapis.com/auth/cloud-platform" \
  --metadata=block-project-ssh-keys=TRUE \
  --metadata-from-file=user-data=/tmp/cloud-init.rendered.yaml \
  --image-family=cos-stable \
  --image-project=cos-cloud \
  --boot-disk-size=30GB \
  --boot-disk-type="${DEV_DISK_TYPE}" \
  --create-disk="name=${VM_NAME}-scratch,size=100GB,type=${DEV_DISK_TYPE},device-name=scratch,auto-delete=yes"

echo "Sandbox Private IP: ${VM_PRIVATE_IP}"
```

### 7.3 Connect via IAP SSH, Mount Scratch & Prepare Docker Runtime

> **Zero-NAT Package Requirement:** Because `${VM_NAME}` has **no public IP** and **no Cloud NAT**, external APT mirrors (`deb.debian.org`) are unreachable from inside the private VM. Either:
> * **Option A (Recommended):** Build a custom golden GCE image (via Packer or a short-lived Cloud Build / temporary bootstrap VM before detaching public IP) with `docker.io`, `iptables-persistent`, and `python3-venv` already baked in, then pass `--image=<golden-image>` in Step 7.2.
> * **Option B (Pre-built Container-Optimized OS):** Use `--image-family=cos-stable --image-project=cos-cloud` (Docker comes pre-installed) and configure the `DOCKER-USER` `iptables` rule via cloud-init / systemd.

Connect without a public IP via IAP:

```bash
gcloud compute ssh "${VM_NAME}" --zone="${ZONE}" --tunnel-through-iap
```

Inside the VM shell (once `docker` and `iptables-persistent` are present on your Debian golden image), format/mount `/scratch` and enable Docker:

```bash
# 1. Format and mount the attached scratch disk
sudo mkfs.ext4 -m 0 -E lazy_itable_init=0,lazy_journal_init=0,discard /dev/disk/by-id/google-scratch
sudo mkdir -p /scratch/data /scratch/output
echo "UUID=$(sudo blkid -s UUID -o value /dev/disk/by-id/google-scratch) /scratch ext4 discard,defaults,nofail 0 2" | sudo tee -a /etc/fstab
sudo mount -a
sudo chown -R 1000:1000 /scratch

# 2. Ensure Docker daemon is running (creating the DOCKER-USER netfilter chain)
sudo systemctl enable --now docker
```

### 7.4 Block GCE Metadata Server (`169.254.169.254`) from Containers

LLM-generated Python runs inside the Docker sandbox container. You **must** block the sandbox Docker bridge from reaching the GCE Metadata Server so sandboxed code cannot exfiltrate `eeg-sandbox-vm-sa`'s OAuth token:

```bash
# Ensure DOCKER-USER chain exists and drop all egress from bridged containers to GCE Metadata Server
sudo iptables -C DOCKER-USER -d 169.254.169.254/32 -j DROP 2>/dev/null || \
  sudo iptables -I DOCKER-USER -d 169.254.169.254/32 -j DROP

# Persist iptables rules across VM reboots (Debian golden image with iptables-persistent)
sudo netfilter-persistent save
```

**Verify the metadata block works using your private Artifact Registry sandbox image (no Docker Hub pull required):**
```bash
# 1. MUST succeed on the host VM (prints eeg-sandbox-vm-sa email):
curl -sS -H "Metadata-Flavor: Google" \
  http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/email && echo

# 2. MUST time out / fail inside any bridged sandbox container (no --network host!):
sudo docker run --rm "${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/sandbox:latest" \
  python -c "import urllib.request; req = urllib.request.Request('http://169.254.169.254/computeMetadata/v1/', headers={'Metadata-Flavor': 'Google'}); print(urllib.request.urlopen(req, timeout=3).read())" \
  && echo "FAIL: metadata accessible inside container!" \
  || echo "PASS: Metadata server blocked inside sandbox"
```

> **Critical Rule:** **NEVER** run the Jupyter sandbox container with `--network host`. Running with host networking bypasses `DOCKER-USER` and exposes `169.254.169.254` to untrusted LLM code.

### 7.5 Sandbox Container & `:8890` VM Control Daemon Layout

On the VM host:
1. Authenticate Docker to Artifact Registry via metadata token / credential helper (`gcloud auth configure-docker "${REGION}-docker.pkg.dev" --quiet`).
2. Run `Dockerfile.sandbox` as non-root UID `1000` on port `8888`, passing `KG_AUTH_TOKEN` fetched from Secret Manager (`eeg-kg-auth-token`), binding `/scratch/data:/mnt/data:ro` and `/scratch/output:/output:rw`.
3. Install the `:8890` **VM Control Daemon** (`systemd` unit bound to `${VM_PRIVATE_IP}:8890` or `0.0.0.0:8890` guarded by VPC firewall + bearer token `eeg-sandbox-daemon-token`) providing:
   * `GET /health` (host + Kernel Gateway `:8888/api/kernelspecs`)
   * `POST /stage-in` (parallel GCS download + strict Zip-Slip/Tar-Slip/symlink/byte-cap archive checks)
   * `POST /stage-out` (GCS sync + `/scratch/output/{run_id}` cleanup)
   * `POST /lease` (extends idle watchdog timer)
   * Lease-aware idle watchdog checking kernel `execution_state` (`busy` vs `idle`) + last `/lease` timestamp before calling `sudo systemctl poweroff`.

Stop the VM once setup is complete so idle compute costs `$0`:

```bash
gcloud compute instances stop "${VM_NAME}" --zone="${ZONE}"
```

---

## Step 8: Multi-Container Cloud Run Service + Direct IAP

Build and push the three containers (`ingress`, `frontend` built with `--build-arg NEXT_PUBLIC_API_URL=/`, and `backend`) to Artifact Registry:

```text
${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/ingress:latest
${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/frontend:latest
${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/backend:latest
```

### 8.1 Multi-Container Manifest (`deploy/service.yaml`, `deploy/cloudbuild.yaml`, `deploy/render_and_deploy.sh`)

The repository includes `docker/ingress/` (unprivileged Nginx `:8080` proxy), `deploy/cloudbuild.yaml` (Cloud Build image build + push), `deploy/service.yaml` (Knative multi-container manifest), and `deploy/render_and_deploy.sh` (env validation + `envsubst` rendering + `--dry-run`). Below is the reference manifest structure; substitute your concrete `PROJECT_ID`, `REGION`, `SQL_CONN_NAME`, `BUCKET_NAME`, and `VM_PRIVATE_IP` values when rendering:

```yaml
apiVersion: serving.knative.dev/v1
kind: Service
metadata:
  name: "${SERVICE_NAME}"
  annotations:
    run.googleapis.com/launch-stage: BETA
spec:
  template:
    metadata:
      annotations:
        run.googleapis.com/execution-environment: gen2
        autoscaling.knative.dev/minScale: "0"
        autoscaling.knative.dev/maxScale: "1"
        run.googleapis.com/cpu-throttling: "false"
        run.googleapis.com/cloudsql-instances: "${SQL_CONN_NAME}"
        run.googleapis.com/network-interfaces: '[{"network":"${VPC_NAME}","subnetwork":"${CLOUDRUN_SUBNET}"}]'
        run.googleapis.com/vpc-access-egress: private-ranges-only
    spec:
      containerConcurrency: 80
      timeoutSeconds: 3600
      serviceAccountName: "${CONTROL_PLANE_EMAIL}"
      volumes:
        - name: gcs-datasets
          csi:
            driver: gcsfuse.run.googleapis.com
            readOnly: true
            volumeAttributes:
              bucketName: "${BUCKET_NAME}"
              mountOptions: "only-dir=datasets,metadata-cache:ttl-secs=0"
      containers:
        # 1. Ingress Reverse Proxy (:8080) -> /api/* to :8000 (REST+WS), /* to :3000
        - name: ingress
          image: "${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/ingress:${IMAGE_TAG}"
          dependsOn:
            - frontend
            - backend
          ports:
            - name: http1
              containerPort: 8080
          startupProbe:
            httpGet:
              path: /healthz
              port: 8080
            initialDelaySeconds: 1
            periodSeconds: 5
            timeoutSeconds: 3
            failureThreshold: 6
          resources:
            limits:
              cpu: "250m"
              memory: "256Mi"

        # 2. Next.js Standalone UI (built with NEXT_PUBLIC_API_URL=/)
        - name: frontend
          image: "${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/frontend:${IMAGE_TAG}"
          startupProbe:
            tcpSocket:
              port: 3000
            initialDelaySeconds: 2
            periodSeconds: 5
            timeoutSeconds: 3
            failureThreshold: 12
          env:
            - name: PORT
              value: "3000"
            - name: HOSTNAME
              value: "127.0.0.1"
          resources:
            limits:
              cpu: "500m"
              memory: "768Mi"

        # 3. FastAPI + LangGraph Orchestrator + Writable Embedded ChromaDB
        - name: backend
          image: "${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/backend:${IMAGE_TAG}"
          startupProbe:
            httpGet:
              path: /healthz
              port: 8000
            initialDelaySeconds: 3
            periodSeconds: 5
            timeoutSeconds: 3
            failureThreshold: 36
          command: ["/usr/local/bin/entrypoint.backend.sh"]
          args:
            - "uvicorn"
            - "src.web.server:app"
            - "--host"
            - "127.0.0.1"
            - "--port"
            - "8000"
            - "--ws-ping-interval"
            - "25"
            - "--ws-ping-timeout"
            - "25"
          volumeMounts:
            - name: gcs-datasets
              mountPath: /workspace/data
              readOnly: true
          env:
            - name: GCP_PROJECT_ID
              value: "${PROJECT_ID}"
            - name: GCP_REGION
              value: "${REGION}"
            - name: GCP_ZONE
              value: "${ZONE}"
            - name: SANDBOX_VM_NAME
              value: "${VM_NAME}"
            - name: SANDBOX_VM_ZONE
              value: "${ZONE}"
            - name: SANDBOX_VM_PRIVATE_IP
              value: "${VM_PRIVATE_IP}"
            - name: GCS_DATA_BUCKET
              value: "${BUCKET_NAME}"
            - name: GCS_OUTPUT_BUCKET
              value: "${BUCKET_NAME}"
            - name: EEG_DATA_DIR
              value: "/workspace/data"
            - name: CHROMA_DATA_DIR
              value: "/tmp/chroma_data"
            - name: CHROMA_GCS_URI
              value: "gs://${BUCKET_NAME}/rag/chroma_data"
            - name: SANDBOX_PROBE_ON_PLAN
              value: "false"
            - name: SANDBOX_MEMORY_LIMIT
              value: "24g" # Set "48g" when running n4-highmem-8 / e2-highmem-8 in production
            - name: BACKEND_MEMORY_LIMIT
              value: "2g" # Leaves headroom inside 3Gi container for /tmp/chroma_data (~419 MB)
            - name: IAP_ADMIN_EMAILS
              value: "${DEV_USER_EMAIL}"
            - name: GOOGLE_API_KEY
              valueFrom:
                secretKeyRef:
                  name: eeg-google-api-key
                  key: latest
            - name: DATABASE_URL
              valueFrom:
                secretKeyRef:
                  name: eeg-database-url
                  key: latest
            - name: ADMIN_API_KEY
              valueFrom:
                secretKeyRef:
                  name: eeg-admin-api-key
                  key: latest
            - name: KG_AUTH_TOKEN
              valueFrom:
                secretKeyRef:
                  name: eeg-kg-auth-token
                  key: latest
            - name: SANDBOX_DAEMON_TOKEN
              valueFrom:
                secretKeyRef:
                  name: eeg-sandbox-daemon-token
                  key: latest
          resources:
            limits:
              cpu: "1250m"
              memory: "3Gi"
```

Deploy (using immutable Git-SHA tags by default; `PROJECT_NUMBER` populates `IAP_EXPECTED_AUDIENCE` for cryptographic `X-Goog-IAP-JWT-Assertion` verification, and `run.googleapis.com/iap-enabled` keeps Direct IAP pinned across re-deploys):

```bash
export PROJECT_NUMBER="${PROJECT_NUMBER:-$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')}"
export IMAGE_TAG="${IMAGE_TAG:-$(git rev-parse --short=12 HEAD)}"

# Dry-run render & placeholder check
./deploy/render_and_deploy.sh --dry-run --output /tmp/service.rendered.yaml

# Deploy to Cloud Run
./deploy/render_and_deploy.sh
```

### 8.2 Enable Direct Cloud IAP on Cloud Run

Direct Cloud IAP protects the Cloud Run `*.run.app` endpoint without an external Global HTTPS Load Balancer:

```bash
# 1. Create the Cloud IAP service agent if not already present in the project
gcloud beta services identity create \
  --service=iap.googleapis.com \
  --project="${PROJECT_ID}"

export PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"

# 2. Enable Direct IAP on the Cloud Run service (requires gcloud beta preview support)
gcloud beta run services update "${SERVICE_NAME}" \
  --region="${REGION}" \
  --iap

# 3. Allow ONLY the IAP service agent to invoke Cloud Run directly
gcloud run services add-iam-policy-binding "${SERVICE_NAME}" \
  --region="${REGION}" \
  --member="serviceAccount:service-${PROJECT_NUMBER}@gcp-sa-iap.iam.gserviceaccount.com" \
  --role="roles/run.invoker"

# 4. Grant researcher Google accounts access through IAP
gcloud beta iap web add-iam-policy-binding \
  --resource-type=cloud-run \
  --service="${SERVICE_NAME}" \
  --region="${REGION}" \
  --member="user:${DEV_USER_EMAIL}" \
  --role="roles/iap.secureWebAccessor"
```

> **Note:** Cloud Run Direct IAP (`--iap`) is currently managed via `gcloud beta`. If your organization requires a custom domain (`eeg.lab.example.org`), Cloud Armor WAF policies, or GA-only APIs, place a Global External HTTPS Load Balancer + Serverless NEG + Cloud IAP in front of the same Cloud Run service instead.

---

## Step 9: Three-Tier Developer Workflow

### Tier 1 — Pure Local Dev (`$0` Cloud Spend)
Use local SQLite/PostgreSQL, local `./data`, `./output`, `./chroma_data`, and local Docker `sandbox`:
* Iterate on planner/executor/critic logic, UI components, and unit tests (`pytest`, `npm run lint`, `npm run build`).
* No GCP network or billing consumed.

### Tier 2 — Hybrid Dev (Workstation Backend + Live Cloud SQL & GCS)
Run Next.js and FastAPI locally while exercising real Cloud SQL PostgreSQL and GCS V4 Signed URLs:

```bash
# Terminal 1: Start Cloud SQL Auth Proxy on localhost:5432
cloud-sql-proxy "${SQL_CONN_NAME}" --port=5432

# Terminal 2: Configure ADC impersonating Control Plane SA so keyless IAM signBlob works locally!
gcloud auth application-default login --impersonate-service-account="${CONTROL_PLANE_EMAIL}"

# Grant your developer account permission to impersonate the Control Plane SA in dev:
# gcloud iam service-accounts add-iam-policy-binding "${CONTROL_PLANE_EMAIL}" \
#   --member="user:${DEV_USER_EMAIL}" --role="roles/iam.serviceAccountTokenCreator"

# Terminal 3: Start FastAPI & Next.js dev servers using .env
cp .env.example .env   # Fill in DATABASE_URL (127.0.0.1:5432), GCS_DATA_BUCKET, GOOGLE_API_KEY
python -m uvicorn src.web.server:app --reload --host 127.0.0.1 --port 8000
```

> **Why Service Account Impersonation Matters:** User ADC credentials alone cannot call IAM `signBlob` to generate GCS V4 Signed URLs without a static private key file. Impersonating `eeg-control-plane-sa` lets local backend tests verify exact V4 Signed URL generation without ever downloading a JSON key!

### Tier 3 — Full Cloud Run + Private VM Integration Test
1. Deploy updated images to Artifact Registry and update `eeg-agent-dev` via `service.yaml`.
2. Open the Cloud Run IAP URL in a browser, upload a small `.fif` or BIDS folder directly to GCS, verify Phase 0–2 completes while `gcloud compute instances describe ${VM_NAME}` reports `TERMINATED`.
3. Click **Approve** and verify Cloud Run wakes `${VM_NAME}`, stages data, runs Phase 3, uploads plots to `gs://${BUCKET_NAME}/output/{run_id}/`, tears down the kernel, and stops charging vCPU/RAM after `SANDBOX_IDLE_TIMEOUT_MINUTES`.

---

## Step 10: Verification Checklist, Cost Guardrails & Teardown

### Quick Smoke Verification

```bash
# 1. Confirm VM starts cleanly only when triggered (currently TERMINATED)
gcloud compute instances describe "${VM_NAME}" --zone="${ZONE}" --format='value(status)'

# 2. Confirm Direct IAP blocks unauthenticated HTTP requests (expects 302 redirect to Google login or 401/403)
export SERVICE_URL="$(gcloud run services describe "${SERVICE_NAME}" --region="${REGION}" --format='value(status.url)')"
curl -i -sS "${SERVICE_URL}/api/runs" | head -n 10

# 3. Confirm Secret Manager isolation (Sandbox VM SA must NOT appear on eeg-google-api-key or eeg-database-url)
gcloud secrets get-iam-policy eeg-google-api-key
gcloud secrets get-iam-policy eeg-database-url
```

### Billing Budget Alert
Set a monthly dev budget alert (e.g. $25 / $50 thresholds) in **GCP Console → Billing → Budgets & alerts** on your dev project so an accidentally left-on VM or runaway loop triggers an immediate email notification.

### Clean Teardown (Remove All Dev Resources)

```bash
gcloud run services delete "${SERVICE_NAME}" --region="${REGION}" --quiet
gcloud compute instances delete "${VM_NAME}" --zone="${ZONE}" --quiet
gcloud sql instances delete "${SQL_INSTANCE}" --quiet
gcloud storage rm -r "gs://${BUCKET_NAME}"
gcloud artifacts repositories delete "${AR_REPO}" --location="${REGION}" --quiet
for SECRET in eeg-google-api-key eeg-database-url eeg-admin-api-key eeg-kg-auth-token eeg-sandbox-daemon-token; do
  gcloud secrets delete "${SECRET}" --quiet
done
gcloud compute firewall-rules delete allow-cloudrun-to-eeg-sandbox allow-iap-ssh-to-eeg-sandbox --quiet
gcloud compute networks subnets delete "${CLOUDRUN_SUBNET}" "${VM_SUBNET}" --region="${REGION}" --quiet
gcloud compute networks delete "${VPC_NAME}" --quiet
```

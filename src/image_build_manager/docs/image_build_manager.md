# Image Build Manager — Component Flow & HTTP → HTTPS Migration

This document analyses the **Image Build Manager** (`omnia.image_build`) domain:
what it builds, how its components talk to each other and over which protocols,
every place where plain **HTTP** or disabled TLS verification is used today, and
a detailed plan + sequence diagrams for migrating all of that traffic to
authenticated **HTTPS**.

It is the companion to the Orchestrator-side plan in
`src/orchestrator/docs/provisioning-flow.md` (Section 7). The two must be
coordinated because the Orchestrator's node boot path (dracut/rootfs) can only
drop `rd.noverifyssl` **after** MinIO/S3 here serves HTTPS with a trusted cert.

---

## 1. What the domain does

Image Build Manager builds stateless RHEL/Rocky OS images (x86_64 + aarch64)
with OpenCHAMI Image Thrillhouse, stores the artifacts in **MinIO S3**
(`boot-images` bucket) and container layers in a **local OCI registry**, and
writes `build_status.yml` (kernel/initrd/rootfs S3 locations) for the
Orchestrator to consume.

| Direction | Peer | Contract |
|-----------|------|----------|
| Upstream | Repository Manager | `repo_status.yml` (repo endpoints + certs) |
| Downstream | Orchestrator | `build_status.yml` (S3 artifact locations) |

---

## 2. Components

| Component | Role | Port (today) |
|-----------|------|--------------|
| **Image Build Manager (Ansible)** | Drives `image_build_manager.yml` on the OIM (`connection: local`) | — |
| **MinIO S3** | Object store for boot images (`boot-images`, `efi` buckets); Podman Quadlet container | `9000` (API), `9001` (console) — **HTTP** |
| **Local OCI Registry** | Stores base/compute container image layers; Podman Quadlet container | `5000` — **HTTP** |
| **regctl** | CLI used to talk to the local registry | configured `--tls disabled` |
| **s3cmd** | CLI used to create buckets / set policies on MinIO | `use_https = False` |
| **Image Thrillhouse** | Build engine (container run via Podman); pushes layers → registry and artifacts → S3 | — |
| **Repository Manager / Pulp** | Upstream RPM/tarball source (`:2225`) | HTTPS (verify varies) |
| **aarch64 build node** | Remote ARM host; builds ARM images over SSH | SSH `22` |

---

## 3. Current component & protocol map

```mermaid
flowchart LR
    subgraph OIM[OIM host]
        IBM[Image Build Manager<br/>Ansible]
        TH[Image Thrillhouse<br/>build container]
        MinIO[(MinIO S3<br/>:9000 HTTP)]
        Reg[(OCI Registry<br/>:5000 HTTP)]
        s3cmd[s3cmd<br/>use_https=False]
        regctl[regctl<br/>--tls disabled]
    end
    subgraph Upstream
        Pulp[Repo Manager / Pulp<br/>:2225 HTTPS]
    end
    ARM[aarch64 build node]
    Orch[Orchestrator<br/>downstream]

    IBM -- "deploy Quadlets" --> MinIO
    IBM -- "deploy Quadlets" --> Reg
    IBM -- "health GET http://localhost:9000 (HTTP)" --> MinIO
    IBM -- "health GET http://localhost:5000/v2/ (HTTP)" --> Reg
    s3cmd -- "bucket/policy ops (HTTP)" --> MinIO
    regctl -- "registry ops (HTTP, tls disabled)" --> Reg
    TH -- "from/publish registry (tls-verify:false)" --> Reg
    TH -- "publish s3 (HTTP :9000)" --> MinIO
    TH -- "dnf repos (HTTPS, sslverify may be 0)" --> Pulp
    IBM -- "SSH :22" --> ARM
    IBM -- "build_status.yml (endpoint_url http://ip:9000)" --> Orch
```

---

## 4. Current build flow — detailed sequence

```mermaid
sequenceDiagram
    autonumber
    participant IBM as Image Build Manager (Ansible)
    participant Pulp as Repo Manager / Pulp (:2225)
    participant MinIO as MinIO S3 (:9000)
    participant Reg as OCI Registry (:5000)
    participant TH as Image Thrillhouse (build container)
    participant ARM as aarch64 node
    participant Orch as Orchestrator (downstream)

    Note over IBM: Step 0-2 — setup, validate, credentials
    IBM->>IBM: Load image_build_config.yml + repo_status.yml
    IBM->>IBM: Prompt + Vault-encrypt S3 secret / ARM SSH pwd

    Note over IBM,Reg: Step 4 — prepare (deploy infra)
    IBM->>MinIO: Deploy MinIO Quadlet (PublishPort 9000/9001)
    IBM->>MinIO: GET http://localhost:9000/minio/health/live (HTTP) 🔴
    IBM->>MinIO: s3cmd create buckets boot-images, efi (HTTP, use_https=False) 🔴
    IBM->>MinIO: Apply public-read bucket policy (anonymous access) 🔴
    IBM->>Reg: Deploy Registry Quadlet (PublishPort 5000)
    IBM->>Reg: GET http://localhost:5000/v2/ (HTTP) 🔴
    IBM->>Reg: regctl registry set --tls disabled <ip>:5000 🔴

    Note over IBM,TH: Step 5 — build (per functional group)
    IBM->>TH: Run Thrillhouse build (base image)
    TH->>Pulp: dnf install from repos (HTTPS, sslverify=0 if repo_ssl_verify=false) 🟠
    TH->>Reg: push base layer (from-tls-verify false / tls-verify false) 🔴
    IBM->>TH: Run Thrillhouse build (compute image)
    TH->>Reg: pull base from registry ip:5000 (tls-verify false) 🔴
    TH->>Reg: publish compute layer (tls-verify:false) 🔴
    TH->>MinIO: publish type:s3 url=http://<ip>:9000 bucket=boot-images 🔴

    Note over IBM,ARM: aarch64 path (remote)
    IBM->>ARM: SSH build on ARM node (:22)
    ARM->>MinIO: publish artifacts (HTTP :9000) 🔴

    Note over IBM,Orch: Step 6 — write status
    IBM->>IBM: Render build_status.yml<br/>endpoint_url = http://<admin_nic_ip>:9000 🔴
    IBM->>Orch: build_status.yml consumed by provision
```

🔴 = plain HTTP / TLS verification disabled 🟠 = HTTPS but verification optionally off

---

## 5. Exact insecure locations (verified in this repo)

| # | File | Line(s) | Current (insecure) | Issue |
|---|------|---------|--------------------|-------|
| 1 | `roles/deploy_minio/templates/minio/minio.service.j2` | 13-21 | MinIO runs plain HTTP; no TLS cert/`--certs-dir` | MinIO serves HTTP on `:9000` |
| 2 | `roles/deploy_minio/tasks/main.yml` | 105 | `url: "http://localhost:{{ minio_port }}/minio/health/live"` | HTTP health check |
| 3 | `roles/deploy_minio/templates/s3/s3cfg.j2` | 11-15 | `host_base = {{ admin_nic_ip }}:9000`, `use_https = False`, `check_ssl_certificate = False`, `check_ssl_hostname = False` | s3cmd over HTTP, no verify |
| 4 | `roles/deploy_minio/templates/s3/s3cfg.j2` | 5-9 | PowerScale branch sets `check_ssl_certificate = False`, `check_ssl_hostname = False` | TLS not verified even for external S3 |
| 5 | `roles/deploy_minio/vars/main.yml` | 66-71 | `s3_enable_anonymous_access: true` (public-read bucket policy) | unauthenticated artifact download |
| 6 | `roles/deploy_registry/tasks/main.yml` | 68 | `url: "http://localhost:{{ registry_port }}/v2/"` | HTTP health check |
| 7 | `roles/deploy_registry/tasks/main.yml` | 96-101 | `regctl registry set --tls disabled <ip>:5000` | registry client TLS disabled |
| 8 | `roles/deploy_registry/templates/registry/registry.service.j2` | — | registry runs plain HTTP on `:5000` | registry serves HTTP |
| 9 | `roles/build_os_images/templates/images/thrillhouse-compute-config.yaml.j2` | 8, 57 | `from-tls-verify: false`, `tls-verify: false` (registry) | build push/pull TLS off |
| 10 | `roles/build_os_images/templates/images/thrillhouse-compute-config.yaml.j2` | 58-61 | `publish: type: s3 url: '{{ s3_endpoint }}'` where `s3_endpoint = http://<ip>:9000` | artifact upload over HTTP |
| 11 | `roles/build_os_images/templates/images/thrillhouse-compute-config.yaml.j2` | 24 | `sslverify = 0` when `repo_ssl_verify=false` | repo TLS optionally off |
| 12 | `roles/build_os_images/tasks/build_image_common_x86_64.yml` | 105-108 | `s3_endpoint = 'http://' + admin_nic_ip + ':9000'` (minio) | HTTP endpoint baked into build |
| 13 | `roles/build_os_images/tasks/build_image_common_aarch64.yml` | 106-109 | same as above for ARM | HTTP endpoint baked into build |
| 14 | `roles/image_build_setup/tasks/load_repo_status.yml` | 98-101 | default `s3_endpoint = 'http://' + admin_nic_ip + ':9000'` | HTTP endpoint default |
| 15 | `roles/build_os_images/templates/build_status.yml.j2` | 41 | `endpoint_url: "{{ s3_endpoint | default('http://' + admin_nic_ip + ':9000') }}"` | HTTP endpoint published downstream |
| 16 | `roles/validate_build_runtime/tasks/powerscale_check.yml` | 32-34 | `uri: url: {{ endpoint_url }}` — check reachability (verify behaviour to confirm) | may skip TLS verify |

---

## 6. Why this matters

- The `endpoint_url` in `build_status.yml` is what the **Orchestrator bakes into
  the node boot parameters**. If it stays `http://<ip>:9000`, the node downloads
  the **rootfs over plain HTTP** and the Orchestrator is forced to keep
  `rd.noverifyssl`. **MinIO HTTPS here is the prerequisite** for removing
  `rd.noverifyssl` on the node side.
- A bare-IP `endpoint_url` also blocks FQDN-SAN certificate validation on the
  node (iPXE/dracut need an FQDN).
- `s3_enable_anonymous_access: true` means any network peer can list/download
  every boot artifact — encryption alone does not fix that; a bucket policy or
  pre-signed URLs are also needed.

---

## 7. Target secure flow

```mermaid
flowchart LR
    subgraph OIM[OIM host]
        IBM[Image Build Manager]
        TH[Image Thrillhouse]
        MinIO[(MinIO S3<br/>:9000 HTTPS<br/>Step-CA cert, FQDN SAN)]
        Reg[(OCI Registry<br/>:5000 HTTPS<br/>Step-CA cert)]
    end
    Pulp[Repo Manager / Pulp<br/>:2225 HTTPS verified]
    Orch[Orchestrator]

    IBM -- "health GET https://<fqdn>:9000 (CA verified)" --> MinIO
    IBM -- "s3cmd use_https=True, check_ssl=True" --> MinIO
    IBM -- "regctl (TLS enabled, CA trusted)" --> Reg
    TH -- "from/publish registry (tls-verify:true)" --> Reg
    TH -- "publish s3 https://<fqdn>:9000 (verified)" --> MinIO
    TH -- "dnf repos sslverify=1 + CA" --> Pulp
    IBM -- "build_status.yml endpoint_url=https://<fqdn>:9000" --> Orch
```

```mermaid
sequenceDiagram
    autonumber
    participant IBM as Image Build Manager
    participant MinIO as MinIO S3 (:9000 HTTPS)
    participant Reg as OCI Registry (:5000 HTTPS)
    participant TH as Image Thrillhouse
    participant Orch as Orchestrator

    Note over IBM,Reg: prepare — deploy with Step-CA certs
    IBM->>MinIO: Deploy MinIO with --certs-dir (RSA cert, FQDN SAN)
    IBM->>MinIO: GET https://<fqdn>:9000/minio/health/live (CA verified) 🟢
    IBM->>MinIO: s3cmd (use_https=True, check_ssl_certificate=True, CA bundle) 🟢
    IBM->>MinIO: restrictive bucket policy (IP-range / pre-signed) 🟢
    IBM->>Reg: Deploy registry with TLS (Step-CA cert)
    IBM->>Reg: GET https://<fqdn>:5000/v2/ (CA verified) 🟢
    IBM->>Reg: regctl registry set (TLS enabled, CA trusted) 🟢

    Note over IBM,TH: build
    TH->>Reg: push/pull layers (tls-verify:true) 🟢
    TH->>MinIO: publish type:s3 url=https://<fqdn>:9000 (verified) 🟢
    IBM->>IBM: Render build_status.yml endpoint_url=https://<fqdn>:9000 🟢
    IBM->>Orch: downstream can drop rd.noverifyssl
```

🟢 = authenticated HTTPS with CA verification

---

## 8. Implementation steps

### Step 1 — Certificate for MinIO & registry (Step-CA)
- Issue an **RSA** leaf cert (3072/4096) from Step-CA with **SAN = OIM FQDN**
  (and short hostname). Reuse the same CA as the Orchestrator boot cert so a
  single root is embedded in iPXE and trusted in images.
- Backdated `notBefore`, extended validity (same rationale as Orchestrator doc).

### Step 2 — Serve MinIO over HTTPS
- Mount the cert/key into MinIO and start it with TLS (MinIO auto-enables HTTPS
  when `public.crt`/`private.key` exist in its `--certs-dir`):
  `roles/deploy_minio/templates/minio/minio.service.j2` — add a `Volume` for the
  certs dir and point MinIO at it.
- Update the health check in `roles/deploy_minio/tasks/main.yml` (L105) to
  `https://<fqdn>:9000/minio/health/live` with CA verification.

### Step 3 — s3cmd over HTTPS
Update `roles/deploy_minio/templates/s3/s3cfg.j2`:
- MinIO branch (L11-15): `host_base`/`host_bucket = <fqdn>:9000`,
  `use_https = True`, `check_ssl_certificate = True`, `check_ssl_hostname = True`,
  and add `ca_certs = <path-to-step-ca-root>`.
- PowerScale branch (L5-9): enable `check_ssl_certificate`/`check_ssl_hostname`
  and supply the PowerScale CA (from `repo_status.yml`/config) instead of hard
  `False`.

### Step 4 — Serve registry over HTTPS
- `roles/deploy_registry/templates/registry/registry.service.j2`: configure the
  registry container with `REGISTRY_HTTP_TLS_CERTIFICATE` /
  `REGISTRY_HTTP_TLS_KEY` and mount the Step-CA leaf.
- Health check (`tasks/main.yml` L68) → `https://<fqdn>:5000/v2/` (CA verified).
- regctl (`tasks/main.yml` L96-101): drop `--tls disabled`; install the Step-CA
  root into the OIM trust store (`/etc/pki/ca-trust/source/anchors` +
  `update-ca-trust extract`) so regctl verifies by default.

### Step 5 — Thrillhouse build config over HTTPS
`roles/build_os_images/templates/images/thrillhouse-compute-config.yaml.j2`
(and the base-image template):
- `from-tls-verify: false` → `true`; `publish type: registry tls-verify: false`
  → `true` (registry now has a trusted cert).
- `publish type: s3 url:` now resolves to `https://<fqdn>:9000`.
- `sslverify = 0` branch (L24): default `repo_ssl_verify` to **true** and ship
  the repo CA (`sslcacert`) so repo access is verified.

### Step 6 — Make `s3_endpoint` an HTTPS FQDN everywhere
Replace the hardcoded `http://<admin_nic_ip>:9000` default with
`https://<fqdn>:9000` in:
- `roles/build_os_images/tasks/build_image_common_x86_64.yml` (L105-108)
- `roles/build_os_images/tasks/build_image_common_aarch64.yml` (L106-109)
- `roles/image_build_setup/tasks/load_repo_status.yml` (L98-101)
- `roles/build_os_images/templates/build_status.yml.j2` (L41)

Centralize into one variable (e.g. `s3_scheme`/`s3_fqdn`/`s3_port`) so there is a
single source of truth, and ensure **DNS resolves the FQDN** for build + boot.

### Step 7 — Lock down anonymous access
- Set `s3_enable_anonymous_access: false` (`roles/deploy_minio/vars/main.yml`
  L71) and replace the public-read policy templates
  (`s3-public-read-boot.json.j2`, `s3-public-read-efi.json.j2`) with an
  IP-range-restricted policy or pre-signed URLs, so boot artifacts require the
  provisioning network / signed access even over HTTPS.

### Step 8 — PowerScale reachability check
`roles/validate_build_runtime/tasks/powerscale_check.yml` (L32-34): ensure the
`uri` reachability check verifies the external S3 TLS cert (CA from config)
rather than skipping validation.

---

## 9. Dependency / ordering with Orchestrator

```mermaid
flowchart TD
    A[IBM Step 1-2: MinIO HTTPS + Step-CA cert, FQDN SAN] --> B[IBM Step 6: build_status.yml endpoint_url = https FQDN]
    B --> C[Orchestrator: boot/rootfs URLs become HTTPS FQDN]
    C --> D[Orchestrator: remove rd.noverifyssl in boot-svc.yaml.j2]
    A --> E[Shared Step-CA root embedded in custom iPXE + baked into image trust store]
    E --> D
```

**Key ordering rule:** MinIO must serve HTTPS with a trusted FQDN cert **before**
the Orchestrator can publish HTTPS rootfs URLs and drop `rd.noverifyssl`. Use a
single shared Step-CA root across both domains.

---

## 10. Rollout & test plan
1. Deploy MinIO + registry with Step-CA certs in a lab; confirm HTTPS with
   `openssl s_client -connect <fqdn>:9000` and `:5000`.
2. Run a full build; confirm Thrillhouse pushes to registry/S3 over verified TLS.
3. Verify `build_status.yml` `endpoint_url` is `https://<fqdn>:9000`.
4. Negative tests: wrong FQDN, expired cert, missing CA → operations fail
   closed.
5. Confirm anonymous access is denied; validate the restricted bucket policy /
   pre-signed URL path still allows node boot.
6. End-to-end with Orchestrator: node boots rootfs over HTTPS with
   `rd.noverifyssl` removed.
7. Keep a flag to fall back to HTTP for the pilot, then remove it.

## 11. Open questions (for review)
- Reuse the **same Step-CA root** for MinIO/registry and the iPXE boot listener?
  (Recommended — one embedded root.)
- MinIO FQDN strategy when `admin_nic_ip` is currently used everywhere — confirm
  DNS for the OIM FQDN is guaranteed on the provisioning network.
- Anonymous access replacement: **IP-range bucket policy** vs **pre-signed URLs**
  (pre-signed is stronger but requires the Orchestrator to mint/refresh URLs).
- PowerScale external S3: who provides its CA, and is FQDN SAN guaranteed?

# Omnia HTTP → HTTPS Migration — Combined Design (Image Build Manager + Orchestrator)

**Status:** For review / approval (lead + architect)
**Trust decision:** Approved — **single Step-CA root** for the whole cluster (one root, multiple leaf certs).
**Scope:** Every plain-HTTP and every TLS-verification-disabled interaction in the
boot/provisioning + image-build chain, across **both** domains, plus three
additional design questions (split-server topology, prebuilt images, PowerScale S3).

This document consolidates and supersedes the two companion documents:
- `src/image_build_manager/docs/image_build_manager.md`
- `src/image_build_manager/docs/image-build-manager-https-migration.md`
- `src/orchestrator/docs/provisioning-flow.md` (Section 7)
- `src/orchestrator/docs/http.md` (Section 7)

Nothing from those documents is dropped — all component inventories, exact
insecure source locations (file + line), sequence diagrams, implementation steps,
and open questions are reproduced here so a single artifact can be approved.

---

## 0. How to read this document

| Part | Sections | Audience |
|------|----------|----------|
| **A — Decision & architecture** | 1–4 | Architect (trust model, topology) |
| **B — What is insecure today** | 5–6 | Reviewer (exact code locations) |
| **C — Target design & steps** | 7–12 | Implementer (what to change, in order) |
| **D — New design questions** | 13–15 | Architect (split-server, prebuilt images, PowerScale) |
| **E — Rollout, tests, open items** | 16–18 | Everyone (sign-off checklist) |

Legend used in diagrams/tables:
🔴 = plain HTTP / TLS verification disabled 🟠 = HTTPS but verification optionally off 🟢 = authenticated HTTPS with CA verification

---

# PART A — DECISION & ARCHITECTURE

## 1. The trust decision: one Step-CA root (approved)

The cluster uses **one Step-CA root** as the single trust anchor. Every TLS
endpoint in the boot/provisioning/image-build path gets a **leaf certificate
issued by that one root**. The root (not any leaf) is what we embed in iPXE and
bake into image trust stores.

### 1.1 Why the same CA (the comparison that was approved)

| Factor | Same CA (chosen) | Separate CAs (rejected) |
|--------|------------------|-------------------------|
| Trust anchor count | **1 root** to embed in iPXE + images | 2+ roots (iPXE needs both, or you pick one and break the chain) |
| iPXE complexity | Embed **1 root**; iPXE validates boot cert, dracut validates MinIO (same CA) | Embed 2 roots, or trust one and break the chain to MinIO |
| Image trust store | **1 CA bundle** baked into initramfs/image | 2 CA bundles; higher risk of missing one |
| CA rotation | Rotate once, rebuild iPXE once, rebuild images once | Rotate independently; rebuild iPXE + images for each CA |
| Operational overhead | **1 CA** to manage, 1 root to distribute | 2 CA processes, 2 root distributions |
| Blast radius | Compromise affects all (internal Step-CA, scoped to the cluster) | Compromise of one CA limits impact to that domain |
| Cross-domain dependency | **Clean** — boot path validates MinIO seamlessly | Complex — boot CA must trust MinIO CA, or you accept a trust gap |

### 1.2 The critical dependency this protects

The boot chain is a **single continuous trust chain**:

```
iPXE (embedded root)  → validates boot-service listener cert → node boots
dracut (root in initramfs) → validates MinIO/S3 rootfs cert → fetches rootfs
cloud-init (root in image) → validates metadata-service cert → config applied
```

With **separate CAs** you are forced into one of two bad choices:
1. Embed only the boot CA in iPXE → dracut cannot validate MinIO (different CA),
   so you must keep `rd.noverifyssl` or accept a trust gap.
2. Embed **both** CAs in iPXE → iPXE carries 2 roots, and both must be baked
   into the image trust store; **every rotation rebuilds iPXE and images twice**.

With the **same CA** the chain is continuous: iPXE → boot listener → MinIO →
metadata, all under one root. **One root, one rebuild on rotation.**

### 1.3 When a second CA is actually justified (documented exceptions)

A separate CA is only justified when:
- There are **strict security zones** where boot traffic and storage traffic must
  be cryptographically isolated (boot on a physically separate network/PKI).
- You need **different CA policies** that cannot be met with leaf-cert granularity.
- **Independent teams** own different PKIs and cannot coordinate.

None of these apply to a single Omnia cluster running on one OIM. **Two
constraint-driven exceptions appear in Part D**, both matching the "independent
teams / separate PKI" case above:
- **Prebuilt images (Section 14)** — images built entirely outside Omnia, served
  under the user's own CA, which Omnia must take as an input and embed alongside
  its own root (dual-anchor iPXE in that mode).
- **PowerScale (Section 15)** — an appliance owned by the storage team whose S3
  service may not accept a Step-CA-issued cert.
Outside those two, one root is the rule.

### 1.4 Recommended certificate architecture

```
Single Step-CA root (the ONLY embedded/baked trust anchor)
├── Leaf: boot listener     (HAProxy :<boot_port>, TLS 1.2, RSA, FQDN SAN)
├── Leaf: MinIO S3          (:9000, HTTPS, RSA, FQDN SAN)
├── Leaf: OCI registry      (:5000, HTTPS, RSA, FQDN SAN)
└── Leaf: (optional) metadata/API edges already covered by OpenCHAMI local-ca*

Trust anchors (root only):
├── Custom iPXE binary      (embeds the Step-CA root at build time)
└── OS image / initramfs    (Step-CA root in /etc/pki/ca-trust/source/anchors/)
```

\* The OpenCHAMI `:8443` API edge already runs TLS + JWT + CA via the OpenCHAMI
local-ca. The decision here is about making that one root the cluster-wide anchor
so the boot/data plane joins the same chain. (If the OpenCHAMI local-ca and
Step-CA are different today, align them — see Section 18 open items.)

**Rule of thumb:** one root, N leaf certs, and on rotation N leaf re-issues +
**one** iPXE rebuild + **one** image rebuild.

---

## 2. The two domains and their contract

| Domain | Responsibility | Produces | Consumes |
|--------|----------------|----------|----------|
| **Image Build Manager (IBM)** (`omnia.image_build`) | Builds stateless RHEL/Rocky images (x86_64 + aarch64) with OpenCHAMI Image Thrillhouse; stores artifacts in **MinIO S3** (`boot-images`, `efi`) + layers in a **local OCI registry** | `build_status.yml` (kernel/initrd/rootfs S3 locations + `endpoint_url`) | `repo_status.yml` (repo endpoints + certs) from Repository Manager |
| **Orchestrator** (`omnia.orchestrator`) | Reconciles OpenCHAMI desired state, triggers PXE, boots and verifies nodes | `orchestrator_status.yml`, `provisioning_report.yml` | `build_status.yml` from IBM |

The two **must be coordinated**: the Orchestrator can only drop `rd.noverifyssl`
on the node boot path **after** IBM's MinIO/S3 serves HTTPS with a trusted FQDN
cert, because the `endpoint_url` IBM writes is baked verbatim into the node boot
parameters.

---

## 3. Combined component & protocol inventory

### 3.1 Image Build Manager components

| Component | Role | Port (today) |
|-----------|------|--------------|
| Image Build Manager (Ansible) | Drives `image_build_manager.yml` on the OIM (`connection: local`) | — |
| MinIO S3 | Object store for boot images (`boot-images`, `efi`); Podman Quadlet | `9000` (API), `9001` (console) — **HTTP** |
| Local OCI Registry | Stores base/compute container layers; Podman Quadlet | `5000` — **HTTP** |
| regctl | CLI to the local registry | `--tls disabled` |
| s3cmd | CLI to create buckets / set policies on MinIO | `use_https = False` |
| Image Thrillhouse | Build engine (Podman); pushes layers → registry, artifacts → S3 | — |
| Repository Manager / Pulp | Upstream RPM/tarball source | `:2225` HTTPS (verify varies) |
| aarch64 build node | Remote ARM host; builds ARM images over SSH | SSH `22` |

### 3.2 Orchestrator components

| Component | Role |
|-----------|------|
| Image Build Manager (IBM) | Upstream domain; emits `build_status.yml` |
| S3 / MinIO | Object store; nodes download images directly from here |
| Orchestrator (Ansible on OIM) | Drives lifecycle from `orchestrator.yml` |
| OIM | Omnia Infrastructure Manager — controller host running Ansible + OpenCHAMI |
| HAProxy Gateway | TLS front door: OpenCHAMI APIs `:8443` HTTPS, boot-service `:8081` HTTP |
| TokenSmith | Issues short-lived JWT access tokens |
| SMD | State Management Database — identity authority. Internal `27779` |
| Boot Service | Stores boot configs (kernel/initrd/rootfs URLs + MACs); serves iPXE scripts |
| Metadata Service | Stores cloud-init data served to nodes |
| CoreDHCP (coresmd + bootloop) | DHCP, MAC→XNAME via SMD, points nodes at iPXE bootscript |
| CoreDNS | Cluster DNS (coresmd-aware) |
| iDRAC (BMC) | Dell OOB controller; Redfish PXE + power cycle |
| Provisioned Node | The physical server being deployed |
| iPXE | Network bootloader chainloaded by the node |

### 3.3 Protocol & port reference (Orchestrator, as deployed)

| From → To | Protocol | Port | Purpose |
|-----------|----------|------|---------|
| IBM → S3/MinIO | HTTP/HTTPS | 80/443 (9000) | Upload kernel, initrd, rootfs |
| Orchestrator → HAProxy (OpenCHAMI API) | HTTPS + JWT + CA | 8443 | SMD, Boot, Metadata, TokenSmith |
| Orchestrator → iDRAC | HTTPS (Redfish) | 443 | Set PXE target + power cycle |
| Node → CoreDHCP | DHCP | UDP 67 | IP / boot params |
| CoreDHCP → Node | DHCP | UDP 68 | Client replies |
| Node → TFTP | TFTP | UDP 69 | Download iPXE bootloader |
| iPXE/CoreDHCP → Boot Service | **HTTP** | 8081 | Fetch iPXE bootscript |
| CoreDHCP / Boot Service → SMD | HTTPS + JWT + CA | 8443 / 27779 | Resolve MAC → XNAME |
| Node → Metadata Service | HTTP/HTTPS | 8443 (gateway) | cloud-init user-data |
| Node → S3/MinIO | **HTTP/HTTPS** | 80/443 (9000) | Download kernel, initrd, rootfs |
| Node ↔ OIM | NTP | UDP 123 | Time sync (RTC for cert validity) |
| Node ↔ cluster | DNS | 53 | Name resolution (CoreDNS) |
| Orchestrator → Node | SSH | TCP 22 | Post-boot verification |

> `svc_base_uri` (coresmd) = `https://<cluster>.<domain>:8443`; current iPXE URI =
> `http://<cluster_boot_ip>:8081/boot-service/bootscript`.

---

## 4. Current end-to-end component map (both domains, before migration)

```mermaid
flowchart LR
    subgraph IBMhost[IBM / OIM host]
        IBM[Image Build Manager<br/>Ansible]
        TH[Image Thrillhouse]
        MinIO[(MinIO S3<br/>:9000 HTTP)]
        Reg[(OCI Registry<br/>:5000 HTTP)]
    end
    Pulp[Repo Manager / Pulp<br/>:2225 HTTPS]
    subgraph OIM[Orchestrator / OIM host]
        Orch[Orchestrator Ansible]
        HAProxy[HAProxy<br/>:8443 TLS1.3 / :8081 HTTP]
        BS[Boot Service]
        MS[Metadata Service]
        DHCP[CoreDHCP]
    end
    BMC[iDRAC/BMC]
    Node[Provisioned Node]

    TH -- "push layers (tls-verify:false) 🔴" --> Reg
    TH -- "publish s3 http://ip:9000 🔴" --> MinIO
    TH -- "dnf (sslverify may be 0) 🟠" --> Pulp
    IBM -- "build_status.yml endpoint_url=http://ip:9000 🔴" --> Orch
    Orch -- "reconcile (HTTPS 8443 + JWT + CA) 🟢" --> HAProxy
    Orch -- "Redfish (validate_certs:false) 🟠" --> BMC
    BMC --> Node
    Node -- "DHCP/TFTP" --> DHCP
    DHCP -- "ipxe_uri http://ip:8081 🔴" --> Node
    Node -- "GET bootscript HTTP :8081 🔴" --> BS
    Node -- "GET kernel/initrd/rootfs HTTP :9000 🔴" --> MinIO
    Node -- "cloud-init HTTP :8081 🔴" --> MS
```

---

# PART B — WHAT IS INSECURE TODAY

## 5. Exact insecure locations — Image Build Manager (verified in repo)

| # | File | Line(s) | Current (insecure) | Issue |
|---|------|---------|--------------------|-------|
| 1 | `roles/deploy_minio/templates/minio/minio.service.j2` | 13-21 | MinIO runs plain HTTP; no TLS cert / `--certs-dir` | MinIO serves HTTP on `:9000` |
| 2 | `roles/deploy_minio/tasks/main.yml` | 105 | `url: "http://localhost:{{ minio_port }}/minio/health/live"` | HTTP health check |
| 3 | `roles/deploy_minio/templates/s3/s3cfg.j2` | 11-15 | `host_base={{ admin_nic_ip }}:9000`, `use_https=False`, `check_ssl_certificate=False`, `check_ssl_hostname=False` | s3cmd over HTTP, no verify |
| 4 | `roles/deploy_minio/templates/s3/s3cfg.j2` | 5-9 | PowerScale branch sets `check_ssl_certificate=False`, `check_ssl_hostname=False` | TLS not verified even for external S3 |
| 5 | `roles/deploy_minio/vars/main.yml` | 66-71 | `s3_enable_anonymous_access: true` (public-read policy) | unauthenticated artifact download |
| 6 | `roles/deploy_registry/tasks/main.yml` | 68 | `url: "http://localhost:{{ registry_port }}/v2/"` | HTTP health check |
| 7 | `roles/deploy_registry/tasks/main.yml` | 96-101 | `regctl registry set --tls disabled <ip>:5000` | registry client TLS disabled |
| 8 | `roles/deploy_registry/templates/registry/registry.service.j2` | — | registry runs plain HTTP on `:5000` | registry serves HTTP |
| 9 | `roles/build_os_images/templates/images/thrillhouse-compute-config.yaml.j2` | 8, 57 | `from-tls-verify: false`, `tls-verify: false` | build push/pull TLS off |
| 10 | `roles/build_os_images/templates/images/thrillhouse-compute-config.yaml.j2` | 58-61 | `publish type: s3 url: '{{ s3_endpoint }}'` = `http://<ip>:9000` | artifact upload over HTTP |
| 11 | `roles/build_os_images/templates/images/thrillhouse-compute-config.yaml.j2` | 24 | `sslverify = 0` when `repo_ssl_verify=false` | repo TLS optionally off |
| 12 | `roles/build_os_images/tasks/build_image_common_x86_64.yml` | 105-108 | `s3_endpoint = 'http://' + admin_nic_ip + ':9000'` | HTTP endpoint baked into build |
| 13 | `roles/build_os_images/tasks/build_image_common_aarch64.yml` | 106-109 | same as above (ARM) | HTTP endpoint baked into build |
| 14 | `roles/image_build_setup/tasks/load_repo_status.yml` | 98-101 | default `s3_endpoint = 'http://' + admin_nic_ip + ':9000'` | HTTP endpoint default |
| 15 | `roles/build_os_images/templates/build_status.yml.j2` | 41 | `endpoint_url: "{{ s3_endpoint | default('http://' + admin_nic_ip + ':9000') }}"` | HTTP endpoint published downstream |
| 16 | `roles/validate_build_runtime/tasks/powerscale_check.yml` | 32-34 | `uri: url: {{ endpoint_url }}` — reachability check | may skip TLS verify |

## 6. Exact insecure locations — Orchestrator (verified in repo)

| # | File | Line(s) | Current (insecure) | Protocol |
|---|------|---------|--------------------|----------|
| 1 | `roles/deploy_openchami/templates/coredhcp/coredhcp.yaml.j2` | 11 | `ipxe_uri=http://{{ cluster_boot_ip }}:8081/boot-service/bootscript` | HTTP |
| 2 | `roles/provision_common/vars/main.yml` | 98 | `...ds=nocloud;s=http://{{ cluster_boot_ip }}:8081/metadata-service/` | HTTP |
| 3 | `roles/provision_common/templates/metadata_svc/ms-defaults.yaml.j2` | 2 | `base_url: "http://{{ cluster_boot_ip }}:8081/metadata-service"` | HTTP |
| 4 | `roles/provision_common/templates/boot_svc/boot-svc.yaml.j2` | 9 | kernel params add `rd.noverifyssl` when S3 is HTTPS | HTTPS, no verify |
| 5 | `roles/orchestrator_validations/tasks/validate_image.yml` | 182 | `validate_certs: false` (HEAD against S3 boot URL) | HTTPS, no verify |
| 6 | `roles/deploy_openchami/templates/haproxy.cfg.j2` | 23-25 | front end binds `:80` (plain) **and** `:443` TLSv1.3 | HTTP + TLS 1.3 |
| 7 | `roles/idrac_pxe_boot/tasks/main.yml` | 28, 54, 62 | `validate_certs: false` (Redfish to iDRAC) | HTTPS, no verify |
| 8 | `roles/ib_ipv6_config/tasks/publish_smd.yml` | 37 | `validate_certs: false` (SMD publish) | HTTPS, no verify |
| 9 | `plugins/modules/bulk_discover_node_specs.py` | 280-281 | `check_hostname=False; verify_mode=ssl.CERT_NONE` | HTTPS, no verify |
| 10 | `roles/slurm_config/templates/pull_benchmarks.sh.j2` | 85, 90, 105 | `wget --no-check-certificate`, `curl -ksfL` | HTTPS, no verify |
| 11 | `roles/provision_common/templates/hpc_tools/install_ucx.sh.j2` | 44 | `wget --no-check-certificate` (Pulp `:2225`) | HTTPS, no verify |
| 12 | `roles/provision_common/templates/hpc_tools/install_openmpi.sh.j2` | 48 | `wget --no-check-certificate` (Pulp `:2225`) | HTTPS, no verify |

> **Root cause of items 1-3 and 6:** the HAProxy front end exposes boot-service
> and metadata-service on a plain HTTP listener (`:80` → host `:8081`). The API
> listener (`:443` → `:8443`) is already TLS, **but it is TLS 1.3, which iPXE
> cannot speak** (iPXE is TLS 1.2 only). So we cannot simply repoint the existing
> URLs at `:8443` — a dedicated TLS 1.2 boot listener is required.

### 6.1 Why HTTPS can't just be "turned on"

1. **iPXE does not trust our internal Step-CA** — the CA must be embedded at
   build time (`TRUST=`); stock `ipxe.efi`/`undionly.kpxe` reject our cert.
2. **iPXE is TLS 1.2 only** — the HAProxy edge is pinned to TLS 1.3.
3. **RSA + FQDN SAN required** — iPXE is most compatible with RSA leaves whose
   SAN is the OIM FQDN, not a bare IP. Today boot URLs use `{{ cluster_boot_ip }}`.
4. **Clock dependency** — cert `notBefore`/`notAfter` needs a sane RTC; backdate
   `notBefore` + NTP (UDP 123 already open) to absorb skew on freshly racked nodes.
5. **Downstream stages bypass TLS today** — dracut (rootfs) and cloud-init rely
   on `rd.noverifyssl`; removing it requires the CA in the initramfs + image trust
   store.

### 6.2 Why this matters (data-plane exposure)

- The `endpoint_url` in `build_status.yml` is baked into the node boot params.
  If it stays `http://<ip>:9000`, the node downloads the **rootfs over plain
  HTTP** and the Orchestrator is forced to keep `rd.noverifyssl`. **MinIO HTTPS
  is the prerequisite** for removing it.
- A bare-IP `endpoint_url` blocks FQDN-SAN validation (iPXE/dracut need an FQDN).
- `s3_enable_anonymous_access: true` lets any network peer list/download every
  boot artifact — encryption alone does not fix that; a bucket policy or
  pre-signed URLs are also needed.
- The kernel and rootfs transfer without encryption or authentication, so anyone
  on the provisioning network can tamper with the image a node boots, undetected.

---

# PART C — TARGET DESIGN & IMPLEMENTATION

## 7. Target secure boot/build chain (both domains, single root)

```mermaid
flowchart TD
    FW[Node UEFI/BIOS Firmware] --> DT[DHCP / TFTP]
    DT --> IPXE["Custom iPXE<br/>(embedded Step-CA ROOT)"]
    IPXE -->|"HTTPS TLS1.2 FQDN:boot_port<br/>leaf: boot listener"| BS[HAProxy boot listener → Boot Service]
    BS --> ART["iPXE script / kernel / initrd URLs"]
    IPXE -->|"HTTPS FQDN:9000<br/>leaf: MinIO"| S3K[MinIO: kernel + initrd]
    S3K --> DRACUT["Dracut (Step-CA ROOT in initramfs,<br/>NO rd.noverifyssl)"]
    DRACUT -->|"HTTPS FQDN:9000<br/>leaf: MinIO"| S3R[MinIO: rootfs.squashfs]
    S3R --> CI["cloud-init over HTTPS<br/>(datasource = https FQDN, leaf: boot listener)"]
    CI --> DONE[cloud-init done]

    subgraph BUILD[Image Build — all under the same root]
      TH[Thrillhouse] -->|"tls-verify:true, leaf: registry"| REG[OCI Registry :5000 HTTPS]
      TH -->|"https FQDN:9000, leaf: MinIO"| S3R
      TH -->|"sslverify=1 + repo CA"| PULP[Pulp :2225]
    end
```

Every arrow above is verified against **one Step-CA root** embedded in iPXE and
baked into the image trust store.

## 8. Target sequence (what changes vs. today)

```mermaid
sequenceDiagram
    autonumber
    participant Node
    participant iPXE as Custom iPXE (root embedded)
    participant DHCP as CoreDHCP
    participant HAP as HAProxy (NEW :boot_port TLS1.2, boot leaf)
    participant BS as Boot Service
    participant S3 as MinIO/S3 (HTTPS, MinIO leaf)
    participant MS as Metadata Service

    Note over Node,DHCP: DHCP returns an HTTPS FQDN iPXE URL + DNS
    Node->>DHCP: DHCP DISCOVER/REQUEST (UDP 67)
    DHCP-->>Node: lease + ipxe_uri=https://<oim-fqdn>:<boot_port>/boot-service/bootscript
    Node->>DHCP: TFTP GET custom ipxe.efi (UDP 69)
    DHCP-->>Node: custom ipxe.efi (root embedded)

    iPXE->>HAP: GET https bootscript?mac=<MAC> (TLS1.2, cert verified by embedded root) 🟢
    HAP->>BS: proxy to boot-service (internal)
    BS-->>iPXE: iPXE script (HTTPS kernel/initrd URLs, NO rd.noverifyssl)
    iPXE->>S3: GET https://<oim-fqdn>:9000/boot-images/<kernel> 🟢
    iPXE->>S3: GET https://<oim-fqdn>:9000/boot-images/<initrd> 🟢
    iPXE->>Node: boot kernel+initrd
    Node->>S3: GET https://<oim-fqdn>:9000/boot-images/<rootfs> (dracut trusts root) 🟢
    Node->>HAP: GET https metadata-service/... (TLS1.2) 🟢
    HAP->>MS: proxy to metadata-service (internal)
    MS-->>Node: #cloud-config user-data
    Node->>Node: cloud-init done
```

## 9. Certificate design (single root, N leaves) — detailed

### 9.1 Root
- One **Step-CA root** is the cluster trust anchor. It is the only thing embedded
  in iPXE and baked into images. Export it as `step-ca-root.crt` (PEM).
- During **CA rotation**, embed **both current and next** roots in the iPXE build
  so boots don't break mid-rotation; retire the old root after images are rebuilt.

### 9.2 Leaf certs (all issued by that root)
| Leaf | Endpoint | Key | TLS | SAN |
|------|----------|-----|-----|-----|
| boot listener | HAProxy `:<boot_port>` | **RSA 3072/4096** | **TLS 1.2** (iPXE) | OIM **FQDN** (+ short hostname) |
| MinIO S3 | `:9000` | RSA 3072/4096 | HTTPS | **FQDN of the host serving MinIO** |
| OCI registry | `:5000` | RSA 3072/4096 | HTTPS | OIM/IBM FQDN |

- **No bare-IP SAN** as the primary identity — hostname validation needs the FQDN.
- Use an **extended validity window** with a **backdated `notBefore`** to absorb
  RTC skew on freshly racked nodes.
- RSA (not ECDSA) for broadest iPXE compatibility.

## 10. Implementation steps — Image Build Manager

### Step IBM-1 — Certificate for MinIO & registry
Issue RSA leaf certs from the single Step-CA with SAN = the FQDN of the host that
serves MinIO/registry (see Section 13 for split-server). Backdated `notBefore`,
extended validity.

### Step IBM-2 — Serve MinIO over HTTPS
- `roles/deploy_minio/templates/minio/minio.service.j2`: add a `Volume` for the
  certs dir and point MinIO at `--certs-dir` (MinIO auto-enables HTTPS when
  `public.crt`/`private.key` exist there).
- `roles/deploy_minio/tasks/main.yml` (L105): health check →
  `https://<fqdn>:9000/minio/health/live` with CA verification.

### Step IBM-3 — s3cmd over HTTPS
`roles/deploy_minio/templates/s3/s3cfg.j2`:
- MinIO branch (L11-15): `host_base`/`host_bucket=<fqdn>:9000`, `use_https=True`,
  `check_ssl_certificate=True`, `check_ssl_hostname=True`, add
  `ca_certs=<path-to-step-ca-root>`.
- PowerScale branch (L5-9): enable both checks and supply the PowerScale CA (see
  Section 15) instead of hard `False`.

### Step IBM-4 — Serve registry over HTTPS
- `roles/deploy_registry/templates/registry/registry.service.j2`: set
  `REGISTRY_HTTP_TLS_CERTIFICATE` / `REGISTRY_HTTP_TLS_KEY`, mount the leaf.
- Health check (L68) → `https://<fqdn>:5000/v2/` (CA verified).
- regctl (L96-101): drop `--tls disabled`; install the Step-CA root into the OIM
  trust store (`/etc/pki/ca-trust/source/anchors` + `update-ca-trust extract`).

### Step IBM-5 — Thrillhouse build config over HTTPS
`roles/build_os_images/templates/images/thrillhouse-compute-config.yaml.j2`
(and the base-image template):
- `from-tls-verify: false` → `true`; registry `tls-verify: false` → `true`.
- `publish type: s3 url:` resolves to `https://<fqdn>:9000`.
- `sslverify = 0` branch (L24): default `repo_ssl_verify` to **true**, ship repo
  CA (`sslcacert`).

### Step IBM-6 — Make `s3_endpoint` an HTTPS FQDN everywhere
Replace `http://<admin_nic_ip>:9000` with `https://<fqdn>:9000` in:
- `roles/build_os_images/tasks/build_image_common_x86_64.yml` (L105-108)
- `roles/build_os_images/tasks/build_image_common_aarch64.yml` (L106-109)
- `roles/image_build_setup/tasks/load_repo_status.yml` (L98-101)
- `roles/build_os_images/templates/build_status.yml.j2` (L41)

Centralize into one source of truth (e.g. `s3_scheme`/`s3_fqdn`/`s3_port`), and
ensure **DNS resolves the FQDN** for both build and boot.

### Step IBM-7 — Lock down anonymous access
`roles/deploy_minio/vars/main.yml` (L71): `s3_enable_anonymous_access: false`.
Replace the public-read policy templates (`s3-public-read-boot.json.j2`,
`s3-public-read-efi.json.j2`) with an IP-range-restricted policy or pre-signed
URLs so boot artifacts require the provisioning network / signed access even over
HTTPS.

### Step IBM-8 — PowerScale reachability check
`roles/validate_build_runtime/tasks/powerscale_check.yml` (L32-34): verify the
external S3 TLS cert (CA from config) rather than skipping validation.

## 11. Implementation steps — Orchestrator

### Step O-1 — Certificate strategy
Mint the RSA 3072/4096 **boot leaf** from the same Step-CA. SAN = OIM FQDN
(`<cluster_name>.<cluster_domain>`). Backdated `notBefore`, extended validity.
Export the Step-CA root for iPXE + node trust stores. Embed current+next on rotate.

### Step O-2 — Custom iPXE build (new artifact/pipeline)
- Build from a **pinned upstream iPXE commit** (not the old v1.21.1 release).
- Embed the root: `make … TRUST=/path/to/step-ca-root.crt`. Minimal feature set.
- Produce: `ipxe.efi` (x86_64 UEFI), `undionly.kpxe` (legacy BIOS), `ipxe.efi`
  (arm64 if in scope).
- Embedded script:
  ```ipxe
  #!ipxe
  dhcp
  chain https://<oim-fqdn>:<boot_port>/boot-service/bootscript?mac=${net0/mac} || shell
  ```
- Record **commit hash, build flags, SHA-256, SBOM**. Stage where CoreDHCP/TFTP
  serves them (replacing stock coresmd-provided iPXE).

### Step O-3 — Dedicated HAProxy TLS 1.2 boot listener
Add a **new** listener to `roles/deploy_openchami/templates/haproxy.cfg.j2`,
separate from the `:443` TLS 1.3 edge, reusing existing backends:
```haproxy
frontend openchami_boot
  bind :<boot_port> ssl crt /etc/haproxy/certs/boot_rsa.pem \
       ssl-min-ver TLSv1.2 ssl-max-ver TLSv1.2 \
       ciphers ECDHE-RSA-AES128-GCM-SHA256:ECDHE-RSA-AES256-GCM-SHA384
  acl PATH_boot-service     path_beg -i /boot-service/
  acl PATH_metadata-service path_beg -i /metadata-service/
  use_backend boot-service if PATH_boot-service
  use_backend metadata-service if PATH_metadata-service
```
- Keeps the TLS 1.3 API edge untouched; limits TLS 1.2 to provisioning traffic.
- Open `<boot_port>` in `roles/deploy_openchami/vars/main.yml` `tcp_ports`,
  restricted to the provisioning network.
- Stop publishing plain `:80` → `:8081` once validated (keep during pilot).

### Step O-4 — Repoint URLs to HTTPS FQDN
Centralize into `boot_base_url: "https://{{ cluster_name }}.{{ cluster_domain }}:{{ boot_port }}"`, then:

| File | From | To |
|------|------|-----|
| `coredhcp.yaml.j2` (L11) | `ipxe_uri=http://{{ cluster_boot_ip }}:8081/...` | `ipxe_uri={{ boot_base_url }}/boot-service/bootscript` |
| `provision_common/vars/main.yml` (L98) | `s=http://{{ cluster_boot_ip }}:8081/metadata-service/` | `s={{ boot_base_url }}/metadata-service/` |
| `ms-defaults.yaml.j2` (L2) | `base_url: "http://{{ cluster_boot_ip }}:8081/metadata-service"` | `base_url: "{{ boot_base_url }}/metadata-service"` |

Ensure **DNS resolves the OIM FQDN** (provide DNS via DHCP; CoreDNS already runs).

### Step O-5 — Dracut, rootfs, cloud-init trust
- Bake the root into the image/initramfs trust store (done by IBM):
  ```bash
  cp step-ca-root.crt /etc/pki/ca-trust/source/anchors/
  update-ca-trust extract
  ```
  Ensure the CA is inside the **initramfs** for dracut.
- **Remove `rd.noverifyssl`** from `boot-svc.yaml.j2` (L9).
- Move the rootfs URL to HTTPS (depends on IBM MinIO HTTPS).
- Cloud-init datasource points at the HTTPS FQDN (Step O-4).

### Step O-6 — Remove `validate_certs: false` / insecure flags
| File | Change |
|------|--------|
| `orchestrator_validations/tasks/validate_image.yml` (L182) | drop `validate_certs: false`; verify against CA (or pre-signed) |
| `ib_ipv6_config/tasks/publish_smd.yml` (L37) | use CA trust like the shared OpenCHAMI client |
| `plugins/modules/bulk_discover_node_specs.py` (L280-281) | replace `CERT_NONE` with a CA-verified `ssl` context |
| `slurm_config/templates/pull_benchmarks.sh.j2` | drop `--no-check-certificate` / `curl -k`; trust Pulp CA |
| `hpc_tools/install_ucx.sh.j2`, `install_openmpi.sh.j2` | drop `--no-check-certificate`; trust Pulp CA |

> **iDRAC Redfish** (`idrac_pxe_boot/tasks/main.yml`) is a special case: BMC
> certs are vendor/self-signed, out of Step-CA scope. Track separately; only
> remove `validate_certs: false` if a managed BMC cert programme exists.

## 12. Cross-domain dependency / ordering

```mermaid
flowchart TD
    A[IBM-1/2: MinIO HTTPS + Step-CA leaf, FQDN SAN] --> B[IBM-6: build_status.yml endpoint_url=https FQDN]
    B --> C[Orch: boot/rootfs URLs become HTTPS FQDN]
    C --> D[Orch O-5: remove rd.noverifyssl in boot-svc.yaml.j2]
    A --> E[Shared Step-CA ROOT embedded in custom iPXE + baked into image trust store]
    E --> D
```

**Key ordering rule:** MinIO must serve HTTPS with a trusted FQDN cert **before**
the Orchestrator publishes HTTPS rootfs URLs and drops `rd.noverifyssl`. One
shared Step-CA root across both domains.

---

# PART D — NEW DESIGN QUESTIONS

## 13. Split-server topology — IBM and Orchestrator on different hosts; images on a different OIM

> **Question:** "Image Build Manager and Orchestrator can be on two different
> servers (same network, reachable), and images will be present on a different
> OIM. Will the same logic work?"

**Short answer: Yes — and the single-root decision is exactly what makes it
clean.** No change to the trust model is required; only leaf-cert SANs, DNS, and
firewall reachability change.

### 13.1 What actually moves when the domains split

Today both domains run on one OIM with `connection: local`, and MinIO/registry
live on that OIM. In the split topology:

```
Host A (Image Build host / "image OIM")      Host B (Provisioning OIM)
├── Image Build Manager (Ansible)            ├── Orchestrator (Ansible)
├── MinIO S3 :9000  (serves rootfs)          ├── HAProxy boot listener :<boot_port>
├── OCI Registry :5000                       ├── Boot/Metadata Service, SMD, CoreDHCP/DNS
└── leaf cert SAN = Host-A FQDN              └── leaf cert SAN = Host-B (OIM) FQDN
            \                                         /
             \________ one shared Step-CA root ______/
                 (embedded in iPXE, baked in images)
```

The node's boot chain now spans **two hosts**:
- iPXE → **Host B** boot listener (boot leaf, Host-B FQDN)
- dracut/iPXE → **Host A** MinIO for kernel/initrd/rootfs (MinIO leaf, Host-A FQDN)
- cloud-init → **Host B** metadata (boot leaf, Host-B FQDN)

### 13.2 Why one root still covers it

Because trust is anchored on the **root**, not the leaf, iPXE and the image trust
store only need the **one** Step-CA root. The two hosts each get their own leaf
cert (different FQDN SANs) issued by that same root. The chain stays continuous:

```
iPXE (root) → Host-B boot leaf ✔   (same root)
dracut (root) → Host-A MinIO leaf ✔ (same root)
cloud-init (root) → Host-B boot leaf ✔ (same root)
```

This is precisely the scenario where separate CAs would hurt: with two CAs, iPXE
would need both roots and you'd rebuild iPXE/images on either rotation. With one
root, splitting hosts costs **zero** extra trust anchors.

### 13.3 Requirements / prerequisites for the split (checklist)

1. **One Step-CA, reachable by both hosts (or root exported to both).** Either run
   Step-CA centrally and let both hosts request leaves, or run Step-CA on one host
   and export the **root** to the other for leaf issuance/trust. Only the root is
   shared; private keys stay per-host.
2. **Leaf SANs match the serving host's FQDN.** Host-A MinIO leaf SAN = Host-A
   FQDN; Host-B boot leaf SAN = Host-B FQDN. (IBM Step-1 and Orch Step-1 mint from
   the same root but with different SANs.)
3. **DNS resolves both FQDNs** from the provisioning network **and from the nodes**
   (CoreDNS/DHCP must hand out resolvable names for both Host-A and Host-B).
4. **Firewall/routing reachability** on the provisioning network:
   - Nodes → Host-A `:9000` (kernel/initrd/rootfs)
   - Nodes → Host-B `:<boot_port>` (bootscript + metadata)
   - Orchestrator (Host-B) → Host-A `:9000` (validate image reachable)
5. **`build_status.yml` carries Host-A's FQDN** in `endpoint_url`. This is already
   the contract — IBM Step-6 just emits `https://<Host-A-FQDN>:9000`; the
   Orchestrator consumes it unchanged. The Orchestrator must **not** assume MinIO
   is local (it already references by URL, never copies — see Key Point #1).
6. **Clock/NTP** on nodes still required for cert validity (unchanged).

### 13.4 Code touch-points that must stop assuming "local OIM"

| Area | Today | Split change |
|------|-------|--------------|
| `s3_endpoint` default (IBM items 12-15) | `admin_nic_ip` of the local OIM | FQDN of **Host A** (the MinIO host), from config, not `admin_nic_ip` |
| `build_status.yml` `endpoint_url` | local OIM IP | Host-A FQDN (already the contract) |
| Orchestrator `configure_s3_access` | reads `endpoint_url` as-is | **no change** — already URL-driven; just verify it never re-derives a local IP |
| MinIO/registry health checks | `localhost` | run on Host A (local there) — unchanged if IBM runs on Host A |

> **Design note:** keep the Orchestrator strictly URL-driven for S3. Audit for any
> place that reconstructs the S3 host from `cluster_boot_ip`/`admin_nic_ip`
> instead of reading `endpoint_url` from `build_status.yml`. In the split
> topology those are different hosts.

### 13.5 Verdict

Same logic works unchanged in trust terms. The split only adds **operational**
requirements (shared root distribution, two FQDNs in DNS, cross-host firewall
rules, and strictly URL-driven S3 references). This is a strong argument *for* the
single-root decision: it is topology-independent.

---

## 14. Prebuilt images — provisioning images not built by Omnia

> **Question (restated with the hard constraint):** "Prebuilt images are built by
> the user **completely outside Omnia**, with **their own CA / leaf / whatever** —
> an **unknown entity** to us. We **cannot interfere** with their image build and
> we **cannot ask them to bake our Step-CA root** into their images. They give us
> **artifact URLs** (kernel/initrd/rootfs) in the Orchestrator input file
> (`build_status.yml`), and they use **only the Omnia Orchestrator for
> provisioning**. The **only** thing we can take from them is **their CA**, as an
> input to the Orchestrator domain, so the Orchestrator becomes an **HTTPS-aware,
> build-independent** consumer of prebuilt images. Give a smart solution under
> this constraint."

> **This supersedes the earlier "re-host on Omnia MinIO + give them our root"
> idea.** That approach required touching the image / its trust store, which the
> constraint forbids. Under the constraint, **taking the user's CA as an input and
> embedding it is the required path**, not a fallback.

### 14.1 One correction we keep: take the CA **root**, not a leaf

Whatever the user hands us, store and embed the **CA root** (or the issuing
intermediate), **never a single leaf cert**. A leaf identifies one server and
rotates often; a trust anchor must be the long-lived root so the user can rotate
their server leaf without us rebuilding iPXE. If they only have a self-signed
leaf, treat that leaf as the anchor but expect to rebuild iPXE whenever it
changes — call this out as an input-quality requirement (ask for a CA root).

### 14.2 "Prebuilt mode" — the design in one picture

The Orchestrator runs in a **prebuilt mode** (a flag, e.g. `image_source:
prebuilt`) in which it treats the artifact origin as a foreign, HTTPS-only trust
domain and **adapts itself** to it, instead of adapting the image to us.

```mermaid
flowchart LR
    subgraph User[User domain — UNTOUCHED by Omnia]
      UB[User build pipeline<br/>their own CA]
      US[(User S3 / web host<br/>kernel/initrd/rootfs<br/>HTTPS, USER cert)]
      UB --> US
    end
    IN["Orchestrator inputs:<br/>1) build_status.yml (artifact URLs)<br/>2) prebuilt_image_ca (USER CA root) ← the only thing we take"]
    subgraph OIM[Omnia Orchestrator / OIM]
      IPXE["Custom iPXE<br/>embeds: Omnia root (always)<br/>+ USER CA (prebuilt mode)"]
      TRUST["OIM control-node trust store<br/>+= USER CA"]
      BOOT["Boot listener + Metadata<br/>(Omnia Step-CA leaf)"]
    end
    N[Node]
    IN --> IPXE
    IN --> TRUST
    IPXE -->|"HTTPS verify USER cert"| US
    N -->|"kernel/initrd/rootfs (USER CA)"| US
    N -->|"bootscript (Omnia root)"| BOOT
```

**Core idea:** the user's CA is a **single input** that the Orchestrator *fans
out* to exactly two places it controls — (1) the **custom iPXE build** and (2) the
**OIM control-node trust store**. We never touch the image.

### 14.3 Per-leg trust map under the constraint (this is the whole answer)

A prebuilt boot is **not** a single-CA chain — it is deliberately **dual-trust**,
and that is fine because each leg is verified by *the right* CA:

| # | Leg | Server | Server cert signed by | Trust anchor must live in | How we satisfy it (no image interference) |
|---|-----|--------|-----------------------|---------------------------|-------------------------------------------|
| 1 | iPXE → bootscript | Omnia boot listener (OIM) | **Omnia Step-CA** | iPXE binary | Omnia root is **always** embedded ✔ |
| 2 | iPXE → kernel + initrd | **User** S3 (URLs from `build_status.yml`) | **User CA** | iPXE binary | **Embed user CA in the iPXE build** (input) ✔ |
| 3 | dracut → rootfs | **User** S3 | **User CA** | **user image** initramfs | **Already there** — the user built the image, so it already trusts its own CA ✔ (no action, no `rd.noverifyssl`) |
| 4 | Orchestrator pre-flight → artifact URL (`validate_image.yml` HEAD) | User S3 | User CA | **OIM control node** trust store | **Add user CA to OIM trust store** (input) → drop `validate_certs: false` ✔ |
| 5 | cloud-init → Omnia metadata service | Omnia metadata (OIM) | **Omnia Step-CA** | **user image** trust store | ⚠️ the image is unknown to us — see 14.5 |

Legs 1–4 are fully solved by the single input (user CA) plus Omnia's always-present
root. **Only leg 5 is genuinely constrained**, and I treat it honestly below
rather than pretending one input secures everything.

### 14.4 What the Orchestrator does with the user CA (concrete)

Inputs the Orchestrator accepts in prebuilt mode:
- `build_status.yml` — the user's artifact URLs + `endpoint_url` (HTTPS,
  user-hosted). Already the existing contract; **no re-hosting**, we consume URLs.
- `prebuilt_image_ca` — the **user CA root (PEM)**. The *only* trust material we
  take. Support **a list** (multiple CAs / multiple prebuilt sources).
- `image_source: prebuilt` — the mode switch.

Fan-out (automated by the role):
1. **Custom iPXE build** includes the user CA **alongside** the Omnia root:
   `make … TRUST=omnia-step-ca-root.crt,prebuilt_image_ca.crt`. (Legs 1 + 2.)
2. **OIM control-node trust store** gets the user CA
   (`/etc/pki/ca-trust/source/anchors/` + `update-ca-trust extract`) so the
   Orchestrator's own reachability/validation checks verify instead of skipping.
   (Leg 4 — replaces `validate_certs: false` in `validate_image.yml` L182.)
3. **Boot Service config** (`boot-svc.yaml.j2`): **do not** add `rd.noverifyssl`
   for the rootfs — leg 3 is verified end-to-end by the user's own CA inside their
   own image. Omnia simply does not interfere.

Result: the Orchestrator is a **build-independent, HTTPS-respecting** consumer —
it verifies every leg it can reach, using the user CA where the user serves and
the Omnia root where Omnia serves.

### 14.5 Leg 5 (cloud-init → Omnia metadata) — the honest edge case

This is the one leg the single "user CA" input **cannot** secure, because the
*prebuilt image's own trust store* is unknown to us and we cannot modify it, so it
may not trust Omnia's metadata cert. We cannot sign Omnia's metadata leaf with the
user's CA either (we only have their **public** root, not their signing key).
Options, in order of preference — pick one at review:

- **5-A (cleanest): the prebuilt image self-provides cloud-init / ignores Omnia
  metadata.** Many prebuilt/golden images carry their own first-boot config and do
  not consume Omnia's metadata service. If so, **leg 5 does not exist** and the
  design is complete with legs 1–4. Confirm this with the image owner.
- **5-B: scope the metadata leg to a trusted provisioning segment.** For prebuilt
  mode only, serve the metadata/cloud-init datasource over a restricted,
  packet-filtered provisioning VLAN (or an OIM-local address) where tampering is
  mitigated by network isolation rather than TLS. This is a **scoped, documented
  trust gap limited to metadata** — the high-value artifact legs (kernel/initrd/
  rootfs) remain TLS-verified by the user CA. Requires architect sign-off.
- **5-C: runtime CA hand-off (no build interference).** Deliver the Omnia root to
  the *running* node via a channel Omnia controls — e.g. a tiny boot-param /
  bootscript-staged step that writes the Omnia root into the live trust store
  **before** cloud-init's network stage. This is a **runtime** action, not a
  change to their **build**, so it respects the constraint — but it is
  image-OS-dependent and must be validated per image family.

> Do **not** silently fall back to `rd.noverifyssl` for the rootfs to "solve" leg
> 5 — that would weaken the artifact legs that are already secure. Leg 5 is a
> metadata-only concern; keep it scoped.

### 14.6 Is the user CA a "prerequisite" or an "input"? — the precise answer

- It is a **required input / prerequisite to the Orchestrator domain in prebuilt
  mode** (`prebuilt_image_ca`). Without it, legs 2 and 4 cannot be verified and you
  would be forced back to insecure flags.
- We take **their CA root** (not a leaf), and we **bundle it into iPXE** *and*
  install it into the **OIM trust store**. We do **not** ask them to use our CA,
  and we do **not** touch their image.
- The only residual is **leg 5**, resolved by one of 5-A/5-B/5-C above.

### 14.7 Consequences to accept (state these to the architect)

- **iPXE is dual-anchor in prebuilt mode** (Omnia root + user CA). This is the
  deliberate, constraint-driven exception to §1's single-root rule — justified
  because the image origin is a genuinely separate administrative/trust domain
  (exactly §1.3's "independent teams / separate PKI" case).
- **iPXE must be rebuilt when the user CA rotates** (or when a new prebuilt source
  with a new CA is added). Track user-CA validity/rotation as an operational SLA
  input. Supporting a **list** of prebuilt CAs limits rebuild churn.
- **Clock/NTP + FQDN-SAN** still apply to the user's endpoints: their artifact
  URLs should be **FQDNs** (not bare IPs) resolvable by nodes, or iPXE/dracut
  hostname validation against the user cert fails. Capture this as an input
  requirement we hand back to the user.

### 14.8 Recommendation matrix (prebuilt mode)

| Concern | What we take | Where it goes | Secures | Residual |
|---------|--------------|---------------|---------|----------|
| kernel/initrd (leg 2) | user **CA root** | iPXE build | ✅ TLS-verified | iPXE rebuild on user-CA rotation |
| rootfs (leg 3) | nothing | user's own image (already trusts own CA) | ✅ TLS-verified | none |
| OIM pre-flight (leg 4) | user **CA root** | OIM trust store | ✅ `validate_certs` on | none |
| bootscript (leg 1) | — | Omnia root (always in iPXE) | ✅ | none |
| cloud-init/metadata (leg 5) | — | unknown image trust store | ⚠️ pick 5-A / 5-B / 5-C | metadata-only, scoped |

**Bottom line:** under the constraint, the smart solution is a dedicated
**prebuilt mode** where the **user's CA root is a single required input** that the
Orchestrator fans out to the **iPXE build** and the **OIM trust store**; the
rootfs is already covered by the image's own CA; and the only scoped decision left
is the metadata/cloud-init leg (14.5). We never touch their build and never ask
them to adopt our CA.

---

## 15. PowerScale S3 backend (MinIO vs PowerScale)

> **Question:** "IBM has two S3 approaches — MinIO or PowerScale. When creating
> images on PowerScale (creating an S3 bucket there), will the same design work?"

### 15.1 Why PowerScale is different from MinIO

MinIO runs **on the OIM/IBM host**, so we fully control its cert and can hand it a
Step-CA leaf trivially (IBM Step-2). **PowerScale is an external Dell appliance**,
typically owned by the storage team, serving S3 on a **SmartConnect zone FQDN**
with the appliance's own TLS certificate. We do not control its cert the same way,
and its cert is often issued by an enterprise/appliance CA, **not** our Step-CA.

The good news: PowerScale S3 already uses a **SmartConnect FQDN** (not a bare IP),
so the FQDN-SAN requirement for iPXE/dracut is naturally satisfied. The open
question is **which root signs the PowerScale S3 cert.**

### 15.2 Three options, in order of preference

**Option P-A (recommended) — issue a Step-CA leaf for PowerScale's S3 FQDN and
install it on PowerScale.** PowerScale supports importing a **per-access-zone
server certificate** for the S3 service. Mint an RSA leaf from the single Step-CA
with SAN = the SmartConnect S3 zone FQDN, and install it on PowerScale.
- Result: PowerScale serves under the **same root** → single-root chain preserved,
  iPXE/images unchanged.
- Requires: storage-team cooperation to install + rotate the cert; the SmartConnect
  FQDN must match the SAN.

**Option P-B (documented exception) — trust PowerScale's own CA as a second
anchor.** If the storage team will not install a Step-CA leaf (appliance managed
under their own PKI — a legitimate separate-security-zone case per Section 1.3):
- Embed **both** the Omnia Step-CA root (boot listener, metadata) **and** the
  PowerScale CA root (rootfs S3) in iPXE and the image trust store.
- Every PowerScale CA rotation forces an iPXE + image rebuild.
- This is the single justified two-root case in this design; document and accept
  it explicitly.

**Option P-C (not recommended for rootfs) — proxy PowerScale behind the OIM.**
Front PowerScale with an OIM-side HTTPS endpoint (Step-CA leaf) that reverse-proxies
to PowerScale internally. Nodes then only ever see the Step-CA root.
- Preserves single root at the node, but violates Key Point #1 ("images are never
  proxied through the OIM") and adds a bandwidth/latency hop for large rootfs
  transfers. Use only for small artifacts or when P-A/P-B are impossible.

### 15.3 Code impact (same template, different values)

The existing `s3cfg.j2` already has a **PowerScale branch** (IBM items 3-4) and a
PowerScale reachability check (item 16). The design works the same; the branch
just needs the secure values:

| File | Today | PowerScale target |
|------|-------|-------------------|
| `roles/deploy_minio/templates/s3/s3cfg.j2` (L5-9) | `check_ssl_certificate=False`, `check_ssl_hostname=False` | `True`/`True` + `ca_certs=<Step-CA root (P-A) or PowerScale CA (P-B)>` |
| `build_status.yml` `endpoint_url` | — | `https://<smartconnect-s3-fqdn>:<port>` (PowerScale FQDN, not OIM) |
| `roles/validate_build_runtime/tasks/powerscale_check.yml` (L32-34) | reachability only | verify TLS with the chosen CA |
| iPXE / image trust store | 1 root | 1 root (P-A) **or** 2 roots (P-B) |

> Note the overlap with Section 13: PowerScale is inherently a **split-server**
> case — the S3 host (PowerScale) is not the OIM. So the Section 13 requirements
> (FQDN SAN of the serving host, DNS resolvable from nodes, firewall reachability,
> strictly URL-driven `endpoint_url`) all apply to the PowerScale path too.

### 15.4 Verdict

- **With Option P-A, the same single-root design works unchanged** — PowerScale is
  just another leaf under the one root, on a different FQDN (a Section-13 split).
- **Option P-B is the one sanctioned exception** to single-root, justified by the
  separate administrative/security zone of the storage appliance.
- Decide P-A vs P-B with the storage team early — it determines whether iPXE stays
  single-root.

---

# PART E — ROLLOUT, TESTS, OPEN ITEMS

## 16. Combined rollout & test plan

### 16.1 Ordering (must follow dependency in Section 12)
1. Stand up / confirm the single Step-CA; export the root.
2. **IBM first:** deploy MinIO + registry with Step-CA leaves; confirm HTTPS:
   `openssl s_client -connect <fqdn>:9000` and `:5000`.
3. Run a full build; confirm Thrillhouse pushes to registry/S3 over verified TLS.
4. Verify `build_status.yml` `endpoint_url` is `https://<fqdn>:9000`.
5. Build/stage the custom iPXE (root embedded); record checksums/SBOM.
6. **Orchestrator:** add the TLS 1.2 boot listener; repoint URLs to HTTPS FQDN;
   bake the root into images/initramfs; remove `rd.noverifyssl`.
7. End-to-end: node boots kernel/initrd/rootfs over verified HTTPS, cloud-init
   over HTTPS, to `done`.

### 16.2 Test matrix
- **Happy path:** HTTPS boot succeeds (UEFI and legacy BIOS; x86_64 and arm64 if
  in scope).
- **Negative:** invalid cert rejected, wrong-FQDN rejected, expired cert handled,
  RTC clock-skew scenarios, missing CA → operations fail **closed**.
- **Anonymous access denied:** confirm `s3_enable_anonymous_access: false`; the
  restricted bucket policy / pre-signed path still allows node boot.
- **No HTTP remains:** `openssl s_client`, packet capture on the provisioning
  VLAN, and grep for `http://...:8081`, `http://...:9000`, `rd.noverifyssl`.
- **Split-server (Section 13):** both FQDNs resolve + reachable from nodes;
  `endpoint_url` points at the MinIO host, not the OIM.
- **Prebuilt (Section 14):** with `image_source: prebuilt` + `prebuilt_image_ca`,
  the custom iPXE (Omnia root + user CA) boots kernel/initrd from the user's HTTPS
  URL with the cert verified; rootfs verified by the image's own CA (no
  `rd.noverifyssl`); OIM pre-flight verifies (no `validate_certs: false`); leg-5
  metadata handled per the chosen 5-A/5-B/5-C.
- **PowerScale (Section 15):** P-A leaf verified against Step-CA root, or P-B dual
  anchor verified.

### 16.3 Rollback
Keep the HTTP path / `rd.noverifyssl` available behind a flag during the pilot,
then remove it. Keep the plain `:80` → `:8081` boot path until the TLS listener is
validated.

## 17. Key invariants (do not regress)
1. **Images are never proxied through the OIM** — the OIM configures Boot Service
   with S3 URLs; nodes pull kernel/initrd/rootfs directly from S3/MinIO.
   (PowerScale Option P-C is the only sanctioned deviation, small artifacts only.)
2. **SMD is the single identity authority** — MAC→XNAME for both boot and
   cloud-init.
3. **Two trust layers on OpenCHAMI calls** — HTTPS + CA proves the gateway; the
   TokenSmith JWT authorizes.
4. **Desired state ≠ applied state** — only a verified fresh boot (newer than
   `pxe_start_epoch`) with cloud-init `done` proves the node consumed the config.
5. **One root, N leaves** — adding hosts/backends adds leaves, never roots (except
   the documented PowerScale P-B / separate-zone exceptions).

## 18. Open questions / decisions for sign-off
- [ ] **Confirm single Step-CA root** is the cluster anchor, and align the
      OpenCHAMI local-ca with it (or document why they differ).
- [ ] **FQDN strategy** where `admin_nic_ip`/`cluster_boot_ip` are used today —
      guarantee DNS for the OIM + MinIO-host FQDNs on the provisioning network.
- [ ] **Anonymous-access replacement:** IP-range bucket policy vs pre-signed URLs
      (pre-signed is stronger but requires the Orchestrator to mint/refresh URLs).
- [ ] **TLS 1.2 boot listener** security exception (iPXE limitation).
- [ ] **Legacy BIOS** trust root is the iPXE binary itself (TFTP/HTTP chainload);
      rely on checksums/SBOM + trusted staging.
- [ ] **Custom iPXE rebuild** policy on CA rotation and iPXE CVE fixes.
- [ ] **Split-server (Sec 13):** confirm root distribution method + cross-host
      firewall rules + strictly URL-driven S3 references.
- [ ] **Prebuilt images (Sec 14):** approve **prebuilt mode** — take the user CA
      root as a required input (`prebuilt_image_ca`), fan it out to the iPXE build
      + OIM trust store (accepting dual-anchor iPXE), and decide the leg-5
      metadata handling (5-A self-provided / 5-B scoped segment / 5-C runtime CA
      hand-off). No image interference; we never ask them to adopt our CA.
- [ ] **PowerScale (Sec 15):** decide P-A (Step-CA leaf on PowerScale, keeps
      single root) vs P-B (dual anchor) with the storage team.
- [ ] **iDRAC Redfish / BMC certs** out of Step-CA scope — track a managed BMC
      certificate programme separately before removing `validate_certs: false`.
- [ ] **Repo/Pulp CA** availability for dropping `--no-check-certificate` in the
      HPC tool install scripts.
```

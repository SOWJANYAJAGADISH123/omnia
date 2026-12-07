# Orchestrator Provisioning Flow: From S3/MinIO Images to Cloud-init Completion

This document traces the **complete end-to-end flow** of the Omnia Orchestrator
domain, starting from the moment OS images are built and stored in S3/MinIO by
the Image Build Manager, through the entire orchestrator playbook run, until a
physical node has PXE-booted, run cloud-init to completion, and been verified as
successfully provisioned.

Every service-to-service interaction and the protocol/port used for it is
captured.

---

## 1. Components Involved

| Component | Role |
|-----------|------|
| **Image Build Manager (IBM)** | Upstream domain. Builds boot artifacts (kernel, initrd, rootfs) and stores them in S3/MinIO; emits `build_status.yml`. |
| **S3 / MinIO** | Object store holding boot images. Nodes download images directly from here during boot. |
| **Orchestrator (Ansible on OIM)** | Drives the whole lifecycle from `orchestrator.yml`. Reconciles OpenCHAMI desired state, triggers PXE, verifies nodes. |
| **OIM** | Omnia Infrastructure Manager — the controller host running Ansible and all OpenCHAMI containers. |
| **HAProxy Gateway** | TLS front door for OpenCHAMI APIs (`:8443` HTTPS) and boot-service HTTP (`:8081`). |
| **TokenSmith** | Issues short-lived JWT access tokens used for all OpenCHAMI API calls. |
| **SMD** | State Management Database — the identity authority (components, interfaces, groups, hardware inventory). Internal port `27779`. |
| **Boot Service** | Stores boot configurations (kernel/initrd/rootfs URLs + MACs) and serves iPXE boot scripts. |
| **Metadata Service** | Stores cloud-init data (InstanceInfo, groups, ClusterDefaults) served to nodes. |
| **CoreDHCP (+ coresmd / bootloop plugins)** | Serves DHCP, resolves MAC→XNAME via SMD, and points nodes at the iPXE bootscript. |
| **CoreDNS** | DNS resolution inside the cluster (coresmd-aware). |
| **iDRAC (BMC)** | Dell out-of-band controller. Receives Redfish calls to set one-time PXE boot and power-cycle the server. |
| **Provisioned Node** | The physical server being deployed. |
| **iPXE** | Network bootloader chainloaded by the node to fetch and boot the images. |

---

## 2. Protocol & Port Reference

Ports below are taken from the deployed OpenCHAMI firewall configuration
(`roles/deploy_openchami/vars/main.yml`) and the CoreDHCP template
(`roles/deploy_openchami/templates/coredhcp/coredhcp.yaml.j2`).

| From → To | Protocol | Port | Purpose |
|-----------|----------|------|---------|
| Image Build Manager → S3/MinIO | HTTP/HTTPS | 80/443 | Upload kernel, initrd, rootfs |
| Orchestrator → HAProxy (OpenCHAMI API) | HTTPS + JWT + CA | 8443 | SMD, Boot Service, Metadata Service, TokenSmith |
| Orchestrator → iDRAC | HTTPS (Redfish) | 443 | Set PXE boot target + power cycle |
| Node → CoreDHCP (server) | DHCP | UDP 67 | IP assignment / boot params |
| CoreDHCP → Node (client) | DHCP | UDP 68 | DHCP client replies |
| Node → TFTP | TFTP | UDP 69 | Download iPXE bootloader |
| iPXE/CoreDHCP → Boot Service | HTTP | 8081 | Fetch iPXE bootscript (`/boot-service/bootscript`) |
| CoreDHCP / Boot Service → SMD | HTTPS + JWT + CA | 8443 (ext) / 27779 (internal) | Resolve MAC → XNAME |
| Node → Metadata Service | HTTP/HTTPS | 8443 (gateway) | Fetch cloud-init user-data / InstanceInfo |
| Node → S3/MinIO | HTTP/HTTPS | 80/443 | Download kernel, initrd, rootfs |
| Node ↔ OIM | NTP | UDP 123 | Time sync |
| Node ↔ cluster | DNS | 53 | Name resolution (CoreDNS) |
| Orchestrator → Node | SSH | TCP 22 | Post-boot verification |

> The `svc_base_uri` the coresmd plugin uses is
> `https://<cluster>.<domain>:8443`, and the iPXE URI is
> `http://<cluster_boot_ip>:8081/boot-service/bootscript`.

---

## 3. High-Level Component & Protocol Map

```mermaid
flowchart LR
    subgraph Upstream
        IBM[Image Build Manager]
    end

    subgraph Storage
        S3[(S3 / MinIO<br/>boot images)]
    end

    subgraph OIM[OIM Controller Host]
        Orch[Orchestrator<br/>Ansible]
        HAProxy[HAProxy Gateway<br/>:8443 HTTPS / :8081 HTTP]
        TS[TokenSmith]
        SMD[SMD<br/>:27779]
        BS[Boot Service]
        MS[Metadata Service]
        DHCP[CoreDHCP<br/>coresmd + bootloop]
        DNS[CoreDNS]
    end

    subgraph Hardware
        BMC[iDRAC / BMC]
        Node[Provisioned Node]
    end

    IBM -- "PUT images (HTTP/HTTPS)" --> S3
    IBM -- "build_status.yml" --> Orch

    Orch -- "JWT request (HTTPS 8443)" --> TS
    Orch -- "reconcile (HTTPS 8443 + JWT + CA)" --> HAProxy
    HAProxy --> SMD
    HAProxy --> BS
    HAProxy --> MS
    Orch -- "Redfish (HTTPS 443)" --> BMC

    BMC -- "power cycle / PXE" --> Node
    Node -- "DHCP (UDP 67/68)" --> DHCP
    Node -- "TFTP (UDP 69)" --> DHCP
    DHCP -- "MAC→XNAME (HTTPS 8443/27779)" --> SMD
    Node -- "GET bootscript (HTTP 8081)" --> BS
    BS -- "MAC→XNAME" --> SMD
    Node -- "GET kernel/initrd/rootfs (HTTP/HTTPS)" --> S3
    Node -- "GET cloud-init (HTTPS 8443)" --> MS
    MS --> SMD
    Node -- "NTP 123 / DNS 53" --> DNS
    Orch -- "SSH 22 verify" --> Node
```

---

## 4. Full Sequence Diagram (Every Interaction)

```mermaid
sequenceDiagram
    autonumber
    participant IBM as Image Build Manager
    participant S3 as S3/MinIO
    participant Orch as Orchestrator (Ansible)
    participant TS as TokenSmith
    participant SMD as SMD
    participant BS as Boot Service
    participant MS as Metadata Service
    participant DHCP as CoreDHCP
    participant iDRAC as iDRAC (BMC)
    participant Node as Node
    participant iPXE as iPXE

    Note over IBM,S3: Phase 1 — Image Build & Storage (upstream)
    IBM->>S3: PUT /bucket/<kernel> (HTTP/HTTPS)
    IBM->>S3: PUT /bucket/<initrd> (HTTP/HTTPS)
    IBM->>S3: PUT /bucket/<rootfs>.squashfs (HTTP/HTTPS)
    IBM->>IBM: Write build_status.yml<br/>(s3_configurations.endpoint_url + bucket)

    Note over Orch: Phase 2 — orchestrator.yml setup (tags: always)
    Orch->>Orch: orchestrator_setup: resolve paths, OIM group, validate tags
    Orch->>Orch: orchestrator_functional_groups: read pxe_mapping_file.csv
    Orch->>Orch: Generate functional_groups_config.yml
    Orch->>Orch: configure_s3_access: load build_status.yml,<br/>validate overall_status == success
    Orch->>Orch: Set s3_configurations (endpoint_url, bucket=boot-images)

    Note over Orch: Phase 3 — prepare: credentials
    Orch->>Orch: Prompt + Vault-encrypt orchestrator_credentials.yml

    Note over Orch: Phase 4 — deploy: OpenCHAMI on OIM
    Orch->>Orch: podman pull openchami images (local-ca, smd,<br/>boot-service, metadata-service, tokensmith, coresmd, ...)
    Orch->>Orch: Render configs.yaml + coredhcp.yaml
    Orch->>Orch: Start containers behind HAProxy (:8443 / :8081)
    Orch->>Orch: Establish root CA (root_ca.crt)

    Note over Orch,TS: Phase 5 — Authentication
    Orch->>TS: gen_access_token (HTTPS 8443)
    TS-->>Orch: short-lived JWT
    Note right of Orch: JWT + CA used for every OpenCHAMI call

    Note over Orch,MS: Phase 6 — validate-deployment (readiness)
    Orch->>SMD: check_apis (HTTPS 8443 + JWT + CA)
    Orch->>BS: check_apis
    Orch->>MS: check_apis
    Orch->>S3: validate boot artifacts reachable

    Note over Orch,SMD: Phase 7 — provision: identity & SMD reconcile
    Orch->>SMD: GET /hsm/v2/Inventory/Hardware (resolve_identities)
    SMD-->>Orch: Service Tag → XNAME bindings
    Orch->>SMD: POST components (Node / NodeBMC XNAMEs)
    Orch->>SMD: POST EthernetInterfaces (admin + BMC MACs)
    Orch->>SMD: POST groups (functional-group membership)

    Note over Orch,BS: Phase 8 — provision: Boot Service reconcile
    Orch->>Orch: Render boot-svc-<fg>.yaml from boot-svc.yaml.j2
    Note right of Orch: kernel = <s3_base_url>/<kernel><br/>initrd = <s3_base_url>/<initrd><br/>params = root=live:<s3_base_url>/<image> rd.live.ram ...
    Orch->>BS: reconcile_boot_configurations (HTTPS 8443 + JWT + CA)
    BS-->>Orch: boot config stored (keyed by member MACs)

    Note over Orch,MS: Phase 9 — provision: Metadata Service reconcile
    Orch->>Orch: Render cloud-init (ms-group-*.j2 / ci-group-*.j2)
    Note right of Orch: #cloud-config: users, ssh keys, mounts,<br/>packages, image-pull + join scripts
    Orch->>MS: reconcile_cluster_defaults (ssh keys, cluster id)
    Orch->>MS: reconcile_metadata_groups (per-fg cloud-init)
    Orch->>MS: reconcile_instanceinfos (per-XNAME hostname/metadata)
    Orch->>Orch: ochami cloud-init group set (per fg)

    Note over Orch: Phase 10 — validate_provisioning (readback)
    Orch->>SMD: verify_components (expected registration)
    Orch->>BS: list_boot_configurations
    Orch->>MS: read back groups / instanceinfo
    Orch->>Orch: Write provisioning_report.yml

    Note over Orch,iDRAC: Phase 11 — pxeboot: trigger (enable_pxe_boot)
    Orch->>Orch: Record pxe_start_epoch (freshness boundary)
    Orch->>iDRAC: POST DellLCService.GetRemoteServicesAPIStatus (Redfish HTTPS 443)
    iDRAC-->>Orch: LCStatus: ready
    Orch->>iDRAC: idrac_boot: boot_source_override_target=pxe,<br/>mode=uefi, enabled=continuous
    Orch->>iDRAC: redfish_powerstate: ForceRestart / GracefulRestart
    iDRAC->>Node: power cycle → network boot

    Note over Node,iPXE: Phase 12 — DHCP + chainload iPXE
    Node->>DHCP: DHCP DISCOVER (UDP 67)
    DHCP->>Node: DHCP OFFER (UDP 67/68)
    Node->>DHCP: DHCP REQUEST (UDP 67)
    DHCP->>Node: DHCP ACK (IP from admin dynamic_range)
    Node->>DHCP: TFTP GET iPXE bootloader (UDP 69)
    DHCP-->>Node: ipxe.efi
    Node->>iPXE: hand off to iPXE

    Note over iPXE,BS: Phase 13 — Fetch iPXE bootscript
    iPXE->>BS: GET http://<boot_ip>:8081/boot-service/bootscript?mac=<MAC>
    BS->>SMD: resolve MAC → XNAME (HTTPS 8443 / 27779 + JWT + CA)
    SMD-->>BS: XNAME + boot config
    BS-->>iPXE: iPXE script<br/>(kernel/initrd S3 URLs + kernel params)

    Note over iPXE,S3: Phase 14 — Download & boot kernel/initrd
    iPXE->>S3: GET <s3_base_url>/<kernel> (HTTP/HTTPS)
    S3-->>iPXE: kernel
    iPXE->>S3: GET <s3_base_url>/<initrd> (HTTP/HTTPS)
    S3-->>iPXE: initrd
    iPXE->>Node: boot kernel + initrd

    Note over Node,S3: Phase 15 — Fetch rootfs (live image)
    Node->>S3: GET <s3_base_url>/<image> (root=live:..., rd.live.ram)
    S3-->>Node: rootfs.squashfs → loaded into RAM

    Note over Node,MS: Phase 16 — cloud-init metadata fetch
    Node->>DHCP: coresmd resolves node identity (MAC→XNAME)
    DHCP->>SMD: GET component by MAC (HTTPS 8443 + JWT + CA)
    SMD-->>DHCP: XNAME
    Node->>MS: GET instanceinfo + group cloud-init (HTTPS 8443)
    MS->>SMD: resolve XNAME / group membership
    MS-->>Node: merged #cloud-config user-data

    Note over Node: Phase 17 — cloud-init execution
    Node->>Node: cloud-init init (hostname, network)
    Node->>Node: cloud-init config/modules:<br/>users, SSH keys, mounts (NFS/iSCSI),<br/>packages, crictl pull additional images,<br/>k8s/slurm join scripts
    Node->>Node: cloud-init final → status: done

    Note over Orch,Node: Phase 18 — verify_node_registration (SSH)
    Orch->>Orch: pause node_registration_pause_minutes
    Orch->>Node: SSH connect (TCP 22, passwordless root)
    Orch->>Node: run node_boot_status (pxe_start_epoch)
    Node->>Node: read /proc/uptime → boot_epoch
    Node->>Node: assert boot_epoch >= pxe_start_epoch (fresh boot)
    Node->>Node: cloud-init status --long / --format json
    Node-->>Orch: {fresh: true, cloud_init.status: done, state: success}

    Note over Orch: Phase 19 — Reporting
    Orch->>Orch: Clear reprovision_required on verified success
    Orch->>Orch: Write orchestrator_status.yml (status: success)
    Orch->>Orch: Write failed_nodes.json (only failures)
    Note right of Orch: Node successfully provisioned & deployed
```

---

## 5. Phase-by-Phase Narrative

### Phase 1 — Image build & storage (upstream of Orchestrator)
The Image Build Manager builds the kernel, initrd, and rootfs and uploads them to
S3/MinIO over HTTP/HTTPS. It writes `build_status.yml` containing
`s3_configurations.endpoint_url` and `bucket`. The Orchestrator does **not** copy
these images; it only references them by URL.

### Phase 2 — `orchestrator.yml` setup (tag: `always`)
`orchestrator_setup` resolves data paths, creates the `oim` inventory group, and
rejects invalid tag combinations. `orchestrator_functional_groups` parses
`pxe_mapping_file.csv` and generates `functional_groups_config.yml`.
`configure_s3_access` loads `build_status.yml`, asserts `overall_status: success`,
and publishes the `s3_configurations` fact (bucket defaults to `boot-images`).
See <ref_file file="/root/late/omnia/src/orchestrator/roles/orchestrator_common/tasks/configure_s3_access.yml" />.

### Phase 3 — Credentials (`prepare`)
Mandatory credentials (including BMC user/password) are collected and stored in
`orchestrator_credentials.yml`, encrypted with Ansible Vault.

### Phase 4 — Deploy OpenCHAMI (`deploy`)
OpenCHAMI container images are pulled to the OIM with podman and started behind
the HAProxy gateway. CoreDHCP is rendered from
<ref_file file="/root/late/omnia/src/orchestrator/roles/deploy_openchami/templates/coredhcp/coredhcp.yaml.j2" />
with the `coresmd` plugin (`svc_base_uri=https://…:8443`,
`ipxe_uri=http://…:8081/boot-service/bootscript`) and the `bootloop` plugin
(dynamic lease pools).

### Phase 5 — Authentication
`gen_access_token` obtains a short-lived TokenSmith JWT. Every subsequent
OpenCHAMI API call uses HTTPS on `:8443`, carries this JWT, and verifies the
gateway via the root CA.

### Phase 6 — Validate deployment
`check_apis` confirms SMD, Boot Service, and Metadata Service endpoints respond,
and that boot artifacts are reachable.

### Phase 7 — Node identity & SMD reconcile (`provision`)
`openchami_reconcile` resolves each Service Tag to a permanent XNAME from SMD
Hardware Inventory (new servers get the first free Node/NodeBMC XNAME pair), then
reconciles components, Ethernet interfaces (admin + BMC MACs), and group
membership. CSV row position never controls identity.

### Phase 8 — Boot Service reconcile
The boot-service config is rendered from
<ref_file file="/root/late/omnia/src/orchestrator/roles/provision_common/templates/boot_svc/boot-svc.yaml.j2" />.
It embeds the **S3 URLs** for kernel and initrd and sets the kernel params to
`root=live:<s3_base_url>/<image> … rd.live.ram` (adding `rd.noverifyssl` when the
endpoint is HTTPS). The config is reconciled into Boot Service keyed by member
MAC addresses.

### Phase 9 — Metadata Service reconcile
Cloud-init content (users, SSH keys, mounts, package installs, and
Kubernetes/Slurm join logic) is rendered from the `ms-group-*.yaml.j2` templates
and reconciled as ClusterDefaults, per-functional-group metadata groups, and
per-XNAME InstanceInfo.

### Phase 10 — Validate provisioning
Expected SMD registration, boot configurations, groups, and instanceinfo are read
back; `provisioning_report.yml` is written. Nodes whose metadata changed are
flagged `reprovision_required`.

### Phase 11 — PXE boot trigger (`pxeboot`, when `enable_pxe_boot`)
A `pxe_start_epoch` is recorded as the freshness boundary. Over Redfish (HTTPS
443) the Orchestrator checks iDRAC LC status, sets one-time UEFI PXE boot, and
power-cycles the server. See
<ref_file file="/root/late/omnia/src/orchestrator/roles/idrac_pxe_boot/tasks/main.yml" />.

### Phase 12 — DHCP + iPXE chainload
The node broadcasts DHCP (UDP 67/68), receives an IP from the admin dynamic
range, and TFTP-downloads (UDP 69) the iPXE bootloader from CoreDHCP.

### Phase 13 — Fetch iPXE bootscript
iPXE requests `http://<boot_ip>:8081/boot-service/bootscript?mac=<MAC>`. Boot
Service resolves the MAC to an XNAME via SMD and returns an iPXE script pointing
at the S3 kernel/initrd and the kernel params.

### Phase 14 — Download & boot kernel/initrd
iPXE downloads the kernel and initrd **directly from S3/MinIO** (HTTP/HTTPS) and
boots them.

### Phase 15 — Fetch rootfs
The initrd's live-boot logic fetches the rootfs squashfs from S3 (`root=live:…`,
`rd.live.ram`) and loads it into RAM.

### Phase 16 — Cloud-init metadata fetch
cloud-init queries the Metadata Service (via the coresmd MAC→XNAME resolution)
for the merged `#cloud-config` user-data for the node's functional group.

### Phase 17 — Cloud-init execution
cloud-init runs init → config/modules → final: sets hostname, installs SSH keys
and users, configures mounts (NFS/iSCSI), installs packages, `crictl pull`s
additional container images, and runs Kubernetes/Slurm join scripts. It reaches
`status: done`.

### Phase 18 — Node verification
After an optional pause, the Orchestrator SSHes (TCP 22) into each node and runs
the `node_boot_status` module
(<ref_file file="/root/late/omnia/src/orchestrator/plugins/modules/node_boot_status.py" />),
which reads `/proc/uptime` to compute `boot_epoch`, asserts it is newer than
`pxe_start_epoch` (fresh boot), and checks `cloud-init status`. A clean `done`
(or the known benign OpenCHAMI "empty cloud config" warning) is `success`.

### Phase 19 — Reporting
A verified fresh boot clears `reprovision_required`. The Orchestrator writes
`orchestrator_status.yml` (aggregate status), `provisioning_report.yml`, and
`failed_nodes.json` for any failures. The image is now successfully deployed.

---

## 6. Key Points

1. **Images are never proxied through the OIM** — the OIM only configures Boot
   Service with S3 URLs; nodes pull kernel/initrd/rootfs directly from S3/MinIO.
2. **SMD is the single identity authority** — MAC→XNAME resolution happens in SMD
   for both the boot script and cloud-init paths.
3. **Two trust layers on OpenCHAMI calls** — HTTPS + CA proves the gateway;
   the TokenSmith JWT authorizes the request.
4. **Desired state ≠ applied state** — only a verified fresh boot (newer than
   `pxe_start_epoch`) with cloud-init `done` proves a node actually consumed the
   new configuration.

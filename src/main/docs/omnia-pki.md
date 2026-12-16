# Omnia Cluster PKI (main domain)

The main domain owns the single **Omnia Cluster Root CA** of the cluster
(design: `src/docs/omnia-https-single-ca-design.md`,
`src/docs/omnia-https-boot-overview.md`).

- One root CA per cluster, generated **only** by the main domain.
- Every HTTPS server presents a **leaf** certificate issued by that root.
- Every client trusts only the **root**, never a leaf.
- Private keys never leave the host that owns them.

The root CA policy is the same as the former `image_build_manager` `cluster_ca`
role; it is now in `src/main/pki/roles/cluster_ca`.

## 1. Files

| File | Type | Policy |
|------|------|--------|
| `$OMNIA_DATA_PATH/pki/ca/cluster-root-ca.crt` | Root CA (`CA:TRUE`, critical) | RSA 4096, 10 years, `notBefore` = now − 24 h, CN `Omnia Cluster Root CA` |
| `$OMNIA_DATA_PATH/pki/ca/cluster-root-ca.key` | Root private key | `0600` in a `0700` directory; stays on the OIM |
| `/etc/pki/ca-trust/source/anchors/omnia-cluster-ca.crt` | OIM trust anchor | Copy of the root; `update-ca-trust extract` |
| `$OMNIA_DATA_PATH/pki/<name>/<name>.crt` | Leaf (`CA:FALSE`, `serverAuth`) | 5 years, `notBefore` = now − 24 h |
| `$OMNIA_DATA_PATH/pki/<name>/<name>-fullchain.crt` | Leaf + root | Install this on the server |

## 2. Create the root CA

```bash
cd <repo>/src/main
./omnia.sh --setup-pki
```

`./omnia.sh -s` runs the same step. It is idempotent: an existing root is
reused and never regenerated, so issued leaves stay valid. Log:
`/var/log/omnia/main/pki.log`.

## 3. Issue a leaf for an external server (CSR signing)

For appliances that generate their own key (for example OME), sign the
appliance's CSR. The appliance keeps its private key.

```bash
./omnia.sh --sign-csr <name> --csr <file.csr> --san "IP:<ip>[,DNS:<name>]"
```

- `<name>`: output directory under `pki/` (lowercase, digits, `-`, `_`; not `ca`).
- `--san`: comma-separated `IP:` / `DNS:` entries. They are the only SANs in
  the leaf; extensions requested in the CSR are ignored, so a CSR can never
  obtain `CA:TRUE`.
- The CSR signature is checked, and the issued leaf is verified against the
  root (`openssl verify -purpose sslserver`).

## 4. Cleanup

`./omnia.sh --cleanup --all` removes `$OMNIA_DATA_PATH` (including `pki/`) and
the OIM trust anchor. Every leaf issued from the removed root must then be
reissued from the new root.

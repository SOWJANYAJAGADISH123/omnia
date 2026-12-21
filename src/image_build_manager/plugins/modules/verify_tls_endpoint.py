# Copyright 2026 Dell Inc. or its subsidiaries. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Verify the TLS certificate of an external HTTPS entity (for example PowerScale S3)."""

# pylint: disable=import-error,no-name-in-module

from urllib.parse import urlparse

from ansible.module_utils.basic import AnsibleModule
from ansible.module_utils.tls_trust import TlsTrustError, load_trust_material, verify_server

DOCUMENTATION = r"""
---
module: verify_tls_endpoint
short_description: Verify an HTTPS endpoint against a CA or pinned leaf certificate
description:
  - Reads one PEM file on the OIM that holds either a trusted CA certificate or the pinned
    server (leaf) certificate of the external entity. The kind is detected automatically.
  - Performs a TLS handshake and verifies the chain or the exact pinned certificate, the
    validity dates and the IP/hostname subjectAltName before any credential is sent.
  - Verification is never disabled and there is no insecure fallback.
  - Returns the inspected PEM text so that the caller installs that text (never the path
    again) as the trust file of every later client.
options:
  endpoint_url:
    description: HTTPS URL of the external entity. A non-https URL is rejected.
    required: true
    type: str
  ca_cert_path:
    description: Absolute path on the OIM of the CA certificate or the pinned server certificate.
    required: true
    type: str
  entity:
    description: Name used in messages.
    required: false
    type: str
    default: PowerScale
  timeout:
    description: Connect timeout in seconds.
    required: false
    type: int
    default: 15
"""

EXAMPLES = r"""
- name: Verify PowerScale before any S3 credential is used
  verify_tls_endpoint:
    endpoint_url: "https://10.43.3.91:9021"
    ca_cert_path: /root/pscerts/powerscale.crt
"""

RETURN = r"""
kind:
  description: C(ca) or C(leaf).
  type: str
  returned: success
trust_pem:
  description: The inspected PEM certificate text.
  type: str
  returned: success
fingerprint_sha256:
  description: SHA-256 of the pinned leaf (empty for a CA).
  type: str
  returned: success
"""


def main():
    module = AnsibleModule(
        argument_spec={
            "endpoint_url": {"type": "str", "required": True},
            "ca_cert_path": {"type": "str", "required": True},
            "entity": {"type": "str", "required": False, "default": "PowerScale"},
            "timeout": {"type": "int", "required": False, "default": 15},
        },
        supports_check_mode=True,
    )
    entity = module.params["entity"]
    url = urlparse(module.params["endpoint_url"].strip())
    if url.scheme != "https" or not url.hostname:
        module.fail_json(msg=(
            f"{entity}: the endpoint '{module.params['endpoint_url']}' must be an https:// URL. "
            "TLS verification is always on and plain http is not accepted."))
    try:
        port = url.port or 443
    except ValueError:
        module.fail_json(msg=f"{entity}: the endpoint '{module.params['endpoint_url']}' has an invalid port.")
    try:
        material = load_trust_material(module.params["ca_cert_path"], entity)
        verify_server(url.hostname, material, entity, port=port, timeout=module.params["timeout"])
    except TlsTrustError as exc:
        module.fail_json(msg=str(exc))
    for reason in material.skipped:
        module.warn(f"{entity}: ignoring a CA certificate in {material.path} that is {reason}.")
    module.exit_json(
        changed=False,
        kind=material.kind,
        trust_pem=material.cadata,
        fingerprint_sha256=material.leaf_sha256 or "",
        host=url.hostname,
        port=port,
    )


if __name__ == "__main__":
    main()

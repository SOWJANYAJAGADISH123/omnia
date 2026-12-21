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

"""PowerScale S3 is always HTTPS with TLS verification on: CA or pinned leaf certificate.

Covers the input validation, the verify_tls_endpoint module (real handshakes against a local
TLS server with generated certificates), the rendered s3cfg, the pinned-leaf s3cmd wrapper and
the container shim, and that no certificate-check bypass remains in the roles.
"""

# pylint: disable=missing-function-docstring,missing-class-docstring,redefined-outer-name,protected-access,too-few-public-methods,import-error,wrong-import-position

import http.server
import importlib.util
import json
import logging
import shutil
import ssl
import subprocess
import sys
import threading
from pathlib import Path
from unittest import mock

import ansible.module_utils
import jinja2
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
SRC = REPO_ROOT / "src" / "image_build_manager"
MODULE_UTILS = SRC / "plugins" / "module_utils"
if str(MODULE_UTILS) not in ansible.module_utils.__path__:
    ansible.module_utils.__path__.append(str(MODULE_UTILS))

from ansible.module_utils import tls_trust as tls  # noqa: E402
from ansible.module_utils.input_validation.messages import image_build_messages as msg  # noqa: E402
from ansible.module_utils.input_validation.validators import image_build_config_validator as validator  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl CLI required")

HOST = "127.0.0.1"
ROLES = SRC / "roles"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


module = _load("verify_tls_endpoint_ut", SRC / "plugins" / "modules" / "verify_tls_endpoint.py")


def _run(*args):
    subprocess.run(args, check=True, capture_output=True)


def _make_ca(tmp, name):
    key, crt = tmp / f"{name}.key", tmp / f"{name}.crt"
    _run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(crt),
         "-subj", f"/CN={name}", "-days", "30", "-addext", "basicConstraints=critical,CA:TRUE")
    return key, crt


def _make_leaf(tmp, name, ca, san="IP:127.0.0.1", window=None):
    key, csr, crt, ext = (tmp / f"{name}.{e}" for e in ("key", "csr", "crt", "ext"))
    ext.write_text(f"basicConstraints=CA:FALSE\nsubjectAltName={san}\nextendedKeyUsage=serverAuth\n", encoding="utf-8")
    _run("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(csr), "-subj", f"/CN={name}")
    dates = ["-not_before", window[0], "-not_after", window[1]] if window else ["-days", "30"]
    _run("openssl", "x509", "-req", "-in", str(csr), "-CA", str(ca[1]), "-CAkey", str(ca[0]), "-CAcreateserial",
         "-out", str(crt), "-extfile", str(ext), *dates)
    return key, crt


class _Server:
    def __init__(self, key, crt):
        self.requests = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                outer.requests += 1
                self.send_response(403)
                self.end_headers()

            def log_message(self, *_a):
                pass

        self.httpd = http.server.HTTPServer((HOST, 0), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(crt), str(key))
        self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        self.url = f"https://{HOST}:{self.port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture()
def pki(tmp_path):
    ca = _make_ca(tmp_path, "lab-ca")
    leaf = _make_leaf(tmp_path, "powerscale", ca)
    server = _Server(*leaf)
    yield tmp_path, ca, leaf, server
    server.close()


class _Stub:
    def __init__(self, params):
        self.params, self.warnings, self.check_mode = params, [], False

    def warn(self, text):
        self.warnings.append(text)

    def exit_json(self, **kwargs):
        raise SystemExit(("ok", kwargs))

    def fail_json(self, **kwargs):
        raise SystemExit(("fail", kwargs))


def _run_module(monkeypatch, **params):
    stub = _Stub(dict({"entity": "PowerScale", "timeout": 5}, **params))
    monkeypatch.setattr(module, "AnsibleModule", lambda **_k: stub)
    with pytest.raises(SystemExit) as exited:
        module.main()
    return exited.value.code


# ─── Input validation ────────────────────────────────────────────────────────


def _config(**s3):
    return {"s3_configurations": dict({"provider": "powerscale", "endpoint_url": "https://10.0.0.1:9021"}, **s3)}


def _errors(config):
    errors = []
    validator._validate_s3_config(config, errors, logging.getLogger("t"))
    return errors


class TestInputValidation:
    def test_ca_or_leaf_file_is_accepted(self, pki):
        _, ca, leaf, _ = pki
        for path in (ca[1], leaf[1]):
            assert _errors(_config(ca_cert_path=str(path))) == []

    @pytest.mark.parametrize("value", ["", "   ", None])
    def test_the_certificate_is_required_for_powerscale(self, value):
        assert _errors(_config(ca_cert_path=value)) == [msg.S3_CA_CERT_REQUIRED_POWERSCALE_MSG]

    def test_missing_key_is_required(self):
        assert _errors(_config()) == [msg.S3_CA_CERT_REQUIRED_POWERSCALE_MSG]

    def test_relative_missing_and_non_pem_are_rejected(self, tmp_path):
        bogus = tmp_path / "x.crt"
        bogus.write_text("nope", encoding="utf-8")
        for value, text in (("rel.crt", "absolute"), ("/no/such.crt", "does not exist"),
                            (str(bogus), "not a PEM certificate")):
            assert any(text in e for e in _errors(_config(ca_cert_path=value))), value

    def test_plain_http_endpoint_is_rejected(self, pki):
        _, ca, _, _ = pki
        errors = _errors(_config(endpoint_url="http://10.0.0.1:9021", ca_cert_path=str(ca[1])))
        assert errors == [msg.S3_ENDPOINT_NOT_HTTPS_MSG]

    def test_minio_does_not_need_a_certificate(self):
        assert _errors({"s3_configurations": {"provider": "minio", "endpoint_url": ""}}) == []


SCHEMA = json.loads((MODULE_UTILS / "input_validation" / "schema" / "image_build_config.json").read_text("utf-8"))


def _schema_errors(config):
    engine = _load("ibm_validation_engine_ps", MODULE_UTILS / "input_validation" / "core" / "validation_engine.py")
    base = {"repo_manager_output_path": "", "build_image": {"max_parallel": 0, "build_timeout": 7200,
            "force_rebuild": False, "backup_s3_images": False, "repo_ssl_verify": True},
            "functional_groups_source": "catalog", "aarch64_inventory_host_ip": "", "aarch64_ssh_user": "root"}
    errors = []
    engine.schema(dict(base, **config), SCHEMA, "image_build_config.yml", errors, logging.getLogger("t"))
    return errors


class TestSchema:
    def test_powerscale_requires_https_and_a_certificate_path(self):
        ok = {"provider": "powerscale", "endpoint_url": "https://ps:9021", "ca_cert_path": "/x/ca.crt"}
        assert not _schema_errors({"s3_configurations": ok})
        assert _schema_errors({"s3_configurations": dict(ok, endpoint_url="http://ps:9021")})
        assert _schema_errors({"s3_configurations": {k: v for k, v in ok.items() if k != "ca_cert_path"}})
        assert _schema_errors({"s3_configurations": dict(ok, ca_cert_path="")})
        assert _schema_errors({"s3_configurations": dict(ok, ca_cert_path=None)})

    def test_existing_minio_configuration_is_still_valid(self):
        assert not _schema_errors({"s3_configurations": {"provider": "minio", "endpoint_url": ""}})
        assert not _schema_errors({"s3_configurations": {"provider": "minio", "endpoint_url": "", "ca_cert_path": ""}})

    @pytest.mark.parametrize("value", ["", "/x/ca.crt", "relative.crt", None, 5, ["a"]])
    def test_minio_never_evaluates_the_certificate_path(self, value):
        s3 = {"provider": "minio", "endpoint_url": "", "ca_cert_path": value}
        assert not _schema_errors({"s3_configurations": s3})
        assert _errors({"s3_configurations": s3}) == []

    @pytest.mark.parametrize("value", ["", "   ", None, 5, []])
    def test_powerscale_needs_a_non_empty_string_path(self, value):
        s3 = {"provider": "powerscale", "endpoint_url": "https://ps:9021", "ca_cert_path": value}
        assert _schema_errors({"s3_configurations": s3}) or _errors({"s3_configurations": s3})

    def test_the_shipped_input_describes_the_new_input(self):
        text = (SRC / "input" / "image_build_config.yml").read_text(encoding="utf-8")
        assert "ca_cert_path" in text and "pinn" in text and "https://" in text
        data = yaml.safe_load(text)
        assert data["s3_configurations"] == {"provider": "minio", "endpoint_url": "", "ca_cert_path": ""}


# ─── verify_tls_endpoint module (real handshakes) ────────────────────────────


class TestVerifyModule:
    @pytest.mark.parametrize("which", ["ca", "leaf"])
    def test_ca_or_pinned_leaf_verifies_and_returns_the_inspected_pem(self, pki, monkeypatch, which):
        _, ca, leaf, server = pki
        path = (ca if which == "ca" else leaf)[1]
        status, result = _run_module(monkeypatch, endpoint_url=server.url, ca_cert_path=str(path))
        assert status == "ok" and result["kind"] == which
        assert result["trust_pem"].strip() == path.read_text().strip()
        assert (result["fingerprint_sha256"] != "") == (which == "leaf")

    def test_incorrect_ca_and_incorrect_leaf_are_rejected_before_any_request(self, pki, monkeypatch):
        tmp, _, _, server = pki
        other_ca = _make_ca(tmp, "other-ca")
        other_leaf = _make_leaf(tmp, "other", other_ca)
        for path, text in ((other_ca[1], "incorrect Root CA"), (other_leaf[1], "incorrect pinned leaf")):
            status, result = _run_module(monkeypatch, endpoint_url=server.url, ca_cert_path=str(path))
            assert status == "fail" and "PowerScale" in result["msg"] and text in result["msg"]
        assert server.requests == 0

    def test_san_mismatch_expired_and_replaced_certificates(self, pki, monkeypatch):
        tmp, ca, leaf, _ = pki
        wrong_san = _Server(*_make_leaf(tmp, "wrongsan", ca, san="IP:10.9.9.9"))
        try:
            status, result = _run_module(monkeypatch, endpoint_url=wrong_san.url, ca_cert_path=str(ca[1]))
            assert status == "fail" and "IP SAN mismatch" in result["msg"]
            status, result = _run_module(monkeypatch, endpoint_url=wrong_san.url, ca_cert_path=str(leaf[1]))
            assert status == "fail" and "incorrect pinned leaf" in result["msg"]
        finally:
            wrong_san.close()
        old = _make_leaf(tmp, "old", ca, window=("20200101000000Z", "20200102000000Z"))
        status, result = _run_module(monkeypatch, endpoint_url="https://127.0.0.1:1", ca_cert_path=str(old[1]))
        assert status == "fail" and "has expired" in result["msg"]

    def test_plain_http_missing_and_invalid_inputs_fail(self, pki, monkeypatch):
        _, ca, _, server = pki
        status, result = _run_module(monkeypatch, endpoint_url=server.url.replace("https", "http"), ca_cert_path=str(ca[1]))
        assert status == "fail" and "https://" in result["msg"]
        status, result = _run_module(monkeypatch, endpoint_url=server.url, ca_cert_path="/no/such.crt")
        assert status == "fail" and "not found" in result["msg"]

    def test_the_module_is_wired_before_any_credential(self):
        for rel in ("validate_build_runtime/tasks/powerscale_check.yml", "deploy_minio/tasks/main.yml",
                    "build_os_images/tasks/build_image_common_x86_64.yml",
                    "build_os_images/tasks/build_image_common_aarch64.yml"):
            text = (ROLES / rel).read_text(encoding="utf-8")
            assert "verify_tls_endpoint" in text and "s3_configurations.ca_cert_path" in text, rel


# ─── Rendered files, wrapper and shim ────────────────────────────────────────


def _render(name, **ctx):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROLES / "deploy_minio" / "templates" / "s3")))
    env.filters["regex_replace"] = lambda v, p, r="": __import__("re").sub(p, r, v)
    return env.get_template(name).render(**ctx)


class TestRenderedFiles:
    def test_s3cfg_for_powerscale_verifies_with_the_installed_trust_file(self):
        cfg = _render("s3cfg.j2", storage_backend="powerscale", s3_access_id="a", s3_secret_key="b",
                      s3_configurations={"endpoint_url": "https://10.43.3.91:9021"},
                      powerscale_trust_pem="/share/s3/powerscale-trust.pem")
        assert "host_base = 10.43.3.91:9021" in cfg and "use_https = True" in cfg
        assert "check_ssl_certificate = True" in cfg and "check_ssl_hostname = True" in cfg
        assert "ca_certs_file = /share/s3/powerscale-trust.pem" in cfg
        assert "check_ssl_certificate = False" not in cfg and "check_ssl_hostname = False" not in cfg

    def test_no_certificate_check_bypass_remains_for_powerscale(self):
        for path in (ROLES / "validate_build_runtime" / "tasks" / "powerscale_check.yml",
                     ROLES / "deploy_minio" / "templates" / "s3" / "s3cfg.j2"):
            text = path.read_text(encoding="utf-8")
            assert "validate_certs: false" not in text and "check_ssl_certificate = False" not in text
        assert not (ROLES / "validate_build_runtime" / "tasks" / "powerscale_check.yml").read_text().count("uri:")

    def test_the_container_uses_the_powerscale_trust_only_for_powerscale(self):
        for arch in ("x86_64", "aarch64"):
            compute = (ROLES / "build_os_images" / "tasks" / f"build_compute_image_{arch}.yml").read_text("utf-8")
            assert "{{ aws_ca_bundle_env }}" in compute and "{{ powerscale_tls_mounts }}" in compute
            assert "AWS_CA_BUNDLE={{ host_ca_bundle }}" not in compute


SYSTEM_PYTHON = "/usr/bin/python3"


def _s3cmd_script():
    return Path("/usr/bin/s3cmd")


def _s3cmd_usable():
    if not _s3cmd_script().exists() or not Path(SYSTEM_PYTHON).exists():
        return False
    return subprocess.run([SYSTEM_PYTHON, "-c", "import S3"], capture_output=True, check=False).returncode == 0


class TestPinnedLeafClients:
    def _cfg(self, tmp, trust, port):
        cfg = tmp / "s3cfg"
        cfg.write_text(f"[default]\naccess_key = A\nsecret_key = B\nhost_base = {HOST}:{port}\n"
                       f"host_bucket = {HOST}:{port}\nuse_https = True\ncheck_ssl_certificate = True\n"
                       f"check_ssl_hostname = True\nca_certs_file = {trust}\n", encoding="utf-8")
        return cfg

    @pytest.mark.skipif(not _s3cmd_usable(), reason="s3cmd not installed for the system python")
    def test_wrapper_pins_the_leaf_and_rejects_another_certificate(self, pki):
        tmp, ca, leaf, server = pki
        trust = tmp / "trust.pem"
        trust.write_text(leaf[1].read_text(), encoding="utf-8")
        wrapper = tmp / "s3cmd-wrapper"
        wrapper.write_text(_render("s3cmd_pinned.j2", powerscale_trust_pem=str(trust)), encoding="utf-8")
        run = lambda cfg: subprocess.run([SYSTEM_PYTHON, str(wrapper), "-c", str(cfg), "ls"],  # noqa: E731
                                         capture_output=True, text=True, check=False)
        stock = subprocess.run([SYSTEM_PYTHON, str(_s3cmd_script()), "-c", str(self._cfg(tmp, trust, server.port)), "ls"],
                               capture_output=True, text=True, check=False)
        assert "SSL certificate verification failure" in stock.stdout + stock.stderr
        pinned = run(self._cfg(tmp, trust, server.port))
        assert "SSL certificate verification failure" not in pinned.stdout + pinned.stderr
        other = _make_leaf(tmp, "other", ca)
        wrong = tmp / "wrong.pem"
        wrong.write_text(other[1].read_text(), encoding="utf-8")
        wrapper.write_text(_render("s3cmd_pinned.j2", powerscale_trust_pem=str(wrong)), encoding="utf-8")
        rejected = run(self._cfg(tmp, wrong, server.port))
        assert "SSL certificate verification failure" in rejected.stdout + rejected.stderr

    def test_container_shim_trusts_only_the_powerscale_file_as_an_anchor(self, pki):
        tmp, _, leaf, server = pki
        trust = tmp / "container-trust.pem"
        trust.write_text(leaf[1].read_text(), encoding="utf-8")
        shim_dir = tmp / "shim"
        shim_dir.mkdir()
        (shim_dir / "sitecustomize.py").write_text(
            _render("sitecustomize_pinned.py.j2", powerscale_container_trust_pem=str(trust)), encoding="utf-8")
        probe = ("import socket, ssl, sys\n"
                 "ctx = ssl.create_default_context(cafile=sys.argv[1])\n"
                 f"with socket.create_connection(('{HOST}', {server.port}), timeout=5) as s:\n"
                 f"    with ctx.wrap_socket(s, server_hostname='{HOST}') as t:\n"
                 "        print('VERIFIED')\n")
        env = {"PYTHONPATH": str(shim_dir), "PATH": "/usr/bin"}
        shimmed = subprocess.run([sys.executable, "-c", probe, str(trust)], capture_output=True, text=True, env=env, check=False)
        assert "VERIFIED" in shimmed.stdout, shimmed.stderr
        plain = subprocess.run([sys.executable, "-c", probe, str(trust)], capture_output=True, text=True,
                               env={"PATH": "/usr/bin"}, check=False)
        assert "VERIFIED" not in plain.stdout
        other = tmp / "other-trust.pem"
        other.write_text(leaf[1].read_text(), encoding="utf-8")
        not_the_powerscale_file = subprocess.run([sys.executable, "-c", probe, str(other)], capture_output=True,
                                                 text=True, env=env, check=False)
        assert "VERIFIED" not in not_the_powerscale_file.stdout


class TestHelperParity:
    def test_the_shared_helper_is_identical_to_the_discovery_copy(self):
        discovery = REPO_ROOT / "src" / "discovery" / "plugins" / "module_utils" / "tls_trust.py"
        if not discovery.exists():
            pytest.skip("discovery domain not present")
        assert (MODULE_UTILS / "tls_trust.py").read_text("utf-8") == discovery.read_text("utf-8")

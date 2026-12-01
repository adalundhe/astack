"""Comprehensive tests for lib/astack_tls.py (corporate CA, Zscaler strict-X509, truststore, subprocess env, doctor)."""
from __future__ import annotations

import http.server
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock
from urllib import error as urllib_error
from urllib import request as urllib_request

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "lib"
BIN = ROOT / "bin"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

import astack_tls  # noqa: E402

_TLS_ENV_KEYS = (
    "ASTACK_CA_BUNDLE",
    "ASTACK_EXTRA_CA_CERTS",
    "ASTACK_TLS_STRICT",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "UV_SYSTEM_CERTS",
    "GIT_SSL_CAINFO",
    "PIP_CERT",
)

_DUMMY_PEM = (
    "-----BEGIN CERTIFICATE-----\n"
    "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAtestdummydata\n"
    "-----END CERTIFICATE-----\n"
)


def _clean_tls_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _TLS_ENV_KEYS}
    if extra:
        env.update(extra)
    return env


def _loopback_sockets_allowed() -> bool:
    try:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        cli = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        cli.settimeout(0.5)
        cli.connect(("127.0.0.1", port))
        cli.close()
        srv.close()
        return True
    except OSError:
        return False


def _generate_ca_and_leaf(work_dir: Path, *, strict_compliant_ca: bool) -> tuple[Path, Path, Path]:
    """Generate a real root CA + leaf cert for 127.0.0.1 via openssl CLI.

    When `strict_compliant_ca=False`, mimics legacy Zscaler/corporate proxy CAs where
    `basicConstraints = CA:TRUE` is NOT marked `critical` (rejected by Python 3.13+
    `VERIFY_X509_STRICT`).
    """
    prefix = "rfc5280" if strict_compliant_ca else "zscaler_legacy"
    ca_key = work_dir / f"{prefix}_ca.key"
    ca_cert = work_dir / f"{prefix}_ca.pem"
    ca_ext = work_dir / f"{prefix}_ca.cnf"
    leaf_key = work_dir / f"{prefix}_leaf.key"
    leaf_csr = work_dir / f"{prefix}_leaf.csr"
    leaf_cert = work_dir / f"{prefix}_leaf.pem"
    leaf_ext = work_dir / f"{prefix}_leaf.ext"

    if strict_compliant_ca:
        ca_ext_body = (
            "[req]\n"
            "distinguished_name = dn\n"
            "x509_extensions = v3_ca\n"
            "prompt = no\n"
            "[dn]\n"
            "CN = Astack Test Strict Corporate Root CA\n"
            "[v3_ca]\n"
            "subjectKeyIdentifier = hash\n"
            "authorityKeyIdentifier = keyid:always,issuer\n"
            "basicConstraints = critical, CA:true\n"
            "keyUsage = critical, keyCertSign, cRLSign\n"
        )
    else:
        ca_ext_body = (
            "[req]\n"
            "distinguished_name = dn\n"
            "x509_extensions = v3_ca\n"
            "prompt = no\n"
            "[dn]\n"
            "CN = Astack Test Legacy Proxy Root CA\n"
            "[v3_ca]\n"
            "subjectKeyIdentifier = hash\n"
            "basicConstraints = CA:true\n"
        )
    ca_ext.write_text(ca_ext_body, encoding="utf-8")

    leaf_ext.write_text(
        "basicConstraints = CA:FALSE\n"
        "subjectKeyIdentifier = hash\n"
        "authorityKeyIdentifier = keyid,issuer\n"
        "keyUsage = critical, digitalSignature, keyEncipherment\n"
        "extendedKeyUsage = serverAuth\n"
        "subjectAltName = IP:127.0.0.1, DNS:localhost\n",
        encoding="utf-8",
    )

    def _run_ssl(args: list[str]) -> None:
        proc = subprocess.run(args, capture_output=True, text=True, cwd=work_dir)
        if proc.returncode != 0:
            raise RuntimeError(f"openssl failed ({args}): {proc.stderr}")

    _run_ssl([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(ca_key), "-out", str(ca_cert),
        "-days", "2", "-config", str(ca_ext), "-extensions", "v3_ca",
    ])
    _run_ssl([
        "openssl", "req", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(leaf_key), "-out", str(leaf_csr),
        "-subj", "/CN=127.0.0.1",
    ])
    _run_ssl([
        "openssl", "x509", "-req", "-in", str(leaf_csr),
        "-CA", str(ca_cert), "-CAkey", str(ca_key), "-CAcreateserial",
        "-out", str(leaf_cert), "-days", "2", "-extfile", str(leaf_ext),
    ])
    return ca_cert, leaf_cert, leaf_key


def _memory_tls_handshake(
    client_ctx: ssl.SSLContext,
    server_cert: Path,
    server_key: Path,
    *,
    server_hostname: str = "127.0.0.1",
) -> None:
    """Perform a 100% real OpenSSL TLS handshake over in-memory BIOs (no socket bind required)."""
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(certfile=str(server_cert), keyfile=str(server_key))

    c_in, c_out = ssl.MemoryBIO(), ssl.MemoryBIO()
    s_in, s_out = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = client_ctx.wrap_bio(c_in, c_out, server_side=False, server_hostname=server_hostname)
    server = server_ctx.wrap_bio(s_in, s_out, server_side=True)

    c_done = False
    s_done = False
    for _ in range(32):
        if not c_done:
            try:
                client.do_handshake()
                c_done = True
            except ssl.SSLWantReadError:
                pass
        data = c_out.read()
        if data:
            s_in.write(data)
        if not s_done:
            try:
                server.do_handshake()
                s_done = True
            except ssl.SSLWantReadError:
                pass
        data = s_out.read()
        if data:
            c_in.write(data)
        if c_done and s_done:
            return
    raise AssertionError("in-memory TLS handshake did not complete")


class TLSUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="astack-tls-test-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.no_settings = self.dir / "nonexistent-settings.json"

    def _write_pem(self, name: str) -> Path:
        p = self.dir / name
        p.write_text(_DUMMY_PEM, encoding="utf-8")
        return p

    def test_ca_bundle_precedence_and_linux_distro_replacement(self) -> None:
        p_astack = self._write_pem("astack.pem")
        p_settings = self._write_pem("settings_ca.pem")
        p_ssl = self._write_pem("ssl.pem")
        p_req = self._write_pem("req.pem")
        p_curl = self._write_pem("curl.pem")

        settings_file = self.dir / "settings.json"
        settings_file.write_text(json.dumps({"tls": {"ca_bundle": str(p_settings)}}), encoding="utf-8")

        # 1. ASTACK_CA_BUNDLE beats everything
        cfg1 = astack_tls.resolve_tls_config(
            settings_path=settings_file,
            environ={
                "ASTACK_CA_BUNDLE": str(p_astack),
                "SSL_CERT_FILE": str(p_ssl),
                "REQUESTS_CA_BUNDLE": str(p_req),
                "CURL_CA_BUNDLE": str(p_curl),
            },
        )
        self.assertEqual(cfg1.ca_bundle, p_astack)
        self.assertEqual(cfg1.ca_bundle_source, "ASTACK_CA_BUNDLE")

        # 2. settings:tls.ca_bundle beats SSL_CERT_FILE / REQUESTS_CA_BUNDLE / CURL_CA_BUNDLE
        cfg2 = astack_tls.resolve_tls_config(
            settings_path=settings_file,
            environ={
                "SSL_CERT_FILE": str(p_ssl),
                "REQUESTS_CA_BUNDLE": str(p_req),
                "CURL_CA_BUNDLE": str(p_curl),
            },
        )
        self.assertEqual(cfg2.ca_bundle, p_settings)
        self.assertEqual(cfg2.ca_bundle_source, "settings:tls.ca_bundle")

        # 3. SSL_CERT_FILE > REQUESTS_CA_BUNDLE > CURL_CA_BUNDLE
        cfg3 = astack_tls.resolve_tls_config(
            settings_path=self.no_settings,
            environ={
                "SSL_CERT_FILE": str(p_ssl),
                "REQUESTS_CA_BUNDLE": str(p_req),
                "CURL_CA_BUNDLE": str(p_curl),
            },
        )
        self.assertEqual(cfg3.ca_bundle, p_ssl)
        self.assertEqual(cfg3.ca_bundle_source, "SSL_CERT_FILE")

        cfg4 = astack_tls.resolve_tls_config(
            settings_path=self.no_settings,
            environ={"REQUESTS_CA_BUNDLE": str(p_req), "CURL_CA_BUNDLE": str(p_curl)},
        )
        self.assertEqual(cfg4.ca_bundle, p_req)
        self.assertEqual(cfg4.ca_bundle_source, "REQUESTS_CA_BUNDLE")

        cfg5 = astack_tls.resolve_tls_config(
            settings_path=self.no_settings,
            environ={"CURL_CA_BUNDLE": str(p_curl)},
        )
        self.assertEqual(cfg5.ca_bundle, p_curl)
        self.assertEqual(cfg5.ca_bundle_source, "CURL_CA_BUNDLE")

        # 4. Linux distro replacement replaces base store directly (NEVER merges with stale certifi)
        distro_pem = self._write_pem("ca-certificates.crt")
        fake_dvp = ssl.DefaultVerifyPaths(
            cafile=None,
            capath=None,
            openssl_cafile_env="SSL_CERT_FILE",
            openssl_cafile="/opt/uv/python/ssl/cert.pem",
            openssl_capath_env="SSL_CERT_DIR",
            openssl_capath="/opt/uv/python/ssl/certs",
        )
        with mock.patch.object(astack_tls, "_import_truststore", return_value=None), \
                mock.patch.object(sys, "platform", "linux"), \
                mock.patch.object(ssl, "get_default_verify_paths", return_value=fake_dvp), \
                mock.patch.object(astack_tls, "LINUX_DISTRO_CA_BUNDLES", (str(distro_pem),)):
            cfg_linux = astack_tls.resolve_tls_config(settings_path=self.no_settings, environ={})
            self.assertEqual(cfg_linux.ca_bundle, distro_pem)
            self.assertEqual(cfg_linux.ca_bundle_source, "linux-distro")

            fake_ctx = mock.MagicMock(spec=ssl.SSLContext)
            fake_ctx.verify_flags = 0
            with mock.patch.object(ssl, "create_default_context", return_value=fake_ctx) as m_create:
                astack_tls.build_ssl_context(settings_path=self.no_settings, environ={})
                m_create.assert_called_once_with(purpose=ssl.Purpose.SERVER_AUTH, cafile=str(distro_pem))
                fake_ctx.load_verify_locations.assert_not_called()

        # 5. Default fallback when no overrides and no truststore
        with mock.patch.object(astack_tls, "_import_truststore", return_value=None), \
                mock.patch.object(sys, "platform", "darwin"):
            cfg_def = astack_tls.resolve_tls_config(settings_path=self.no_settings, environ={})
            self.assertIsNone(cfg_def.ca_bundle)
            self.assertEqual(cfg_def.ca_bundle_source, "openssl-default")
            self.assertTrue(cfg_def.strict_x509)
            self.assertEqual(cfg_def.strict_x509_source, "default")

    def test_additive_extra_ca_certs_deduplicated_and_layered(self) -> None:
        p1 = self._write_pem("extra1.pem")
        p2 = self._write_pem("extra2.pem")
        p3 = self._write_pem("extra3.pem")
        p4 = self._write_pem("node_extra.pem")

        settings_file = self.dir / "settings.json"
        settings_file.write_text(
            json.dumps({"tls": {"extra_ca_certs": [str(p2), str(p3)]}}),
            encoding="utf-8",
        )

        env = {
            "ASTACK_EXTRA_CA_CERTS": f"{p1}{os.pathsep}{os.pathsep}{p2}",
            "NODE_EXTRA_CA_CERTS": str(p4),
        }
        cfg = astack_tls.resolve_tls_config(settings_path=settings_file, environ=env)
        # p2 deduplicated keeping first occurrence order: p1, p2, p3, p4
        self.assertEqual(cfg.extra_ca_certs, (p1, p2, p3, p4))
        self.assertEqual(
            [src for src, _ in cfg.extra_ca_sources],
            ["ASTACK_EXTRA_CA_CERTS", "ASTACK_EXTRA_CA_CERTS", "settings:tls.extra_ca_certs", "NODE_EXTRA_CA_CERTS"],
        )

        # Single-string settings.json tls.extra_ca_certs also accepted
        settings_single = self.dir / "settings-single.json"
        settings_single.write_text(json.dumps({"tls": {"extra_ca_certs": str(p3)}}), encoding="utf-8")
        cfg_single = astack_tls.resolve_tls_config(settings_path=settings_single, environ={})
        self.assertEqual(cfg_single.extra_ca_certs, (p3,))

        # Verify build_ssl_context layers each extra CA onto the base context
        fake_ctx = mock.MagicMock(spec=ssl.SSLContext)
        fake_ctx.verify_flags = 0
        with mock.patch.object(astack_tls, "_import_truststore", return_value=None), \
                mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(ssl, "create_default_context", return_value=fake_ctx):
            astack_tls.build_ssl_context(settings_path=settings_file, environ=env)
            self.assertEqual(
                [call.kwargs["cafile"] for call in fake_ctx.load_verify_locations.call_args_list],
                [str(p1), str(p2), str(p3), str(p4)],
            )
            self.assertEqual(fake_ctx.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(fake_ctx.check_hostname)

    def test_fail_closed_validation_errors(self) -> None:
        missing = self.dir / "missing.pem"
        empty_file = self.dir / "empty.pem"
        empty_file.write_text("   \n", encoding="utf-8")
        not_pem = self.dir / "not_pem.txt"
        not_pem.write_text("hello world not a cert\n", encoding="utf-8")
        subdir = self.dir / "adir"
        subdir.mkdir()

        # Missing / dir / empty / non-PEM on ca_bundle
        for bad_path, expected_word in (
            (missing, "does not exist"),
            (subdir, "not a regular file"),
            (empty_file, "empty"),
            (not_pem, "PEM certificate"),
        ):
            with self.assertRaises(astack_tls.TLSConfigError) as cm:
                astack_tls.resolve_tls_config(
                    settings_path=self.no_settings,
                    environ={"ASTACK_CA_BUNDLE": str(bad_path)},
                )
            self.assertIn("ASTACK_CA_BUNDLE", str(cm.exception))
            self.assertIn(expected_word, str(cm.exception))

        # Blank segments only in ASTACK_EXTRA_CA_CERTS
        for raw_val in (os.pathsep * 3, "   "):
            with self.assertRaises(astack_tls.TLSConfigError):
                astack_tls.resolve_tls_config(
                    settings_path=self.no_settings,
                    environ={"ASTACK_EXTRA_CA_CERTS": raw_val},
                )

        # Missing NODE_EXTRA_CA_CERTS
        with self.assertRaises(astack_tls.TLSConfigError) as cm_node:
            astack_tls.resolve_tls_config(
                settings_path=self.no_settings,
                environ={"NODE_EXTRA_CA_CERTS": str(missing)},
            )
        self.assertIn("NODE_EXTRA_CA_CERTS", str(cm_node.exception))

        # Invalid ASTACK_TLS_STRICT
        with self.assertRaises(astack_tls.TLSConfigError):
            astack_tls.resolve_tls_config(
                settings_path=self.no_settings,
                environ={"ASTACK_TLS_STRICT": "maybe"},
            )

        # Invalid settings.json schemas (unknown keys including insecure/verify, wrong types, malformed JSON)
        bad_payloads = [
            "{not valid json",
            json.dumps(["not", "an", "object"]),
            json.dumps({"tls": "not-a-dict"}),
            json.dumps({"tls": {"insecure": True}}),
            json.dumps({"tls": {"verify": False}}),
            json.dumps({"tls": {"strict_x509": 0}}),
            json.dumps({"tls": {"strict_x509": "false"}}),
            json.dumps({"tls": {"use_system_trust_store": 1}}),
            json.dumps({"tls": {"ca_bundle": ""}}),
            json.dumps({"tls": {"ca_bundle": 42}}),
            json.dumps({"tls": {"extra_ca_certs": ""}}),
            json.dumps({"tls": {"extra_ca_certs": [""]}}),
            json.dumps({"tls": {"extra_ca_certs": 123}}),
        ]
        for idx, raw_json in enumerate(bad_payloads):
            sp = self.dir / f"bad_settings_{idx}.json"
            sp.write_text(raw_json, encoding="utf-8")
            with self.assertRaises(astack_tls.TLSConfigError, msg=f"expected TLSConfigError for {raw_json}"):
                astack_tls.resolve_tls_config(settings_path=sp, environ={})

    def test_truststore_auto_selection_without_inject_and_bypass_rules(self) -> None:
        fake_ts_ctx = mock.MagicMock(spec=ssl.SSLContext)
        fake_ts_ctx.verify_flags = getattr(ssl, "VERIFY_X509_STRICT", 0)
        fake_ts = types.SimpleNamespace(
            SSLContext=mock.MagicMock(return_value=fake_ts_ctx),
            inject_into_ssl=mock.MagicMock(side_effect=AssertionError("inject_into_ssl must NEVER be called")),
        )
        extra_pem = self._write_pem("extra.pem")
        bundle_pem = self._write_pem("bundle.pem")

        with mock.patch.object(astack_tls, "_import_truststore", return_value=fake_ts), \
                mock.patch.object(sys, "version_info", (3, 12, 0)):
            # 1. Default config on Python >= 3.10 selects truststore.SSLContext without inject_into_ssl
            cfg = astack_tls.resolve_tls_config(settings_path=self.no_settings, environ={})
            self.assertEqual(cfg.ca_bundle_source, "truststore")
            ctx = astack_tls.build_ssl_context(settings_path=self.no_settings, environ={})
            self.assertIs(ctx, fake_ts_ctx)
            fake_ts.SSLContext.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)
            fake_ts.inject_into_ssl.assert_not_called()

            # 2. Bypassed when extra_ca_certs is set (so OpenSSL honors explicit extra CAs)
            cfg_extra = astack_tls.resolve_tls_config(
                settings_path=self.no_settings,
                environ={"ASTACK_EXTRA_CA_CERTS": str(extra_pem)},
            )
            self.assertNotEqual(cfg_extra.ca_bundle_source, "truststore")

            # 3. Bypassed when explicit ca_bundle is set
            cfg_bundle = astack_tls.resolve_tls_config(
                settings_path=self.no_settings,
                environ={"ASTACK_CA_BUNDLE": str(bundle_pem)},
            )
            self.assertEqual(cfg_bundle.ca_bundle_source, "ASTACK_CA_BUNDLE")

            # 4. Bypassed when SSL_CERT_DIR is set (so OpenSSL honors explicit CA dir)
            cfg_dir = astack_tls.resolve_tls_config(
                settings_path=self.no_settings,
                environ={"SSL_CERT_DIR": str(self.dir)},
            )
            self.assertNotEqual(cfg_dir.ca_bundle_source, "truststore")

            # 5. Bypassed when use_system_trust_store is false
            s_off = self.dir / "no_sys_trust.json"
            s_off.write_text(json.dumps({"tls": {"use_system_trust_store": False}}), encoding="utf-8")
            cfg_off = astack_tls.resolve_tls_config(settings_path=s_off, environ={})
            self.assertEqual(cfg_off.ca_bundle_source, "openssl-default")

        # 5. Bypassed on Python 3.9
        with mock.patch.object(astack_tls, "_import_truststore", return_value=fake_ts), \
                mock.patch.object(sys, "version_info", (3, 9, 6)), \
                mock.patch.object(sys, "platform", "darwin"):
            cfg_39 = astack_tls.resolve_tls_config(settings_path=self.no_settings, environ={})
            self.assertEqual(cfg_39.ca_bundle_source, "openssl-default")

    def test_error_classification_and_secret_safe_formatting(self) -> None:
        cert_err = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] unable to get local issuer certificate")
        cert_err.verify_code = 20
        cert_err.verify_message = "unable to get local issuer certificate"
        wrapped = urllib_error.URLError(cert_err)

        self.assertIs(astack_tls.extract_ssl_error(wrapped), cert_err)
        self.assertTrue(astack_tls.is_cert_verification_error(cert_err))
        self.assertTrue(astack_tls.is_cert_verification_error(wrapped))
        self.assertFalse(astack_tls.is_strict_x509_error(wrapped))

        # Transient drops MUST return False
        for transient in (
            ssl.SSLEOFError("EOF occurred in violation of protocol"),
            ssl.SSLWantReadError("want read"),
            ssl.SSLWantWriteError("want write"),
            urllib_error.URLError(ssl.SSLEOFError("unexpected eof")),
            TimeoutError("timed out"),
            ConnectionResetError("connection reset"),
        ):
            self.assertFalse(astack_tls.is_cert_verification_error(transient), f"should not classify {transient!r} as cert error")

        # Cycle safety in extract_ssl_error
        e1 = OSError("outer")
        e2 = OSError("inner")
        e1.__cause__ = e2
        e2.__cause__ = e1
        self.assertIsNone(astack_tls.extract_ssl_error(e1))

        # Secret stripping in URL formatting
        secret_url = "https://alice:super_secret_pw@git.corp.internal:8443/api/v3/repos?access_token=ghp_TOPSECRET#frag"
        msg_untrusted = astack_tls.format_tls_error(secret_url, wrapped, settings_path=self.no_settings, environ={})
        self.assertIn("https://git.corp.internal:8443", msg_untrusted)
        for leaked in ("alice", "super_secret_pw", "ghp_TOPSECRET", "access_token", "/api/v3", "#frag"):
            self.assertNotIn(leaked, msg_untrusted)
        self.assertIn("ASTACK_EXTRA_CA_CERTS", msg_untrusted)
        self.assertIn("astack-tools doctor --json", msg_untrusted)

        # Strict X.509 error formatting
        strict_err = ssl.SSLCertVerificationError(1, "Basic Constraints of CA cert not marked critical")
        strict_err.verify_code = 89
        strict_err.verify_message = "Basic Constraints of CA cert not marked critical"
        self.assertTrue(astack_tls.is_strict_x509_error(urllib_error.URLError(strict_err)))
        msg_strict = astack_tls.format_tls_error(secret_url, urllib_error.URLError(strict_err), settings_path=self.no_settings, environ={})
        self.assertIn("strict_x509", msg_strict)
        self.assertIn("ASTACK_TLS_STRICT=0", msg_strict)
        self.assertIn("truststore", msg_strict)
        self.assertNotIn("ghp_TOPSECRET", msg_strict)

        # Hostname mismatch does NOT suggest proxy CA / strict_x509 workarounds
        host_err = ssl.SSLCertVerificationError(1, "Hostname mismatch, certificate is not valid for 'wrong.example.com'")
        host_err.verify_code = 62
        host_err.verify_message = "Hostname mismatch"
        msg_host = astack_tls.format_tls_error("https://wrong.example.com/x?k=secret", host_err, settings_path=self.no_settings, environ={})
        self.assertIn("https://wrong.example.com", msg_host)
        self.assertNotIn("secret", msg_host)
        self.assertNotIn("ASTACK_TLS_STRICT=0", msg_host)
        self.assertNotIn("ASTACK_EXTRA_CA_CERTS", msg_host)

    def test_subprocess_tls_env_propagation_and_extra_ca_isolation(self) -> None:
        ca_bundle = self._write_pem("corp_bundle.pem")
        extra_only = self._write_pem("zscaler_root_only.pem")

        # 1. Explicit replacement ASTACK_CA_BUNDLE propagates cleanly without mutating caller dict
        base = {"PATH": "/usr/bin", "ASTACK_CA_BUNDLE": str(ca_bundle)}
        base_snapshot = dict(base)
        uv_env = astack_tls.subprocess_tls_env(base, settings_path=self.no_settings, tool="uv")
        self.assertEqual(base, base_snapshot)
        self.assertEqual(uv_env["SSL_CERT_FILE"], str(ca_bundle))
        self.assertEqual(uv_env["PIP_CERT"], str(ca_bundle))
        self.assertEqual(uv_env["REQUESTS_CA_BUNDLE"], str(ca_bundle))
        self.assertEqual(uv_env["GIT_SSL_CAINFO"], str(ca_bundle))
        self.assertEqual(uv_env["UV_SYSTEM_CERTS"], "true")

        # Existing UV_SYSTEM_CERTS="false" is preserved
        uv_env_preserved = astack_tls.subprocess_tls_env(
            {"UV_SYSTEM_CERTS": "false"}, settings_path=self.no_settings, tool="uv"
        )
        self.assertEqual(uv_env_preserved["UV_SYSTEM_CERTS"], "false")

        # 2. settings.json tls.ca_bundle overrides SSL_CERT_FILE and sets GIT_SSL_CAINFO only when unset
        s_ca = self.dir / "settings-ca.json"
        s_ca.write_text(json.dumps({"tls": {"ca_bundle": str(ca_bundle)}}), encoding="utf-8")
        git_env = astack_tls.subprocess_tls_env({}, settings_path=s_ca, tool="git")
        self.assertEqual(git_env["GIT_SSL_CAINFO"], str(ca_bundle))
        git_env_keep = astack_tls.subprocess_tls_env({"GIT_SSL_CAINFO": "/custom/git.pem"}, settings_path=s_ca, tool="git")
        self.assertEqual(git_env_keep["GIT_SSL_CAINFO"], "/custom/git.pem")

        # 3. NEVER propagate extra_ca_certs into SSL_CERT_FILE / PIP_CERT / GIT_SSL_CAINFO!
        extra_env = astack_tls.subprocess_tls_env(
            {"ASTACK_EXTRA_CA_CERTS": str(extra_only)},
            settings_path=self.no_settings,
            tool="uv",
        )
        self.assertNotIn("SSL_CERT_FILE", extra_env)
        self.assertNotIn("PIP_CERT", extra_env)
        self.assertNotIn("REQUESTS_CA_BUNDLE", extra_env)
        self.assertNotIn("GIT_SSL_CAINFO", extra_env)
        self.assertEqual(extra_env["UV_SYSTEM_CERTS"], "true")

    def test_inspect_tls_offline_and_secret_free(self) -> None:
        extra = self._write_pem("corp.pem")
        env = {
            "ASTACK_EXTRA_CA_CERTS": str(extra),
            "ASTACK_TLS_STRICT": "0",
            "GITHUB_TOKEN": "ghp_SHOULD_NEVER_APPEAR",
            "LINEAR_API_KEY": "lin_SHOULD_NEVER_APPEAR",
        }
        info = astack_tls.inspect_tls(settings_path=self.no_settings, environ=env)
        expected_keys = {
            "python_version",
            "openssl_version",
            "default_verify_x509_strict",
            "effective_verify_x509_strict",
            "truststore_available",
            "os_trust_store_supported",
            "ca_source",
            "ca_bundle",
            "extra_ca_certs",
            "strict_x509",
            "use_system_trust_store",
            "openssl_default_verify_paths",
            "env_present",
            "settings_path",
            "config_error",
            "warnings",
        }
        self.assertTrue(expected_keys.issubset(set(info.keys())))
        self.assertEqual(info["extra_ca_certs"], [str(extra)])
        self.assertFalse(info["strict_x509"])
        self.assertIsNone(info["config_error"])
        serialized = json.dumps(info)
        self.assertNotIn("ghp_SHOULD_NEVER_APPEAR", serialized)
        self.assertNotIn("lin_SHOULD_NEVER_APPEAR", serialized)

        # Broken config surfaces cleanly in config_error instead of crashing doctor
        broken_info = astack_tls.inspect_tls(
            settings_path=self.no_settings,
            environ={"ASTACK_CA_BUNDLE": str(self.dir / "does-not-exist.pem")},
        )
        self.assertIsNotNone(broken_info["config_error"])
        self.assertIn("ASTACK_CA_BUNDLE", broken_info["config_error"])

    def test_verify_merge_propagates_git_ssl_cainfo_only_when_replacement_configured(self) -> None:
        loader = importlib.machinery.SourceFileLoader("astack_verify_merge_test", str(BIN / "astack-verify-merge"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        vm = importlib.util.module_from_spec(spec)
        loader.exec_module(vm)

        ca_bundle = self._write_pem("vm_ca.pem")
        seen_envs: list[object] = []

        def fake_git(repo, *args, stdin=None, env=None):
            if args == ("remote",):
                return types.SimpleNamespace(returncode=0, stdout="origin\n", stderr="")
            seen_envs.append(env)
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(vm, "git", side_effect=fake_git):
            # Normal setup (no replacement CA): env stays None
            with mock.patch.dict(os.environ, _clean_tls_env({"XDG_CONFIG_HOME": str(self.dir / "empty-xdg")}), clear=True):
                self.assertIsNone(vm.fetch_target(self.dir, "origin/main"))
                self.assertIsNone(seen_envs[-1])

            # Replacement ASTACK_CA_BUNDLE with GIT_SSL_CAINFO unset: propagates GIT_SSL_CAINFO
            with mock.patch.dict(
                os.environ,
                _clean_tls_env({"XDG_CONFIG_HOME": str(self.dir / "empty-xdg"), "ASTACK_CA_BUNDLE": str(ca_bundle)}),
                clear=True,
            ):
                self.assertIsNone(vm.fetch_target(self.dir, "origin/main"))
                self.assertIsInstance(seen_envs[-1], dict)
                self.assertEqual(seen_envs[-1]["GIT_SSL_CAINFO"], str(ca_bundle))


@unittest.skipUnless(shutil.which("openssl"), "openssl CLI required to synthesize test CAs")
class RealOpenSSLHandshakeTest(unittest.TestCase):
    """Real OpenSSL handshake tests (in-memory BIO everywhere + real loopback HTTPS when permitted)."""

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="astack-tls-real-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.no_settings = self.dir / "no-settings.json"
        self.legacy_ca, self.legacy_leaf, self.legacy_key = _generate_ca_and_leaf(self.dir, strict_compliant_ca=False)
        self.strict_ca, self.strict_leaf, self.strict_key = _generate_ca_and_leaf(self.dir, strict_compliant_ca=True)

    def test_real_memory_bio_strict_x509_toggle_and_extra_ca_certs(self) -> None:
        default_ctx = ssl.create_default_context()
        strict_is_default = bool(
            hasattr(ssl, "VERIFY_X509_STRICT") and (default_ctx.verify_flags & ssl.VERIFY_X509_STRICT)
        )

        # 1. Legacy Zscaler-style CA (Basic Constraints NOT critical):
        #    On Python 3.13+ (VERIFY_X509_STRICT default), strict_x509=True MUST fail and be classified as strict-X509.
        ctx_strict = astack_tls.build_ssl_context(
            settings_path=self.no_settings,
            environ={"ASTACK_CA_BUNDLE": str(self.legacy_ca)},
        )
        if strict_is_default:
            with self.assertRaises(ssl.SSLCertVerificationError) as cm:
                _memory_tls_handshake(ctx_strict, self.legacy_leaf, self.legacy_key)
            self.assertTrue(astack_tls.is_cert_verification_error(cm.exception))
            self.assertTrue(astack_tls.is_strict_x509_error(cm.exception))
            formatted = astack_tls.format_tls_error(
                "https://127.0.0.1:4443/secret?tok=abc",
                cm.exception,
                settings_path=self.no_settings,
                environ={"ASTACK_CA_BUNDLE": str(self.legacy_ca)},
            )
            self.assertIn("strict_x509", formatted)
            self.assertIn("ASTACK_TLS_STRICT=0", formatted)
            self.assertNotIn("tok=abc", formatted)

        # 2. With ASTACK_TLS_STRICT=0 -> handshake succeeds while preserving CERT_REQUIRED, check_hostname, PARTIAL_CHAIN!
        ctx_relaxed_env = astack_tls.build_ssl_context(
            settings_path=self.no_settings,
            environ={"ASTACK_CA_BUNDLE": str(self.legacy_ca), "ASTACK_TLS_STRICT": "0"},
        )
        _memory_tls_handshake(ctx_relaxed_env, self.legacy_leaf, self.legacy_key)
        self.assertEqual(ctx_relaxed_env.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx_relaxed_env.check_hostname)
        if hasattr(ssl, "VERIFY_X509_PARTIAL_CHAIN") and (default_ctx.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN):
            self.assertTrue(bool(ctx_relaxed_env.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN))

        # 3. Same via settings.json {"tls": {"strict_x509": false}}
        settings_relaxed = self.dir / "relaxed-settings.json"
        settings_relaxed.write_text(
            json.dumps({"tls": {"ca_bundle": str(self.legacy_ca), "strict_x509": False}}),
            encoding="utf-8",
        )
        ctx_relaxed_cfg = astack_tls.build_ssl_context(settings_path=settings_relaxed, environ={})
        _memory_tls_handshake(ctx_relaxed_cfg, self.legacy_leaf, self.legacy_key)
        self.assertEqual(ctx_relaxed_cfg.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx_relaxed_cfg.check_hostname)

        # 4. RFC-5280 compliant CA in ASTACK_EXTRA_CA_CERTS, NODE_EXTRA_CA_CERTS, and settings.json succeeds with strict_x509=True
        for env_case, sp_case in (
            ({"ASTACK_EXTRA_CA_CERTS": str(self.strict_ca)}, self.no_settings),
            ({"NODE_EXTRA_CA_CERTS": str(self.strict_ca)}, self.no_settings),
        ):
            ctx_extra = astack_tls.build_ssl_context(settings_path=sp_case, environ=env_case)
            _memory_tls_handshake(ctx_extra, self.strict_leaf, self.strict_key)

        settings_extra = self.dir / "extra-settings.json"
        settings_extra.write_text(
            json.dumps({"tls": {"extra_ca_certs": [str(self.strict_ca)]}}),
            encoding="utf-8",
        )
        ctx_extra_cfg = astack_tls.build_ssl_context(settings_path=settings_extra, environ={})
        _memory_tls_handshake(ctx_extra_cfg, self.strict_leaf, self.strict_key)

        # 5. Hostname mismatch ALWAYS fails even when CA is trusted and strict_x509=False
        with self.assertRaises(ssl.SSLCertVerificationError) as cm_host:
            _memory_tls_handshake(ctx_relaxed_env, self.legacy_leaf, self.legacy_key, server_hostname="evil.example.com")
        self.assertTrue(astack_tls.is_cert_verification_error(cm_host.exception))
        self.assertFalse(astack_tls.is_strict_x509_error(cm_host.exception))

    @unittest.skipUnless(_loopback_sockets_allowed(), "loopback TCP bind blocked by sandbox")
    def test_real_https_loopback_server_strict_x509_and_extra_ca_certs(self) -> None:
        def _start_https_server(cert_path: Path, key_path: Path):
            class _Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                    pass

                def do_GET(self) -> None:
                    body = b"ok"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            class _TLSServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
                daemon_threads = True
                allow_reuse_address = True

            srv = _TLSServer(("127.0.0.1", 0), _Handler)
            sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            sctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
            srv.socket = sctx.wrap_socket(srv.socket, server_side=True)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            return srv, srv.server_address[1], t

        default_ctx = ssl.create_default_context()
        strict_is_default = bool(
            hasattr(ssl, "VERIFY_X509_STRICT") and (default_ctx.verify_flags & ssl.VERIFY_X509_STRICT)
        )

        # 1 & 2: Legacy Zscaler-style CA over real HTTPS loopback
        srv1, port1, t1 = _start_https_server(self.legacy_leaf, self.legacy_key)
        self.addCleanup(lambda: (srv1.shutdown(), srv1.server_close(), t1.join(timeout=2)))
        url1 = f"https://127.0.0.1:{port1}/ok"

        ctx_strict = astack_tls.build_ssl_context(
            settings_path=self.no_settings,
            environ={"ASTACK_CA_BUNDLE": str(self.legacy_ca)},
        )
        if strict_is_default:
            with self.assertRaises(urllib_error.URLError) as cm:
                urllib_request.urlopen(url1, timeout=5, context=ctx_strict)
            self.assertTrue(astack_tls.is_strict_x509_error(cm.exception))
            msg = astack_tls.format_tls_error(url1, cm.exception, settings_path=self.no_settings, environ={"ASTACK_CA_BUNDLE": str(self.legacy_ca)})
            self.assertIn("strict_x509", msg)
            self.assertIn("ASTACK_TLS_STRICT=0", msg)

        ctx_relaxed = astack_tls.build_ssl_context(
            settings_path=self.no_settings,
            environ={"ASTACK_CA_BUNDLE": str(self.legacy_ca), "ASTACK_TLS_STRICT": "0"},
        )
        with urllib_request.urlopen(url1, timeout=5, context=ctx_relaxed) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.read(), b"ok")
        self.assertEqual(ctx_relaxed.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx_relaxed.check_hostname)
        if hasattr(ssl, "VERIFY_X509_PARTIAL_CHAIN") and (default_ctx.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN):
            self.assertTrue(bool(ctx_relaxed.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN))

        # 3: RFC-5280 CA via ASTACK_EXTRA_CA_CERTS succeeds over real HTTPS loopback with strict_x509=True
        srv2, port2, t2 = _start_https_server(self.strict_leaf, self.strict_key)
        self.addCleanup(lambda: (srv2.shutdown(), srv2.server_close(), t2.join(timeout=2)))
        url2 = f"https://127.0.0.1:{port2}/ok"
        ctx_extra = astack_tls.build_ssl_context(
            settings_path=self.no_settings,
            environ={"ASTACK_EXTRA_CA_CERTS": str(self.strict_ca)},
        )
        with urllib_request.urlopen(url2, timeout=5, context=ctx_extra) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.read(), b"ok")


if __name__ == "__main__":
    unittest.main()

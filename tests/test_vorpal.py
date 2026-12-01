"""Hermetic behaviour tests for Vorpal v0.11.0 tooling in bin/astack-tools."""
from __future__ import annotations

import hashlib
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import platform
import shutil
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:
    tomllib = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin"


def _load_tools_module():
    loader = importlib.machinery.SourceFileLoader("astack_tools_test_mod", str(BIN / "astack-tools"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _expected_platform_asset() -> str:
    m = platform.machine().lower()
    arch = "arm64" if m in ("aarch64", "arm64") else "x64"
    p = sys.platform.lower()
    if p == "darwin":
        return f"vorpal-macos-{arch}"
    if p.startswith("win") or p == "cygwin":
        return f"vorpal-windows-{arch}.exe"
    return f"vorpal-linux-{arch}"


def _make_stub(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "commit.gpgsign",
        "GIT_CONFIG_VALUE_0": "false",
    }
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr)
    return proc.stdout.strip()


class _MockReleaseServer:
    """Thread-safe local HTTP server mimicking GitHub releases/latest + asset downloads."""

    def __init__(self) -> None:
        self.release_payload: dict[str, object] = {}
        self.assets_bytes: dict[str, bytes] = {}
        self.api_hits = 0
        self.download_hits = 0
        self._lock = threading.Lock()
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

            def do_GET(self) -> None:
                if self.path == "/releases/latest":
                    with parent._lock:
                        parent.api_hits += 1
                        body = json.dumps(parent.release_payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path.startswith("/download/"):
                    name = self.path[len("/download/") :]
                    with parent._lock:
                        blob = parent.assets_bytes.get(name)
                        if blob is not None:
                            parent.download_hits += 1
                    if blob is None:
                        self.send_response(404)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(blob)))
                    self.end_headers()
                    self.wfile.write(blob)
                    return
                self.send_response(404)
                self.end_headers()

        class _TCPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._server = _TCPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def api_url(self) -> str:
        return f"{self.base_url}/releases/latest"

    def set_release(
        self,
        tag: str,
        asset_name: str,
        payload_bytes: bytes,
        *,
        digest_override: object = ...,
    ) -> str:
        sha = hashlib.sha256(payload_bytes).hexdigest()
        asset_obj: dict[str, object] = {
            "name": asset_name,
            "browser_download_url": f"{self.base_url}/download/{asset_name}",
        }
        if digest_override is ...:
            asset_obj["digest"] = f"sha256:{sha}"
        elif digest_override is not None:
            asset_obj["digest"] = digest_override
        with self._lock:
            self.assets_bytes[asset_name] = payload_bytes
            self.release_payload = {"tag_name": tag, "assets": [asset_obj]}
        return sha

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


class VorpalToolsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="astack-vorpal-test-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.fake_home = self.dir / "home"
        self.fake_home.mkdir()
        self.stub_bin = self.dir / "bin"
        self.stub_bin.mkdir()
        self.astack_home = self.dir / "astack-home"
        self.xdg_config = self.dir / "xdg-config"
        self.vorpal_home = self.dir / "vorpal-home"

    def _base_env(self, *, path_dir: Path | None = None, extra_env: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            **os.environ,
            "HOME": str(self.fake_home),
            "ASTACK_HOME": str(self.astack_home),
            "XDG_CONFIG_HOME": str(self.xdg_config),
            "XDG_BIN_HOME": str(self.fake_home / ".local" / "bin"),
            "VORPAL_HOME": str(self.vorpal_home),
            "ASTACK_TOOLS_STRICT_PATH": "1",
            "PATH": f"{path_dir or self.stub_bin}{os.pathsep}/usr/bin{os.pathsep}/bin",
        }
        env.pop("CODEX_HOME", None)
        env.pop("ASTACK_VORPAL_API_URL", None)
        for tls_key in (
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
        ):
            env.pop(tls_key, None)
        if extra_env:
            env.update(extra_env)
        return env

    def run_tools(
        self,
        *args: str,
        path_dir: Path | None = None,
        extra_env: dict[str, str] | None = None,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-B", str(BIN / "astack-tools"), *args],
            capture_output=True,
            text=True,
            cwd=cwd or self.dir,
            env=self._base_env(path_dir=path_dir, extra_env=extra_env),
        )

    def test_install_vorpal_sha256_verified_check_upgrade_enable_encoder_and_dry_run(self) -> None:
        srv = _MockReleaseServer()
        self.addCleanup(srv.close)
        asset_name = _expected_platform_asset()
        script_v11 = (
            "#!/bin/sh\n"
            'if [ "$1" = "--version" ]; then echo "vorpal 0.11.0"; exit 0; fi\n'
            'if [ "$1" = "enable" ]; then\n'
            '  mkdir -p "$VORPAL_HOME"\n'
            '  case "$2" in\n'
            '    semantic-f16) mdir="coderankembed-f16" ;;\n'
            '    semantic-f32) mdir="coderankembed-f32" ;;\n'
            '    *) mdir="$2" ;;\n'
            '  esac\n'
            '  printf "%s\\n" "$VORPAL_HOME/models/$mdir" > "$VORPAL_HOME/encoder.dir"\n'
            '  echo "enabled $2"\n'
            '  exit 0\n'
            'fi\n'
            "exit 0\n"
        ).encode("utf-8")
        sha_v11 = srv.set_release("v0.11.0", asset_name, script_v11)
        dest = self.dir / "installed-bin" / "vorpal"

        # 1) --dry-run resolves release & digest without downloading or writing
        dry = self.run_tools("install-vorpal", "--dest", str(dest), "--api-url", srv.api_url, "--dry-run", "--json")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        dry_data = json.loads(dry.stdout)
        self.assertEqual(dry_data["action"], "would_install")
        self.assertEqual(dry_data["latest_version"], "0.11.0")
        self.assertEqual(dry_data["sha256"], sha_v11)
        self.assertFalse(dest.exists())
        self.assertEqual(srv.download_hits, 0)

        # 2) --check reports update available before install without downloading
        chk1 = self.run_tools("install-vorpal", "--dest", str(dest), "--api-url", srv.api_url, "--check", "--json")
        self.assertEqual(chk1.returncode, 0, chk1.stderr)
        chk1_data = json.loads(chk1.stdout)
        self.assertIsNone(chk1_data["installed_version"])
        self.assertTrue(chk1_data["update_available"])
        self.assertEqual(srv.download_hits, 0)

        # 3) Real install with --enable-encoder semantic-f16 downloads, verifies SHA-256, smoke-tests, and enables encoder
        inst = self.run_tools(
            "install-vorpal",
            "--dest", str(dest),
            "--api-url", srv.api_url,
            "--enable-encoder", "semantic-f16",
            "--json",
        )
        self.assertEqual(inst.returncode, 0, inst.stderr)
        inst_data = json.loads(inst.stdout)
        self.assertEqual(inst_data["action"], "installed")
        self.assertEqual(inst_data["installed_version"], "0.11.0")
        self.assertTrue(inst_data["verified"])
        self.assertEqual(inst_data["encoder_enabled"], "semantic-f16")
        self.assertTrue(dest.is_file())
        if os.name != "nt":
            self.assertEqual(dest.stat().st_mode & 0o777, 0o755)
        self.assertEqual(srv.download_hits, 1)
        self.assertEqual(list(dest.parent.glob("*.astack-tmp")), [])
        self.assertIn("coderankembed-f16", (self.vorpal_home / "encoder.dir").read_text(encoding="utf-8"))

        # 4) --upgrade skips download when already at latest tag
        upg_skip = self.run_tools("install-vorpal", "--dest", str(dest), "--upgrade", "--api-url", srv.api_url, "--json")
        self.assertEqual(upg_skip.returncode, 0, upg_skip.stderr)
        upg_skip_data = json.loads(upg_skip.stdout)
        self.assertEqual(upg_skip_data["action"], "up_to_date")
        self.assertTrue(upg_skip_data["skipped"])
        self.assertTrue(upg_skip_data["up_to_date"])
        self.assertEqual(srv.download_hits, 1)

        # 5) --upgrade installs newer release when API advertises v0.12.0 (via ASTACK_VORPAL_API_URL env)
        script_v12 = '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "vorpal 0.12.0"; exit 0; fi\nexit 0\n'.encode("utf-8")
        srv.set_release("v0.12.0", asset_name, script_v12)
        upg_new = self.run_tools(
            "install-vorpal", "--dest", str(dest), "--upgrade", "--json",
            extra_env={"ASTACK_VORPAL_API_URL": srv.api_url},
        )
        self.assertEqual(upg_new.returncode, 0, upg_new.stderr)
        upg_new_data = json.loads(upg_new.stdout)
        self.assertEqual(upg_new_data["action"], "upgraded")
        self.assertEqual(upg_new_data["installed_version"], "0.12.0")
        self.assertEqual(srv.download_hits, 2)

    def test_install_vorpal_fails_closed_on_missing_digest_and_sha256_mismatch(self) -> None:
        srv = _MockReleaseServer()
        self.addCleanup(srv.close)
        asset_name = _expected_platform_asset()
        dest = self.dir / "safe-bin" / "vorpal"
        dest.parent.mkdir(parents=True)
        original = b"#!/bin/sh\necho vorpal 0.10.0\n"
        dest.write_bytes(original)
        dest.chmod(0o755)

        # 1) Missing digest -> fail closed BEFORE download, leave existing binary untouched
        srv.set_release("v0.11.0", asset_name, b"#!/bin/sh\necho vorpal 0.11.0\n", digest_override=None)
        no_dig = self.run_tools("install-vorpal", "--dest", str(dest), "--api-url", srv.api_url)
        self.assertNotEqual(no_dig.returncode, 0)
        self.assertIn("missing required SHA-256 digest", no_dig.stderr)
        self.assertEqual(srv.download_hits, 0)
        self.assertEqual(dest.read_bytes(), original)

        # 2) Malformed digest -> fail closed
        srv.set_release("v0.11.0", asset_name, b"#!/bin/sh\necho vorpal 0.11.0\n", digest_override="md5:deadbeef")
        bad_fmt = self.run_tools("install-vorpal", "--dest", str(dest), "--api-url", srv.api_url)
        self.assertNotEqual(bad_fmt.returncode, 0)
        self.assertEqual(srv.download_hits, 0)
        self.assertEqual(dest.read_bytes(), original)

        # 3) SHA-256 mismatch -> fail closed, delete temp file, leave existing binary untouched
        wrong_sha = "0" * 64
        srv.set_release("v0.11.0", asset_name, b"#!/bin/sh\necho tampered\n", digest_override=f"sha256:{wrong_sha}")
        mismatch = self.run_tools("install-vorpal", "--dest", str(dest), "--api-url", srv.api_url)
        self.assertNotEqual(mismatch.returncode, 0)
        self.assertIn("SHA-256 verification failed", mismatch.stderr)
        self.assertEqual(srv.download_hits, 1)
        self.assertEqual(dest.read_bytes(), original)
        self.assertEqual(list(dest.parent.glob("*.astack-tmp")), [])

        # 4) Valid SHA-256 but failing --version smoke test -> fail BEFORE os.replace, preserving original binary
        broken_bin = b"#!/bin/sh\necho broken >&2\nexit 42\n"
        srv.set_release("v0.12.0", asset_name, broken_bin)
        smoke_fail = self.run_tools("install-vorpal", "--dest", str(dest), "--upgrade", "--api-url", srv.api_url)
        self.assertNotEqual(smoke_fail.returncode, 0)
        self.assertIn("smoke test failed", smoke_fail.stderr)
        self.assertEqual(srv.download_hits, 2)
        self.assertEqual(dest.read_bytes(), original)
        self.assertEqual(list(dest.parent.glob("*.astack-tmp*")), [])

    def test_vorpal_index_in_repo_external_and_tier_resolution(self) -> None:
        repo = self.dir / "MyApp"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        (repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
        (repo / "main.py").write_text("print('hi')\n", encoding="utf-8")
        _git(repo, "add", ".gitignore", "main.py")
        _git(repo, "commit", "-q", "-m", "init")

        log_file = self.dir / "vorpal-index-calls.jsonl"
        vorpal_stub = self.stub_bin / "vorpal"
        vorpal_stub.write_text(
            f"#!{sys.executable}\n"
            "import json, pathlib, sys\n"
            'out_dir = sys.argv[sys.argv.index("--out") + 1] if "--out" in sys.argv else ""\n'
            'tier_path = pathlib.Path(out_dir) / "semantic.tier"\n'
            "rec = {\n"
            '    "argv": sys.argv[1:],\n'
            '    "tier_exists": tier_path.is_file(),\n'
            '    "tier_raw": tier_path.read_text(encoding="utf-8") if tier_path.is_file() else None,\n'
            "}\n"
            f'with open({str(log_file)!r}, "a", encoding="utf-8") as fh:\n'
            '    fh.write(json.dumps(rec) + "\\n")\n',
            encoding="utf-8",
        )
        vorpal_stub.chmod(0o755)

        # 1) Default hybrid in-repo layout: writes {"tier":"learned"}\n BEFORE invoking vorpal index,
        #    appends .vorpal/ to .git/info/exclude, never touches tracked .gitignore
        res1 = self.run_tools("vorpal", "index", str(repo), "--verify", "--json")
        self.assertEqual(res1.returncode, 0, res1.stderr)
        d1 = json.loads(res1.stdout)
        self.assertEqual(d1["layout"], "in-repo")
        self.assertEqual(d1["tier"], "learned")
        self.assertTrue(d1["git_exclude_updated"])
        expected_out = (repo / ".vorpal" / "index").resolve()
        self.assertEqual(Path(d1["out"]).resolve(), expected_out)
        self.assertEqual((expected_out / "semantic.tier").read_text(encoding="utf-8"), '{"tier":"learned"}\n')
        exclude_file = repo / ".git" / "info" / "exclude"
        self.assertIn(".vorpal/", exclude_file.read_text(encoding="utf-8").splitlines())
        self.assertEqual((repo / ".gitignore").read_text(encoding="utf-8"), "*.log\n")

        calls = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["tier_exists"])
        self.assertEqual(calls[0]["tier_raw"], '{"tier":"learned"}\n')
        self.assertEqual(calls[0]["argv"], ["index", str(repo.resolve()), "--out", str(expected_out), "--verify"])

        # Re-running is idempotent on .git/info/exclude (no duplicate .vorpal/ line)
        res1_again = self.run_tools("vorpal", "index", str(repo), "--json")
        self.assertEqual(res1_again.returncode, 0, res1_again.stderr)
        self.assertFalse(json.loads(res1_again.stdout)["git_exclude_updated"])
        self.assertEqual(exclude_file.read_text(encoding="utf-8").splitlines().count(".vorpal/"), 1)

        # 2) settings.json vorpal.semantic_tier fallback and explicit --tier override
        settings = self.dir / "settings.json"
        settings.write_text(json.dumps({"vorpal": {"semantic_tier": "lexical"}}), encoding="utf-8")
        res_set = self.run_tools("vorpal", "index", str(repo), "--settings", str(settings), "--json")
        self.assertEqual(res_set.returncode, 0, res_set.stderr)
        self.assertEqual(json.loads(res_set.stdout)["tier"], "lexical")
        self.assertEqual((expected_out / "semantic.tier").read_text(encoding="utf-8"), '{"tier":"lexical"}\n')

        res_ovr = self.run_tools("vorpal", "index", str(repo), "--settings", str(settings), "--tier", "learned", "--json")
        self.assertEqual(res_ovr.returncode, 0, res_ovr.stderr)
        self.assertEqual(json.loads(res_ovr.stdout)["tier"], "learned")
        self.assertEqual((expected_out / "semantic.tier").read_text(encoding="utf-8"), '{"tier":"learned"}\n')

        # 3) --external writes under ASTACK_HOME/<project>/vorpal/<repo_slug> with private dir perms
        res_ext = self.run_tools("vorpal", "index", str(repo), "--external", "--tier", "lexical", "--json")
        self.assertEqual(res_ext.returncode, 0, res_ext.stderr)
        d_ext = json.loads(res_ext.stdout)
        ext_out = (self.astack_home / "myapp" / "vorpal" / "myapp").resolve()
        self.assertEqual(d_ext["layout"], "external")
        self.assertEqual(Path(d_ext["out"]).resolve(), ext_out)
        self.assertEqual((ext_out / "semantic.tier").read_text(encoding="utf-8"), '{"tier":"lexical"}\n')
        if os.name != "nt":
            self.assertEqual(ext_out.stat().st_mode & 0o777, 0o700)

        # --external with explicit --project override
        res_ext_p = self.run_tools("vorpal", "index", str(repo), "--external", "--project", "custom-proj", "--json")
        self.assertEqual(res_ext_p.returncode, 0, res_ext_p.stderr)
        self.assertEqual(
            Path(json.loads(res_ext_p.stdout)["out"]).resolve(),
            (self.astack_home / "custom-proj" / "vorpal" / "myapp").resolve(),
        )

    def test_vorpal_configure_mcp_all_seven_harnesses_codex_toml_idempotency_backup_malformed_and_enroll(self) -> None:
        enroll_log = self.dir / "enroll.log"
        vorpal_stub = _make_stub(
            self.stub_bin,
            "vorpal",
            f'if [ "$1" = "mcp" ] && [ "$2" = "allow" ]; then printf "%s\\n" "$3" >> "{enroll_log}"; exit 0; fi\n'
            'if [ "$1" = "--version" ]; then echo "vorpal 0.11.0"; exit 0; fi\n'
            "exit 0\n",
        )
        vorpal_abs = str(vorpal_stub.resolve())

        # Pre-seed claude, codex (with comments + other tables + multiline string), and gemini (existing settings)
        claude_cfg = self.fake_home / ".claude.json"
        claude_orig = json.dumps({"numStartups": 7, "mcpServers": {"other": {"command": "/bin/other", "args": []}}}, indent=2) + "\n"
        claude_cfg.write_text(claude_orig, encoding="utf-8")

        codex_cfg = self.fake_home / ".codex" / "config.toml"
        codex_cfg.parent.mkdir(parents=True)
        codex_orig = (
            "# Top-level Codex comment\n"
            'model = "gpt-5.4" # inline model comment\n\n'
            "[mcp_servers.github]\n"
            'command = "/usr/local/bin/github-mcp"\n'
            'args = ["stdio"]\n\n'
            "[profiles.fast]\n"
            'model = "gpt-5-mini"\n'
            "note = '''\n"
            "[not_a_real_table]\n"
            "'''\n"
        )
        codex_cfg.write_text(codex_orig, encoding="utf-8")

        gemini_cfg = self.fake_home / ".gemini" / "settings.json"
        gemini_cfg.parent.mkdir(parents=True)
        gemini_orig = json.dumps({"theme": "dark", "selectedAuthType": "oauth-personal"}, indent=2) + "\n"
        gemini_cfg.write_text(gemini_orig, encoding="utf-8")

        repo_a = self.dir / "repo-a"
        repo_b = self.dir / "repo-b"
        repo_a.mkdir()
        repo_b.mkdir()

        # 1) Configure all 7 harnesses explicitly + --enroll two paths
        res = self.run_tools(
            "vorpal", "configure-mcp",
            "--harness", "claude", "codex", "cursor", "antigravity", "gemini", "devin", "pi",
            "--vorpal-bin", str(vorpal_stub),
            "--enroll", str(repo_a), str(repo_b),
            "--json",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["args"], ["mcp", "--projects"])

        expected_json_paths = {
            "claude": self.fake_home / ".claude.json",
            "cursor": self.fake_home / ".cursor" / "mcp.json",
            "antigravity": self.fake_home / ".gemini" / "config" / "mcp_config.json",
            "gemini": self.fake_home / ".gemini" / "settings.json",
            "devin": self.fake_home / ".config" / "devin" / "mcp_config.json",
            "pi": self.fake_home / ".pi" / "agent" / "mcp.json",
        }
        for name, cfg_path in expected_json_paths.items():
            self.assertTrue(cfg_path.is_file(), f"missing {name} config at {cfg_path}")
            parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(parsed["mcpServers"]["vorpal"], {"command": vorpal_abs, "args": ["mcp", "--projects"]})

        # Existing keys preserved in claude and gemini, backups created for pre-existing files ONLY
        claude_parsed = json.loads(claude_cfg.read_text(encoding="utf-8"))
        self.assertEqual(claude_parsed["numStartups"], 7)
        self.assertIn("other", claude_parsed["mcpServers"])
        gemini_parsed = json.loads(gemini_cfg.read_text(encoding="utf-8"))
        self.assertEqual(gemini_parsed["theme"], "dark")
        self.assertEqual(gemini_parsed["selectedAuthType"], "oauth-personal")
        for existed_h, orig_txt in (("claude", claude_orig), ("codex", codex_orig), ("gemini", gemini_orig)):
            bk = data["harnesses"][existed_h]["backup"]
            self.assertIsNotNone(bk)
            self.assertRegex(Path(bk).name, r"\.bak-vorpal-\d+")
            self.assertEqual(Path(bk).read_text(encoding="utf-8"), orig_txt)
        self.assertIsNone(data["harnesses"]["cursor"]["backup"])

        # Codex TOML preserves ALL comments & other tables and validates via tomllib when available
        codex_text = codex_cfg.read_text(encoding="utf-8")
        self.assertIn("# Top-level Codex comment", codex_text)
        self.assertIn("# inline model comment", codex_text)
        self.assertIn("[mcp_servers.github]", codex_text)
        self.assertIn("[profiles.fast]", codex_text)
        self.assertIn("[mcp_servers.vorpal]", codex_text)
        if tomllib is not None:
            codex_parsed = tomllib.loads(codex_text)
            self.assertEqual(codex_parsed["model"], "gpt-5.4")
            self.assertEqual(codex_parsed["mcp_servers"]["github"]["command"], "/usr/local/bin/github-mcp")
            self.assertEqual(codex_parsed["mcp_servers"]["vorpal"], {"command": vorpal_abs, "args": ["mcp", "--projects"]})

        # Enrollment ran for both paths
        enrolled_lines = enroll_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(enrolled_lines, [str(repo_a.resolve()), str(repo_b.resolve())])

        # 2) Idempotent rerun: zero rewrites and zero new backups
        backups_before = sorted(self.fake_home.rglob("*.bak-vorpal-*"))
        res_idem = self.run_tools(
            "vorpal", "configure-mcp",
            "--harness", "claude", "codex", "cursor", "antigravity", "gemini", "devin", "pi",
            "--vorpal-bin", str(vorpal_stub),
            "--json",
        )
        self.assertEqual(res_idem.returncode, 0, res_idem.stderr)
        idem_data = json.loads(res_idem.stdout)
        for name in ("claude", "codex", "cursor", "antigravity", "gemini", "devin", "pi"):
            self.assertEqual(idem_data["harnesses"][name]["status"], "unchanged", name)
            self.assertIsNone(idem_data["harnesses"][name]["backup"], name)
        self.assertEqual(sorted(self.fake_home.rglob("*.bak-vorpal-*")), backups_before)

        # 3) Profile update on Codex updates [mcp_servers.vorpal] in place while preserving comments
        res_prof = self.run_tools(
            "vorpal", "configure-mcp",
            "--harness", "codex", "--profile", "analysis",
            "--vorpal-bin", str(vorpal_stub), "--json",
        )
        self.assertEqual(res_prof.returncode, 0, res_prof.stderr)
        codex_text2 = codex_cfg.read_text(encoding="utf-8")
        self.assertIn("# Top-level Codex comment", codex_text2)
        self.assertEqual(codex_text2.count("[mcp_servers.vorpal]"), 1)
        if tomllib is not None:
            self.assertEqual(
                tomllib.loads(codex_text2)["mcp_servers"]["vorpal"]["args"],
                ["mcp", "--projects", "--profile", "analysis"],
            )

        # 4) --mode per-repo and --mode cli-only
        res_pr = self.run_tools(
            "vorpal", "configure-mcp",
            "--mode", "per-repo", "--repo", str(repo_a), "--profile", "scout",
            "--harness", "cursor", "--vorpal-bin", str(vorpal_stub), "--json",
        )
        self.assertEqual(res_pr.returncode, 0, res_pr.stderr)
        cursor_pr = json.loads((self.fake_home / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
        self.assertEqual(
            cursor_pr["mcpServers"]["vorpal"]["args"],
            ["mcp", "--index", str((repo_a / ".vorpal" / "index").resolve()), "--profile", "scout"],
        )

        cursor_before_cli = (self.fake_home / ".cursor" / "mcp.json").read_text(encoding="utf-8")
        res_cli = self.run_tools("vorpal", "configure-mcp", "--mode", "cli-only", "--json")
        self.assertEqual(res_cli.returncode, 0, res_cli.stderr)
        self.assertEqual(json.loads(res_cli.stdout)["harnesses"], {})
        self.assertEqual((self.fake_home / ".cursor" / "mcp.json").read_text(encoding="utf-8"), cursor_before_cli)

        # 5) Default --harness all ONLY touches detected harnesses (binary on PATH or harness config dir exists)
        home2 = self.dir / "home-detect"
        (home2 / ".claude").mkdir(parents=True)
        bin2 = self.dir / "bin-detect"
        bin2.mkdir()
        _make_stub(bin2, "pi", "exit 0\n")
        res_all = self.run_tools(
            "vorpal", "configure-mcp", "--vorpal-bin", str(vorpal_stub), "--json",
            path_dir=bin2, extra_env={"HOME": str(home2)},
        )
        self.assertEqual(res_all.returncode, 0, res_all.stderr)
        all_h = json.loads(res_all.stdout)["harnesses"]
        self.assertEqual(all_h["claude"]["status"], "created")
        self.assertEqual(all_h["pi"]["status"], "created")
        for skipped in ("codex", "cursor", "antigravity", "gemini", "devin"):
            self.assertEqual(all_h[skipped]["status"], "skipped_not_detected", skipped)
        self.assertFalse((home2 / ".codex" / "config.toml").exists())
        self.assertFalse((home2 / ".cursor" / "mcp.json").exists())

        # 6) Refuses malformed JSON and malformed TOML without clobbering!
        bad_json_raw = "{not valid json\n"
        (self.fake_home / ".cursor" / "mcp.json").write_text(bad_json_raw, encoding="utf-8")
        res_bad_j = self.run_tools("vorpal", "configure-mcp", "--harness", "cursor", "--vorpal-bin", str(vorpal_stub))
        self.assertEqual(res_bad_j.returncode, 2)
        self.assertEqual((self.fake_home / ".cursor" / "mcp.json").read_text(encoding="utf-8"), bad_json_raw)

        bad_toml_raw = '[mcp_servers.vorpal\ncommand = "unclosed\n'
        codex_cfg.write_text(bad_toml_raw, encoding="utf-8")
        res_bad_t = self.run_tools("vorpal", "configure-mcp", "--harness", "codex", "--vorpal-bin", str(vorpal_stub))
        self.assertEqual(res_bad_t.returncode, 2)
        self.assertEqual(codex_cfg.read_text(encoding="utf-8"), bad_toml_raw)

    def test_doctor_json_vorpal_block_encoder_detection_and_check_updates(self) -> None:
        missing_venv = self.dir / "no-venv"
        srv = _MockReleaseServer()
        self.addCleanup(srv.close)
        srv.set_release("v0.12.0", _expected_platform_asset(), b"#!/bin/sh\necho vorpal 0.12.0\n")

        # 1) Missing vorpal + offline default (zero HTTP hits; exit 1 preserved from missing venv)
        doc_miss = self.run_tools(
            "doctor", "--venv", str(missing_venv), "--json",
            extra_env={"ASTACK_VORPAL_API_URL": srv.api_url},
        )
        self.assertEqual(doc_miss.returncode, 1, doc_miss.stderr)
        self.assertEqual(srv.api_hits, 0)
        vp_miss = json.loads(doc_miss.stdout)["vorpal"]
        self.assertFalse(vp_miss["found"])
        self.assertIsNone(vp_miss["path"])
        self.assertIsNone(vp_miss["version"])
        self.assertFalse(vp_miss["meets_min_0_11"])
        self.assertEqual(vp_miss["neural_encoder"], "none")
        self.assertEqual(
            set(vp_miss["mcp_configs"].keys()),
            {"claude", "codex", "cursor", "antigravity", "gemini", "devin", "pi"},
        )
        for h_cfg in vp_miss["mcp_configs"].values():
            self.assertIn("path", h_cfg)
            self.assertFalse(h_cfg["detected"])
            self.assertFalse(h_cfg["configured"])

        # 2) Old vorpal 0.8.5 -> found=True, meets_min_0_11=False
        _make_stub(self.stub_bin, "vorpal", 'echo "vorpal 0.8.5"\n')
        doc_old = self.run_tools("doctor", "--venv", str(missing_venv), "--json")
        vp_old = json.loads(doc_old.stdout)["vorpal"]
        self.assertTrue(vp_old["found"])
        self.assertEqual(vp_old["version"], "0.8.5")
        self.assertFalse(vp_old["meets_min_0_11"])

        # 3) Vorpal 0.11.0 + VORPAL_HOME/encoder.dir variants + configured MCP + --check-updates
        vorpal_stub = _make_stub(self.stub_bin, "vorpal", 'echo "vorpal 0.11.0"\n')
        self.vorpal_home.mkdir(parents=True, exist_ok=True)

        self.run_tools("vorpal", "configure-mcp", "--harness", "claude", "codex", "--vorpal-bin", str(vorpal_stub))

        for raw_enc, expected_enc in (
            (str(self.vorpal_home / "models" / "coderankembed-f16") + "\n", "semantic-f16"),
            (str(self.vorpal_home / "models" / "coderankembed-f32") + "\n", "semantic-f32"),
            (str(self.vorpal_home / "models" / "semantic-f16") + "\n", "semantic-f16"),
            ("semantic-f32\n", "semantic-f32"),
            ("/opt/custom/onnx-model\n", "custom:/opt/custom/onnx-model"),
        ):
            (self.vorpal_home / "encoder.dir").write_text(raw_enc, encoding="utf-8")
            doc_enc = self.run_tools("doctor", "--venv", str(missing_venv), "--json")
            vp_enc = json.loads(doc_enc.stdout)["vorpal"]
            self.assertTrue(vp_enc["meets_min_0_11"])
            self.assertEqual(vp_enc["neural_encoder"], expected_enc)
            self.assertTrue(vp_enc["mcp_configs"]["claude"]["configured"])
            self.assertTrue(vp_enc["mcp_configs"]["codex"]["configured"])
            self.assertFalse(vp_enc["mcp_configs"]["pi"]["configured"])

        # 4) --check-updates queries API and surfaces update_available without changing exit code
        doc_upd = self.run_tools(
            "doctor", "--venv", str(missing_venv), "--check-updates", "--json",
            extra_env={"ASTACK_VORPAL_API_URL": srv.api_url},
        )
        self.assertEqual(doc_upd.returncode, 1, doc_upd.stderr)
        self.assertEqual(srv.api_hits, 1)
        vp_upd = json.loads(doc_upd.stdout)["vorpal"]
        self.assertEqual(vp_upd["latest_version"], "0.12.0")
        self.assertTrue(vp_upd["update_available"])

        # Human-readable doctor output renders Vorpal section cleanly
        doc_human = self.run_tools(
            "doctor", "--venv", str(missing_venv), "--check-updates",
            extra_env={"ASTACK_VORPAL_API_URL": srv.api_url},
        )
        self.assertIn("Vorpal", doc_human.stdout)
        self.assertIn("v0.11.0", doc_human.stdout)
        self.assertIn("v0.12.0 available", doc_human.stdout)

    def test_detect_vorpal_neural_encoder_matches_coderankembed_and_semantic_paths(self) -> None:
        self.vorpal_home.mkdir(parents=True, exist_ok=True)
        missing_venv = self.dir / "no-venv"
        _make_stub(self.stub_bin, "vorpal", 'echo "vorpal 0.11.0"\n')
        for raw_enc, expected in (
            (str(self.vorpal_home / "models" / "coderankembed-f16") + "\n", "semantic-f16"),
            (str(self.vorpal_home / "models" / "coderankembed-f32") + "\n", "semantic-f32"),
            ("coderankembed-f16\n", "semantic-f16"),
            ("coderankembed-f32\n", "semantic-f32"),
            (str(self.vorpal_home / "models" / "semantic-f16") + "\n", "semantic-f16"),
            ("semantic-f32\n", "semantic-f32"),
            ("/opt/custom/model\n", "custom:/opt/custom/model"),
        ):
            (self.vorpal_home / "encoder.dir").write_text(raw_enc, encoding="utf-8")
            doc = self.run_tools("doctor", "--venv", str(missing_venv), "--json")
            self.assertEqual(json.loads(doc.stdout)["vorpal"]["neural_encoder"], expected, raw_enc)

    def test_download_verified_binary_smoke_test_before_replace_preserves_existing_binary(self) -> None:
        mod = _load_tools_module()
        dest = self.dir / "bin-smoke" / "vorpal"
        dest.parent.mkdir(parents=True)
        original = b"#!/bin/sh\necho vorpal 0.11.0\n"
        dest.write_bytes(original)
        dest.chmod(0o755)

        broken = b"#!/bin/sh\necho broken >&2\nexit 9\n"
        broken_sha = hashlib.sha256(broken).hexdigest()

        class _FakeResp:
            def __init__(self, data: bytes) -> None:
                self._bio = io.BytesIO(data)

            def read(self, n: int = -1) -> bytes:
                return self._bio.read(n)

            def __enter__(self):
                return self

            def __exit__(self, *exc) -> None:
                return None

        with mock.patch.object(mod, "_http_urlopen", return_value=_FakeResp(broken)):
            with self.assertRaises(RuntimeError) as ctx:
                mod._download_verified_binary("https://example.invalid/vorpal", broken_sha, dest, "vorpal-test")
        self.assertIn("smoke test failed", str(ctx.exception))
        self.assertEqual(dest.read_bytes(), original)
        self.assertEqual(list(dest.parent.glob("*.astack-tmp*")), [])

        good = b"#!/bin/sh\necho vorpal 0.12.0\n"
        good_sha = hashlib.sha256(good).hexdigest()
        with mock.patch.object(mod, "_http_urlopen", return_value=_FakeResp(good)):
            actual_sha, smoke_out = mod._download_verified_binary("https://example.invalid/vorpal", good_sha, dest, "vorpal-test")
        self.assertEqual(actual_sha, good_sha)
        self.assertEqual(smoke_out, "vorpal 0.12.0")
        self.assertEqual(dest.read_bytes(), good)
        self.assertEqual(list(dest.parent.glob("*.astack-tmp*")), [])

    def test_write_atomic_preserves_0600_mode_symlinks_and_cleans_temp_files(self) -> None:
        vorpal_stub = _make_stub(self.stub_bin, "vorpal", 'echo "vorpal 0.11.0"\n')

        # (a) Existing 0o600 ~/.claude.json stays 0o600 after vorpal configure-mcp
        claude_cfg = self.fake_home / ".claude.json"
        claude_cfg.write_text('{"numStartups": 1}\n', encoding="utf-8")
        if os.name != "nt":
            claude_cfg.chmod(0o600)

        # (b) Symlinked dotfiles config remains a symlink pointing to the updated target
        dotfiles_dir = self.dir / "dotfiles"
        dotfiles_dir.mkdir()
        real_cursor_cfg = dotfiles_dir / "cursor-mcp.json"
        real_cursor_cfg.write_text('{"mcpServers": {}}\n', encoding="utf-8")
        if os.name != "nt":
            real_cursor_cfg.chmod(0o600)
        cursor_link = self.fake_home / ".cursor" / "mcp.json"
        cursor_link.parent.mkdir(parents=True)
        cursor_link.symlink_to(real_cursor_cfg)

        res = self.run_tools(
            "vorpal", "configure-mcp",
            "--harness", "claude", "cursor", "codex",
            "--vorpal-bin", str(vorpal_stub),
            "--json",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(claude_cfg.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(real_cursor_cfg.stat().st_mode), 0o600)
            # Newly created Codex MCP config also gets 0o600
            codex_cfg = self.fake_home / ".codex" / "config.toml"
            self.assertEqual(stat.S_IMODE(codex_cfg.stat().st_mode), 0o600)
        # Symlink stayed intact and updated target file
        self.assertTrue(cursor_link.is_symlink())
        self.assertEqual(cursor_link.resolve(), real_cursor_cfg.resolve())
        updated_target = json.loads(real_cursor_cfg.read_text(encoding="utf-8"))
        self.assertEqual(updated_target["mcpServers"]["vorpal"]["command"], str(vorpal_stub.resolve()))
        # (c) No .astack-tmp files left behind
        self.assertEqual(list(self.fake_home.rglob("*.astack-tmp*")), [])
        self.assertEqual(list(dotfiles_dir.rglob("*.astack-tmp*")), [])

    def test_http_request_auth_and_safe_redirect_handler(self) -> None:
        mod = _load_tools_module()
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_secret_token"}, clear=False):
            # (a) non-loopback http:// is rejected (never leaks GITHUB_TOKEN over cleartext); loopback http:// gets NO Authorization
            with self.assertRaises(ValueError):
                mod._build_http_request("http://api.github.com/repos/hyper-light/vorpal/releases/latest", accept_json=True)
            req_loop = mod._build_http_request("http://127.0.0.1:9999/releases/latest", accept_json=True)
            self.assertFalse(req_loop.has_header("Authorization"))
            self.assertNotIn("Authorization", req_loop.headers)
            self.assertNotIn("Authorization", req_loop.unredirected_hdrs)
            # Harness alias normalization covers both agy and cursor-agent
            self.assertEqual(mod._parse_mcp_harness_selection([["agy", "cursor-agent"]]), (False, ["antigravity", "cursor"]))

            # (b) https://api.github.com/... puts Authorization in unredirected_hdrs ONLY
            req_https = mod._build_http_request("https://api.github.com/repos/hyper-light/vorpal/releases/latest", accept_json=True)
            self.assertNotIn("Authorization", req_https.headers)
            self.assertEqual(req_https.unredirected_hdrs.get("Authorization"), "Bearer ghp_secret_token")

        handler = mod._SafeRedirectHandler()
        # (c) https -> http, ftp://, file://, and non-loopback http redirects raise URLError
        https_req = urllib.request.Request(
            "https://api.github.com/repos/hyper-light/vorpal/releases/latest",
            headers={"Authorization": "Bearer secret"},
        )
        for bad_target in (
            "http://api.github.com/downgrade",
            "http://127.0.0.1:8080/downgrade",
            "ftp://example.com/file",
            "file:///etc/passwd",
        ):
            with self.assertRaises(urllib.error.URLError, msg=f"expected URLError for {bad_target}"):
                handler.redirect_request(https_req, None, 302, "Found", {}, bad_target)

        loopback_req = urllib.request.Request("http://127.0.0.1:9999/releases/latest")
        with self.assertRaises(urllib.error.URLError):
            handler.redirect_request(loopback_req, None, 302, "Found", {}, "http://example.com/evil")
        # Loopback http -> loopback http is allowed
        ok_loop = handler.redirect_request(loopback_req, None, 302, "Found", {}, "http://localhost:9999/download/vorpal")
        self.assertIsNotNone(ok_loop)

        # (d) Cross-host https -> https redirect strips Authorization from both headers and unredirected_hdrs
        cross_req = urllib.request.Request(
            "https://api.github.com/releases/download/v0.11.0/vorpal",
            headers={"Authorization": "Bearer secret", "User-Agent": "astack-tools"},
        )
        cross_req.add_unredirected_header("Authorization", "Bearer secret")
        redirected = handler.redirect_request(
            cross_req, None, 302, "Found", {}, "https://objects.githubusercontent.com/blob/123"
        )
        self.assertIsNotNone(redirected)
        self.assertFalse(redirected.has_header("Authorization"))
        self.assertNotIn("Authorization", redirected.headers)
        self.assertNotIn("Authorization", redirected.unredirected_hdrs)

    def test_codex_toml_multiline_quotes_and_python39_fallback_fail_closed(self) -> None:
        mod = _load_tools_module()
        valid_toml = (
            'note = """say "hi""""\n'
            "prompt = '''it's 'ok''''\n"
            '[profiles.fast]\n'
            'model = "gpt-5"\n'
        )
        # (a) Passes with tomllib (when available) AND with tomllib=None
        updated, changed = mod._update_codex_toml(valid_toml, "/usr/local/bin/vorpal", ["mcp", "--projects"])
        self.assertTrue(changed)
        self.assertIn("[mcp_servers.vorpal]", updated)
        if tomllib is not None:
            parsed = tomllib.loads(updated)
            self.assertEqual(parsed["note"], 'say "hi"')
            self.assertEqual(parsed["prompt"], "it's 'ok'")

        with mock.patch.object(mod, "tomllib", None):
            updated_fb, changed_fb = mod._update_codex_toml(valid_toml, "/usr/local/bin/vorpal", ["mcp", "--projects"])
            self.assertTrue(changed_fb)
            self.assertIn("[mcp_servers.vorpal]", updated_fb)
            # 6 consecutive quotes in closer raises ValueError
            with self.assertRaises(ValueError):
                mod._toml_validate_basic('bad = """hello""""""\n')

            # (b) Python 3.9/3.10 fallback fails closed on duplicate tables, inline [mcp_servers] vorpal,
            #     dotted [mcp_servers] vorpal.command, and top-level mcp_servers.vorpal.*
            for conflict_toml in (
                '[mcp_servers.vorpal]\ncommand = "/a"\n[mcp_servers.vorpal]\ncommand = "/b"\n',
                '[mcp_servers]\nvorpal = { command = "x" }\n',
                '[mcp_servers]\nvorpal.command = "x"\n',
                'mcp_servers.vorpal.command = "x"\n',
                'mcp_servers.vorpal = { command = "x" }\n',
            ):
                with self.assertRaises(ValueError, msg=f"expected fail-closed ValueError for:\n{conflict_toml}"):
                    mod._update_codex_toml(conflict_toml, "/usr/local/bin/vorpal", ["mcp", "--projects"])

            # (c) Single-line '''...''' and """...""" parse cleanly on tomllib=None and stay idempotent
            triple_lit = (
                "[mcp_servers.vorpal]\n"
                "command = '''/usr/local/bin/vorpal'''\n"
                'args = ["mcp", "--projects"]\n'
            )
            self.assertEqual(mod._toml_parse_string_literal("'''/usr/local/bin/vorpal'''"), "/usr/local/bin/vorpal")
            self.assertEqual(mod._toml_parse_string_literal('"""/usr/local/bin/vorpal"""'), "/usr/local/bin/vorpal")
            out_t, ch_t = mod._update_codex_toml(triple_lit, "/usr/local/bin/vorpal", ["mcp", "--projects"])
            self.assertFalse(ch_t)
            self.assertEqual(out_t, triple_lit)

    def test_vorpal_index_missing_binary_no_mutations_and_configure_mcp_next_step_and_settings(self) -> None:
        # 1) Missing vorpal binary on `vorpal index` must NOT mutate .git/info/exclude or create dirs
        repo = self.dir / "NoVorpalRepo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        exclude_file = repo / ".git" / "info" / "exclude"
        exclude_before = exclude_file.read_text(encoding="utf-8")

        empty_bin = self.dir / "empty-bin"
        empty_bin.mkdir()
        res_miss = self.run_tools("vorpal", "index", str(repo), path_dir=empty_bin)
        self.assertEqual(res_miss.returncode, 1)
        self.assertIn("vorpal binary not found", res_miss.stderr)
        self.assertEqual(exclude_file.read_text(encoding="utf-8"), exclude_before)
        self.assertFalse((repo / ".vorpal").exists())

        res_miss_ext = self.run_tools("vorpal", "index", str(repo), "--external", path_dir=empty_bin)
        self.assertEqual(res_miss_ext.returncode, 1)
        self.assertFalse((self.astack_home / "novorpalrepo").exists())

        # 2) `vorpal configure-mcp` includes next_step when mode=projects without --enroll, omits when enrolled,
        #    and honors settings.json vorpal.mcp_mode & vorpal.mcp_profile unless overridden on CLI
        vorpal_stub = _make_stub(
            self.stub_bin,
            "vorpal",
            'if [ "$1" = "mcp" ] && [ "$2" = "allow" ]; then exit 0; fi\n'
            'echo "vorpal 0.11.0"\n',
        )
        res_no_enr = self.run_tools(
            "vorpal", "configure-mcp", "--harness", "claude", "--vorpal-bin", str(vorpal_stub), "--json",
        )
        self.assertEqual(res_no_enr.returncode, 0, res_no_enr.stderr)
        d_no_enr = json.loads(res_no_enr.stdout)
        self.assertIn("vorpal mcp allow <repo>", d_no_enr.get("next_step", ""))

        res_human = self.run_tools(
            "vorpal", "configure-mcp", "--harness", "claude", "--vorpal-bin", str(vorpal_stub),
        )
        self.assertEqual(res_human.returncode, 0, res_human.stderr)
        self.assertIn("vorpal mcp allow <repo>", res_human.stdout)

        res_enr = self.run_tools(
            "vorpal", "configure-mcp", "--harness", "claude", "--vorpal-bin", str(vorpal_stub),
            "--enroll", str(repo), "--json",
        )
        self.assertEqual(res_enr.returncode, 0, res_enr.stderr)
        self.assertNotIn("next_step", json.loads(res_enr.stdout))

        # settings.json vorpal.mcp_mode & vorpal.mcp_profile honored by default; CLI overrides win
        xdg_settings = self.xdg_config / "astack" / "settings.json"
        xdg_settings.parent.mkdir(parents=True, exist_ok=True)
        xdg_settings.write_text(
            json.dumps({"vorpal": {"mcp_mode": "per-repo", "mcp_profile": "scout"}}),
            encoding="utf-8",
        )
        res_from_cfg = self.run_tools(
            "vorpal", "configure-mcp", "--harness", "cursor", "--repo", str(repo),
            "--vorpal-bin", str(vorpal_stub), "--json",
        )
        self.assertEqual(res_from_cfg.returncode, 0, res_from_cfg.stderr)
        d_cfg = json.loads(res_from_cfg.stdout)
        self.assertEqual(d_cfg["mode"], "per-repo")
        self.assertEqual(d_cfg["profile"], "scout")
        self.assertEqual(d_cfg["args"], ["mcp", "--index", str((repo / ".vorpal" / "index").resolve()), "--profile", "scout"])

        res_cli_ovr = self.run_tools(
            "vorpal", "configure-mcp", "--harness", "cursor", "--mode", "projects", "--profile", "analysis",
            "--vorpal-bin", str(vorpal_stub), "--json",
        )
        self.assertEqual(res_cli_ovr.returncode, 0, res_cli_ovr.stderr)
        d_ovr = json.loads(res_cli_ovr.stdout)
        self.assertEqual(d_ovr["mode"], "projects")
        self.assertEqual(d_ovr["profile"], "analysis")
        self.assertEqual(d_ovr["args"], ["mcp", "--projects", "--profile", "analysis"])

    def test_doctor_json_includes_offline_tls_diagnostics_and_respects_settings(self) -> None:
        settings_path = self.dir / "tls-settings.json"
        settings_path.write_text(json.dumps({"tls": {"strict_x509": False}}), encoding="utf-8")
        res = self.run_tools(
            "doctor",
            "--venv", str(self.dir / "nonexistent-venv"),
            "--settings", str(settings_path),
            "--json",
        )
        # Missing venv core packages -> doctor exits 1 as usual (TLS never alters core_ready exit code)
        self.assertEqual(res.returncode, 1, res.stderr)
        data = json.loads(res.stdout)
        self.assertIn("tls", data)
        tls = data["tls"]
        for key in (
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
        ):
            self.assertIn(key, tls)
        self.assertFalse(tls["strict_x509"])
        self.assertIsNone(tls["config_error"])

        # Human doctor output includes TLS summary section
        res_human = self.run_tools(
            "doctor",
            "--venv", str(self.dir / "nonexistent-venv"),
            "--settings", str(settings_path),
        )
        self.assertEqual(res_human.returncode, 1)
        self.assertIn("TLS", res_human.stdout)
        self.assertIn("strict x509: False", res_human.stdout)

        # Invalid TLS settings on install-vorpal fails closed with exit 2
        bad_settings = self.dir / "bad-tls.json"
        bad_settings.write_text(json.dumps({"tls": {"insecure": True}}), encoding="utf-8")
        res_bad = self.run_tools(
            "install-vorpal",
            "--check",
            "--api-url", "https://api.github.com/repos/hyper-light/vorpal/releases/latest",
            "--settings", str(bad_settings),
        )
        self.assertEqual(res_bad.returncode, 2)
        self.assertIn("insecure", res_bad.stderr)


if __name__ == "__main__":
    unittest.main()

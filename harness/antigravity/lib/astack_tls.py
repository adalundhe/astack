"""Corporate CA / TLS inspection proxy support for astack (Python 3.9+ stdlib-only).

Resolves enterprise CA bundles, additive extra CA certificates, optional `truststore`
OS trust store integration (without monkey-patching `ssl`), curated Linux distro CA
bundles for portable Pythons, strict X.509 policy (`VERIFY_X509_STRICT`), fail-fast
TLS error classification/formatting, subprocess CA propagation, and offline doctor
diagnostics.

Security invariants:
- Never disables certificate verification (`CERT_NONE`) or hostname verification.
- Never clears `ssl.VERIFY_X509_PARTIAL_CHAIN`.
- Never calls `truststore.inject_into_ssl()`.
- Fails closed (`TLSConfigError`) on missing, unreadable, invalid PEM, or invalid schema.
- Sanitizes URLs in error messages so credentials/tokens/queries are never leaked.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import ssl
import stat
import sys
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib import parse as urllib_parse

_ALLOWED_TLS_KEYS = frozenset({
    "ca_bundle",
    "extra_ca_certs",
    "strict_x509",
    "use_system_trust_store",
})

_EXPLICIT_CA_BUNDLE_ENV_VARS: Tuple[str, ...] = (
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
)

_EXPLICIT_REPLACEMENT_SOURCES = frozenset({
    "ASTACK_CA_BUNDLE",
    "settings:tls.ca_bundle",
})

LINUX_DISTRO_CA_BUNDLES: Tuple[str, ...] = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
    "/etc/ssl/ca-bundle.pem",
    "/etc/ssl/cert.pem",
)

_PEM_CERT_MARKER = b"-----BEGIN CERTIFICATE-----"

_BOOL_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_BOOL_FALSE_VALUES = frozenset({"0", "false", "no", "off"})

# OpenSSL 3.x / 4.x X509_V_ERR_* strict validation error codes (85..94)
_STRICT_X509_VERIFY_CODES = frozenset({85, 86, 87, 88, 89, 90, 91, 92, 93, 94})

_STRICT_X509_MESSAGE_PATTERNS: Tuple[str, ...] = (
    "basic constraints of ca cert not marked critical",
    "missing authority key identifier",
    "missing subject key identifier",
    "ca cert does not include key usage",
    "authority key identifier marked critical",
    "subject key identifier marked critical",
    "extensions require version 3",
    "explicit parameters",
)

# OpenSSL X509_V_ERR_* untrusted / unknown issuer error codes
_UNTRUSTED_ISSUER_VERIFY_CODES = frozenset({18, 19, 20, 21})

_UNTRUSTED_ISSUER_MESSAGE_PATTERNS: Tuple[str, ...] = (
    "unable to get local issuer",
    "unable to get issuer certificate",
    "unable to verify the first certificate",
    "self-signed",
    "self signed",
    "unknown ca",
    "unknown authority",
    "cert_untrusted",
)

_CERT_VERIFY_ERROR_TOKENS: Tuple[str, ...] = (
    "CERTIFICATE_VERIFY_FAILED",
    "UNKNOWN_CA",
    "BAD_CERTIFICATE",
    "SELF_SIGNED_CERT",
    "CERT_UNTRUSTED",
    "UNABLE_TO_GET_ISSUER_CERT",
    "CERT_HAS_EXPIRED",
    "CERT_NOT_YET_VALID",
    "HOSTNAME_MISMATCH",
)

_DOCTOR_CA_ENV_VARS: Tuple[str, ...] = (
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


class TLSConfigError(ValueError):
    """Non-retryable fail-closed TLS configuration or CA bundle error (exit 2)."""


@dataclass(frozen=True)
class TLSConfig:
    ca_bundle: Optional[Path]
    ca_bundle_source: str
    extra_ca_certs: Tuple[Path, ...]
    extra_ca_sources: Tuple[Tuple[str, Path], ...]
    strict_x509: bool
    strict_x509_source: str
    use_system_trust_store: bool
    settings_path: Path


def default_settings_path(environ: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve `$XDG_CONFIG_HOME/astack/settings.json` (default `~/.config/astack/settings.json`)."""
    env = os.environ if environ is None else environ
    xdg = (env.get("XDG_CONFIG_HOME") or "").strip()
    if xdg:
        return Path(xdg).expanduser() / "astack" / "settings.json"
    if environ is not None:
        home_env = (env.get("HOME") or env.get("USERPROFILE") or "").strip()
        if home_env:
            return Path(home_env).expanduser() / ".config" / "astack" / "settings.json"
    return Path.home() / ".config" / "astack" / "settings.json"


def _import_truststore() -> Any:
    """Return the `truststore` module if installed, without ever calling `inject_into_ssl()`."""
    try:
        import truststore  # type: ignore[import-not-found]
    except ImportError:
        return None
    if not hasattr(truststore, "SSLContext"):
        return None
    return truststore


def _validate_pem_file(path: Path, source: str) -> Path:
    """Validate that `path` is a regular, readable, non-empty PEM certificate file."""
    expanded = path.expanduser()
    try:
        st = expanded.stat()
    except FileNotFoundError as exc:
        raise TLSConfigError(f"TLS CA file from {source} does not exist: {expanded}") from exc
    except OSError as exc:
        raise TLSConfigError(f"TLS CA file from {source} cannot be accessed ({expanded}): {exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise TLSConfigError(f"TLS CA path from {source} is not a regular file: {expanded}")
    try:
        raw = expanded.read_bytes()
    except OSError as exc:
        raise TLSConfigError(f"TLS CA file from {source} is not readable ({expanded}): {exc}") from exc
    if not raw.strip():
        raise TLSConfigError(f"TLS CA file from {source} is empty: {expanded}")
    if _PEM_CERT_MARKER not in raw:
        raise TLSConfigError(
            f"TLS CA file from {source} does not contain a PEM certificate "
            f"('-----BEGIN CERTIFICATE-----'): {expanded}"
        )
    return expanded


def _parse_bool_env(raw: str, env_name: str) -> bool:
    val = raw.strip().lower()
    if val in _BOOL_TRUE_VALUES:
        return True
    if val in _BOOL_FALSE_VALUES:
        return False
    raise TLSConfigError(
        f"invalid {env_name} value {raw!r}: expected one of 1/0, true/false, yes/no, on/off"
    )


def _load_tls_block(path: Path, *, explicit: bool = False) -> Dict[str, Any]:
    """Load and strictly validate the optional `tls` object from `settings.json`."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return {}
    except PermissionError as exc:
        if not explicit:
            return {}
        raise TLSConfigError(f"failed to access settings file {path}: {exc}") from exc
    except OSError as exc:
        if not explicit:
            return {}
        raise TLSConfigError(f"failed to access settings file {path}: {exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise TLSConfigError(f"settings path is not a regular file: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TLSConfigError(f"failed to parse settings file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise TLSConfigError(f"settings file {path} must contain a JSON object")
    if "tls" not in data:
        return {}
    tls_raw = data["tls"]
    if not isinstance(tls_raw, dict):
        raise TLSConfigError(f"settings file {path} field 'tls' must be a JSON object")

    unknown = sorted(set(tls_raw.keys()) - _ALLOWED_TLS_KEYS)
    if unknown:
        allowed = ", ".join(sorted(_ALLOWED_TLS_KEYS))
        raise TLSConfigError(
            f"unknown key(s) in {path} 'tls' block: {', '.join(unknown)} (allowed: {allowed})"
        )

    parsed: Dict[str, Any] = {}
    if "ca_bundle" in tls_raw:
        val = tls_raw["ca_bundle"]
        if not isinstance(val, str) or not val.strip():
            raise TLSConfigError(
                f"settings file {path} field 'tls.ca_bundle' must be a non-empty string path"
            )
        parsed["ca_bundle"] = val.strip()

    if "extra_ca_certs" in tls_raw:
        val = tls_raw["extra_ca_certs"]
        if isinstance(val, str):
            if not val.strip():
                raise TLSConfigError(
                    f"settings file {path} field 'tls.extra_ca_certs' must be a non-empty string or list of paths"
                )
            parsed["extra_ca_certs"] = [val.strip()]
        elif isinstance(val, list):
            items: List[str] = []
            for idx, entry in enumerate(val):
                if not isinstance(entry, str) or not entry.strip():
                    raise TLSConfigError(
                        f"settings file {path} field 'tls.extra_ca_certs[{idx}]' must be a non-empty string path"
                    )
                items.append(entry.strip())
            parsed["extra_ca_certs"] = items
        else:
            raise TLSConfigError(
                f"settings file {path} field 'tls.extra_ca_certs' must be a string path or list of string paths"
            )

    if "strict_x509" in tls_raw:
        val = tls_raw["strict_x509"]
        if not isinstance(val, bool):
            raise TLSConfigError(f"settings file {path} field 'tls.strict_x509' must be a boolean")
        parsed["strict_x509"] = val

    if "use_system_trust_store" in tls_raw:
        val = tls_raw["use_system_trust_store"]
        if not isinstance(val, bool):
            raise TLSConfigError(
                f"settings file {path} field 'tls.use_system_trust_store' must be a boolean"
            )
        parsed["use_system_trust_store"] = val

    return parsed


def _is_linux_system_cafile(cafile: Optional[str]) -> bool:
    if not cafile:
        return False
    norm = os.path.normpath(cafile)
    return norm.startswith("/etc/ssl/") or norm.startswith("/etc/pki/")


def _find_linux_distro_ca_bundle() -> Optional[Path]:
    """Return first readable curated Linux distro CA bundle when portable Python lacks system roots."""
    dvp = ssl.get_default_verify_paths()
    active_cafile = dvp.openssl_cafile
    if active_cafile and _is_linux_system_cafile(active_cafile):
        try:
            st = Path(active_cafile).stat()
            if stat.S_ISREG(st.st_mode) and st.st_size > 0:
                return None
        except OSError:
            pass
    for candidate in LINUX_DISTRO_CA_BUNDLES:
        p = Path(candidate)
        try:
            st = p.stat()
            if stat.S_ISREG(st.st_mode) and st.st_size > 0 and os.access(p, os.R_OK):
                return p
        except OSError:
            continue
    return None


def _dedupe_key(path: Path) -> str:
    try:
        return os.path.normcase(str(path.resolve()))
    except OSError:
        return os.path.normcase(str(path))


def resolve_tls_config(
    settings_path: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> TLSConfig:
    """Resolve effective TLS configuration with strict fail-closed validation."""
    env = os.environ if environ is None else environ
    explicit_settings = settings_path is not None
    resolved_settings = (
        Path(settings_path).expanduser()
        if explicit_settings
        else default_settings_path(env)
    )
    tls_settings = _load_tls_block(resolved_settings, explicit=explicit_settings)

    use_system_trust_store: bool = tls_settings.get("use_system_trust_store", True)

    # 1. Strict X.509 policy: ASTACK_TLS_STRICT > settings.json > True
    raw_strict = (env.get("ASTACK_TLS_STRICT") or "").strip()
    if raw_strict:
        strict_x509 = _parse_bool_env(raw_strict, "ASTACK_TLS_STRICT")
        strict_x509_source = "ASTACK_TLS_STRICT"
    elif "strict_x509" in tls_settings:
        strict_x509 = bool(tls_settings["strict_x509"])
        strict_x509_source = "settings:tls.strict_x509"
    else:
        strict_x509 = True
        strict_x509_source = "default"

    # 2. Additive extra CA certs: ASTACK_EXTRA_CA_CERTS + settings.json + NODE_EXTRA_CA_CERTS
    extra_pairs: List[Tuple[str, Path]] = []
    seen_extra: set[str] = set()

    def add_extra(source: str, raw_path: str) -> None:
        validated = _validate_pem_file(Path(raw_path), source)
        key = _dedupe_key(validated)
        if key not in seen_extra:
            seen_extra.add(key)
            extra_pairs.append((source, validated))

    raw_astack_extra = env.get("ASTACK_EXTRA_CA_CERTS")
    if raw_astack_extra:
        segments = [seg.strip() for seg in raw_astack_extra.split(os.pathsep) if seg.strip()]
        if not segments:
            raise TLSConfigError(
                f"ASTACK_EXTRA_CA_CERTS is set ({raw_astack_extra!r}) but contains no valid file paths"
            )
        for seg in segments:
            add_extra("ASTACK_EXTRA_CA_CERTS", seg)

    for cfg_extra in tls_settings.get("extra_ca_certs", ()):
        add_extra("settings:tls.extra_ca_certs", cfg_extra)

    raw_node_extra = (env.get("NODE_EXTRA_CA_CERTS") or "").strip()
    if raw_node_extra:
        add_extra("NODE_EXTRA_CA_CERTS", raw_node_extra)

    extra_ca_certs = tuple(p for _, p in extra_pairs)
    extra_ca_sources = tuple(extra_pairs)

    # 3. Replacement CA bundle (first non-empty wins):
    #    ASTACK_CA_BUNDLE > settings:tls.ca_bundle > SSL_CERT_FILE > REQUESTS_CA_BUNDLE > CURL_CA_BUNDLE
    ca_bundle: Optional[Path] = None
    ca_bundle_source = "openssl-default"

    raw_astack_ca = (env.get("ASTACK_CA_BUNDLE") or "").strip()
    if raw_astack_ca:
        ca_bundle = _validate_pem_file(Path(raw_astack_ca), "ASTACK_CA_BUNDLE")
        ca_bundle_source = "ASTACK_CA_BUNDLE"
    elif "ca_bundle" in tls_settings:
        ca_bundle = _validate_pem_file(Path(tls_settings["ca_bundle"]), "settings:tls.ca_bundle")
        ca_bundle_source = "settings:tls.ca_bundle"
    else:
        for env_name in _EXPLICIT_CA_BUNDLE_ENV_VARS:
            raw_val = (env.get(env_name) or "").strip()
            if raw_val:
                ca_bundle = _validate_pem_file(Path(raw_val), env_name)
                ca_bundle_source = env_name
                break

    if ca_bundle is None:
        if (
            use_system_trust_store
            and not extra_ca_certs
            and not (env.get("SSL_CERT_DIR") or "").strip()
            and sys.version_info >= (3, 10)
            and _import_truststore() is not None
        ):
            ca_bundle_source = "truststore"
        elif (
            sys.platform.startswith("linux")
            and use_system_trust_store
            and not (env.get("SSL_CERT_DIR") or "").strip()
        ):
            distro = _find_linux_distro_ca_bundle()
            if distro is not None:
                ca_bundle = distro
                ca_bundle_source = "linux-distro"

    return TLSConfig(
        ca_bundle=ca_bundle,
        ca_bundle_source=ca_bundle_source,
        extra_ca_certs=extra_ca_certs,
        extra_ca_sources=extra_ca_sources,
        strict_x509=strict_x509,
        strict_x509_source=strict_x509_source,
        use_system_trust_store=use_system_trust_store,
        settings_path=resolved_settings,
    )


def build_ssl_context(
    settings_path: Optional[Path] = None,
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> ssl.SSLContext:
    """Build a verified client SSLContext honoring enterprise CA configuration."""
    cfg = resolve_tls_config(settings_path=settings_path, environ=environ)

    if cfg.ca_bundle_source == "truststore":
        ts = _import_truststore()
        if ts is not None:
            ctx = ts.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            try:
                ctx.check_hostname = True
                ctx.verify_mode = ssl.CERT_REQUIRED
            except (AttributeError, NotImplementedError, TypeError, ValueError):
                pass
            if not cfg.strict_x509 and hasattr(ssl, "VERIFY_X509_STRICT"):
                try:
                    ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
                except (AttributeError, NotImplementedError, TypeError, ValueError):
                    pass
            return ctx

    if cfg.ca_bundle is not None:
        try:
            ctx = ssl.create_default_context(
                purpose=ssl.Purpose.SERVER_AUTH,
                cafile=str(cfg.ca_bundle),
            )
        except (ssl.SSLError, OSError) as exc:
            raise TLSConfigError(
                f"failed to load CA bundle from {cfg.ca_bundle_source} ({cfg.ca_bundle}): {exc}"
            ) from exc
    else:
        ctx = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH)

    for src, extra_path in cfg.extra_ca_sources:
        try:
            ctx.load_verify_locations(cafile=str(extra_path))
        except (ssl.SSLError, OSError) as exc:
            raise TLSConfigError(
                f"failed to load extra CA certificate from {src} ({extra_path}): {exc}"
            ) from exc

    if not cfg.strict_x509 and hasattr(ssl, "VERIFY_X509_STRICT"):
        ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT

    # Invariant: always require full certificate + hostname verification; never clear PARTIAL_CHAIN
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    return ctx


def extract_ssl_error(exc: BaseException) -> Optional[ssl.SSLError]:
    """Walk exception reason/cause/context/args cycle-safely and return the first ssl.SSLError."""
    stack: List[Any] = [exc]
    seen: set[int] = set()
    while stack:
        cur = stack.pop()
        if not isinstance(cur, BaseException):
            continue
        obj_id = id(cur)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        if isinstance(cur, ssl.SSLError):
            return cur
        # Push lower-priority links first so `.reason` is inspected first
        args = getattr(cur, "args", ())
        if isinstance(args, tuple):
            for item in reversed(args):
                if isinstance(item, BaseException):
                    stack.append(item)
        if cur.__context__ is not None:
            stack.append(cur.__context__)
        if cur.__cause__ is not None:
            stack.append(cur.__cause__)
        reason = getattr(cur, "reason", None)
        if isinstance(reason, BaseException):
            stack.append(reason)
    return None


def is_cert_verification_error(exc: BaseException) -> bool:
    """Return True ONLY for deterministic certificate/CA verification failures (never transient drops)."""
    err = extract_ssl_error(exc)
    if err is None:
        return False
    if isinstance(err, (ssl.SSLEOFError, ssl.SSLWantReadError, ssl.SSLWantWriteError)):
        return False
    if isinstance(err, ssl.SSLCertVerificationError):
        return True
    reason_upper = str(getattr(err, "reason", None) or "").upper()
    msg_upper = str(err).upper()
    return any(tok in reason_upper or tok in msg_upper for tok in _CERT_VERIFY_ERROR_TOKENS)


def is_strict_x509_error(exc: BaseException) -> bool:
    """Return True when OpenSSL's VERIFY_X509_STRICT rejected a non-RFC-5280 CA/certificate."""
    err = extract_ssl_error(exc)
    if err is None:
        return False
    verify_code = getattr(err, "verify_code", None)
    if isinstance(verify_code, int) and verify_code in _STRICT_X509_VERIFY_CODES:
        return True
    combined = f"{getattr(err, 'verify_message', '') or ''} {err}".lower()
    return any(pat in combined for pat in _STRICT_X509_MESSAGE_PATTERNS)


def _is_untrusted_issuer_error(exc: BaseException) -> bool:
    err = extract_ssl_error(exc)
    if err is None:
        return False
    verify_code = getattr(err, "verify_code", None)
    if isinstance(verify_code, int) and verify_code in _UNTRUSTED_ISSUER_VERIFY_CODES:
        return True
    combined = f"{getattr(err, 'verify_message', '') or ''} {err}".lower()
    return any(pat in combined for pat in _UNTRUSTED_ISSUER_MESSAGE_PATTERNS)


def sanitize_url_for_error(url: str) -> str:
    """Return `scheme://host[:port]` with userinfo, path, query, and fragment stripped."""
    try:
        parsed = urllib_parse.urlsplit((url or "").strip())
    except ValueError:
        return "<redacted-url>"
    scheme = (parsed.scheme or "").lower()
    hostname = parsed.hostname
    if not scheme or not hostname:
        return "<redacted-url>"
    host_part = f"[{hostname}]" if ":" in hostname else hostname
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is not None:
        host_part = f"{host_part}:{port}"
    return f"{scheme}://{host_part}"


def format_tls_error(
    url: str,
    exc: BaseException,
    *,
    settings_path: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> str:
    """Format a secret-free, actionable TLS error message with targeted remediation."""
    safe_url = sanitize_url_for_error(url)
    host = urllib_parse.urlsplit(safe_url).hostname or safe_url
    err = extract_ssl_error(exc)
    verify_msg = getattr(err, "verify_message", None) if err is not None else None
    detail = str(verify_msg or err or exc).strip()
    if len(detail) > 220:
        detail = detail[:217].rstrip() + "..."

    py_ver = ".".join(map(str, sys.version_info[:3]))
    ca_desc = "unknown"
    strict_desc = "unknown"
    try:
        cfg = resolve_tls_config(settings_path=settings_path, environ=environ)
        ca_desc = cfg.ca_bundle_source
        if cfg.extra_ca_certs:
            ca_desc = f"{ca_desc} + {len(cfg.extra_ca_certs)} extra CA(s)"
        strict_desc = str(cfg.strict_x509).lower()
    except TLSConfigError:
        ca_desc = "config-error"

    env_summary = f"Python {py_ver}, {ssl.OPENSSL_VERSION}, CA={ca_desc}, strict_x509={strict_desc}"

    if is_strict_x509_error(exc):
        return (
            f"TLS verification failed for {safe_url}: {detail} ({env_summary}). "
            f"Python 3.13+ VERIFY_X509_STRICT rejected a corporate/proxy CA certificate. "
            f'Fix: add `"tls": {{"strict_x509": false}}` to ~/.config/astack/settings.json '
            f"(or set ASTACK_TLS_STRICT=0), or install `truststore` on Python 3.10+. "
            f"Run `astack-tools doctor --json` to inspect active TLS settings."
        )

    if _is_untrusted_issuer_error(exc):
        return (
            f"TLS verification failed for {safe_url}: {detail} ({env_summary}). "
            f"Active CA store does not trust the certificate issuer for {host} "
            f"(common behind Zscaler or corporate TLS inspection proxies). "
            f"Fix: run `astack-tools doctor --json`, set ASTACK_EXTRA_CA_CERTS or ASTACK_CA_BUNDLE "
            f'(or ~/.config/astack/settings.json `"tls": {{"extra_ca_certs": ...}}` / `"ca_bundle": ...`), '
            f"or install `truststore` on Python 3.10+."
        )

    return f"TLS certificate verification failed for {safe_url}: {detail} ({env_summary})."


def subprocess_tls_env(
    base_env: Mapping[str, str],
    *,
    settings_path: Optional[Path] = None,
    tool: str = "generic",
) -> Dict[str, str]:
    """Return a copy of `base_env` with safe replacement-CA and system-trust propagation."""
    env: Dict[str, str] = dict(base_env)
    cfg = resolve_tls_config(settings_path=settings_path, environ=env)

    # Only propagate explicit REPLACEMENT CA bundles (never extra_ca_certs, which lack public roots!)
    if cfg.ca_bundle is not None and cfg.ca_bundle_source in _EXPLICIT_REPLACEMENT_SOURCES:
        ca_str = str(cfg.ca_bundle)
        env["SSL_CERT_FILE"] = ca_str
        if tool in ("uv", "pip", "python"):
            env["PIP_CERT"] = ca_str
            env["REQUESTS_CA_BUNDLE"] = ca_str
            if not (env.get("GIT_SSL_CAINFO") or "").strip():
                env["GIT_SSL_CAINFO"] = ca_str
        elif tool == "git":
            if not (env.get("GIT_SSL_CAINFO") or "").strip():
                env["GIT_SSL_CAINFO"] = ca_str

    if tool == "uv" and cfg.use_system_trust_store and "UV_SYSTEM_CERTS" not in env:
        env["UV_SYSTEM_CERTS"] = "true"

    return env


def inspect_tls(
    settings_path: Optional[Path] = None,
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Return 100% offline, secret-free TLS diagnostics for `astack-tools doctor --json`."""
    env = os.environ if environ is None else environ
    resolved_settings = (
        Path(settings_path).expanduser()
        if settings_path is not None
        else default_settings_path(env)
    )
    default_ctx = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH)
    strict_flag = getattr(ssl, "VERIFY_X509_STRICT", 0)
    default_strict = bool(strict_flag and (default_ctx.verify_flags & strict_flag))

    ts_mod = _import_truststore()
    truststore_available = bool(ts_mod is not None and sys.version_info >= (3, 10))
    os_trust_store_supported = bool(
        sys.platform == "win32"
        or truststore_available
        or sys.platform.startswith("linux")
    )

    dvp = ssl.get_default_verify_paths()
    openssl_cafile_exists = False
    if dvp.openssl_cafile:
        try:
            openssl_cafile_exists = Path(dvp.openssl_cafile).is_file()
        except OSError:
            openssl_cafile_exists = False

    env_present: Dict[str, Optional[str]] = {}
    for key in _DOCTOR_CA_ENV_VARS:
        val = (env.get(key) or "").strip()
        env_present[key] = val if val else None

    warnings: List[str] = []
    config_error: Optional[str] = None
    ca_source = "error"
    ca_bundle_out: Optional[str] = None
    extra_ca_out: List[str] = []
    strict_x509_out: Optional[bool] = None
    use_system_out: Optional[bool] = None
    effective_strict: Optional[bool] = None

    try:
        cfg = resolve_tls_config(settings_path=settings_path, environ=env)
        ca_source = cfg.ca_bundle_source
        ca_bundle_out = str(cfg.ca_bundle) if cfg.ca_bundle is not None else None
        extra_ca_out = [str(p) for p in cfg.extra_ca_certs]
        strict_x509_out = cfg.strict_x509
        use_system_out = cfg.use_system_trust_store
        effective_strict = (
            False
            if ca_source == "truststore" and sys.platform in ("darwin", "win32")
            else bool(default_strict and cfg.strict_x509)
        )
        if not cfg.strict_x509 and default_strict:
            warnings.append(
                f"VERIFY_X509_STRICT disabled via {cfg.strict_x509_source} (corporate proxy CA compatibility mode)"
            )
        if sys.platform == "darwin" and cfg.ca_bundle_source == "openssl-default" and not cfg.extra_ca_certs and not truststore_available:
            if dvp.openssl_cafile and not dvp.openssl_cafile.startswith(("/etc/ssl/", "/private/etc/ssl/")):
                warnings.append(
                    "macOS Keychain CAs are not loaded automatically by this Python build; "
                    "behind a corporate proxy, install `truststore` or set ASTACK_EXTRA_CA_CERTS / settings.json tls.extra_ca_certs"
                )
    except TLSConfigError as exc:
        config_error = str(exc)
        warnings.append(f"TLS configuration error: {config_error}")

    return {
        "python_version": ".".join(map(str, sys.version_info[:3])),
        "openssl_version": ssl.OPENSSL_VERSION,
        "default_verify_x509_strict": default_strict,
        "effective_verify_x509_strict": effective_strict,
        "truststore_available": truststore_available,
        "os_trust_store_supported": os_trust_store_supported,
        "ca_source": ca_source,
        "ca_bundle": ca_bundle_out,
        "extra_ca_certs": extra_ca_out,
        "strict_x509": strict_x509_out,
        "use_system_trust_store": use_system_out,
        "openssl_default_verify_paths": {
            "cafile": dvp.cafile,
            "capath": dvp.capath,
            "openssl_cafile": dvp.openssl_cafile,
            "openssl_capath": dvp.openssl_capath,
            "openssl_cafile_exists": openssl_cafile_exists,
        },
        "env_present": env_present,
        "settings_path": str(resolved_settings),
        "config_error": config_error,
        "warnings": warnings,
    }

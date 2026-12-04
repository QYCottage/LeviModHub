"""Build, validate, normalize icons, sweep dead links, and summarize the LeviModHub catalog."""

from __future__ import annotations

import argparse
import concurrent.futures
import fnmatch
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlparse
from urllib.request import Request, urlopen

try:
    import requests
    from requests.adapters import HTTPAdapter
except ImportError:  # pragma: no cover - stdlib fallback
    requests = None
    HTTPAdapter = None

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from icon_validator import (  # noqa: E402
    ICON_NORMALIZE_MODES,
    LOCAL_ICON_EXTENSIONS,
    IconValidationResult,
    NormalizedIcon,
    dhash_distance,
    normalize_icon_bytes,
    IconOutputTooLarge,
    validate_icon_file,
    validate_icon_url,
)
from schema_validator import (  # noqa: E402
    ALLOWED_ABIS,
    ALLOWED_DIRECT_EXTENSIONS,
    ALLOWED_DOWNLOAD_TYPES,
    ID_PATTERN,
    MC_VERSION_PATTERN,
    REPO_PATTERN,
    SHA256_PATTERN,
    is_valid_iso8601,
    validate_mod_registration_file,
    collect_schema_errors,
    validate_with_schema,
)


ROOT = SCRIPT_DIR.parent
MODS_ROOT = ROOT / "mods"
GITHUB_API = "https://api.github.com"
MAX_METADATA_BYTES = 16 * 1024 * 1024
MAX_ASSET_HASH_BYTES = 256 * 1024 * 1024
TRANSIENT_HTTP_CODES = {408, 429, 500, 502, 503, 504}
# The build runs once a day over a few dozen mods, so a mod may take its time.
# This bounds a single mod, not the job: when it fires the remaining releases of
# that mod are skipped and the build carries on.
PER_MOD_DEADLINE_SECONDS = 180.0
CHANGELOG_PREVIEW_LIMIT = 500
# The catalog card shows a couple of lines; the full text stays in the manifest.
DESCRIPTION_LIMIT = 1000
SWEEP_OLD_SLICE_LIMIT = 50
# A previous catalog older than this is flagged: every frozen entry is that stale.
FALLBACK_STALE_DAYS = 7
# Per-build ceiling on digest backfill. Hashing is the only step that downloads
# whole assets, so it is capped globally rather than per mod: whatever is left
# keeps no digest this run and is picked up by the next one, because computed
# values are published and reused through _previous_sha256_by_url.
HASH_MAX_ASSETS_PER_BUILD = 40
HASH_MAX_BYTES_PER_BUILD = 512 * 1024 * 1024

SeverityAction = Literal["note", "warn", "fail", "frozen", "unavailable"]

# Centralized policy: daily warns/freezes and keeps going; PR (--strict) fails.
SEVERITY_RULES: dict[str, tuple[SeverityAction, SeverityAction]] = {
    "sha256_computed": ("warn", "warn"),
    "sha256_missing": ("warn", "fail"),
    "bad_manifest_or_value": ("warn", "fail"),
    "repo_moved": ("warn", "fail"),
    "repo_gone": ("unavailable", "fail"),
    "network_error": ("frozen", "fail"),
    "icon_cosmetic": ("note", "note"),
    "icon_structural": ("warn", "fail"),
}


def severity(kind: str, strict: bool) -> SeverityAction:
    """Return policy action ('note', 'warn', 'fail', 'frozen', 'unavailable') for kind."""
    daily_action, strict_action = SEVERITY_RULES[kind]
    return strict_action if strict else daily_action


class ResourceNotFound(RuntimeError):
    """HTTP 404 or 410 permanent missing resource."""


class RepositoryNotFoundError(ResourceNotFound):
    """GitHub repository itself returned 404 (deleted or private)."""


class TransientHttpError(RuntimeError):
    """Temporary network/HTTP failure after exhausting retries."""


class RepositoryMovedError(RuntimeError):
    """GitHub repository redirected to a different owner/name."""


class IconNormCache:
    """Thread-safe cache reusing normalized icons across identical (bytes, mode) pairs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, str], NormalizedIcon] = {}

    def get_or_normalize(self, raw_bytes: bytes, mode: str) -> tuple[NormalizedIcon, bool]:
        key = (hashlib.sha256(raw_bytes).hexdigest(), mode)
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                return cached, True
        norm = normalize_icon_bytes(raw_bytes, mode=mode)
        with self._lock:
            existing = self._cache.setdefault(key, norm)
            return existing, existing is not norm


def _default_hub_raw_base() -> str:
    env_val = os.environ.get("HUB_RAW_BASE", "").strip()
    if env_val:
        return env_val.rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    return f"https://raw.githubusercontent.com/{repo}/main" if repo else "https://raw.githubusercontent.com/QYCottage/LeviModHub/main"


def _default_hub_pages_base() -> str:
    env_val = os.environ.get("HUB_PAGES_BASE", "").strip()
    if env_val:
        return env_val.rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if repo and "/" in repo:
        owner, name = repo.split("/", 1)
        return f"https://{owner.lower()}.github.io/{name}"
    return "https://qycottage.github.io/LeviModHub"


def _parse_retry_delay(
    attempt: int,
    retry_after: Optional[str],
    ratelimit_remaining: Optional[str],
    ratelimit_reset: Optional[str],
) -> float:
    base = min(8.0, 0.5 * (2 ** attempt)) + random.uniform(0.1, 0.5)
    if retry_after:
        raw = retry_after.strip()
        if raw.isdigit():
            return min(15.0, max(base, float(raw)))
        try:
            dt = parsedate_to_datetime(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            delta = (dt - datetime.now(timezone.utc)).total_seconds()
            if delta > 0:
                return min(15.0, max(base, delta))
        except (TypeError, ValueError):
            pass
    if ratelimit_remaining == "0" and ratelimit_reset and ratelimit_reset.isdigit():
        delta = float(ratelimit_reset) - time.time()
        if delta > 0:
            return min(15.0, max(base, delta))
    return base


class HttpClient:
    """Thread-safe HTTP client with per-host semaphores, pooling, and bounded retries."""

    def __init__(self, github_token: str = "", timeout: int = 20, max_retries: int = 3) -> None:
        self.github_token = github_token.strip()
        self.timeout = timeout
        self.max_retries = max_retries
        self._session = None
        self._semaphores_lock = threading.Lock()
        self._host_semaphores: dict[str, threading.Semaphore] = {
            "api.github.com": threading.Semaphore(4),
            "raw.githubusercontent.com": threading.Semaphore(8),
        }
        if requests is not None:
            session = requests.Session()
            adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            self._session = session

    def close(self) -> None:
        if self._session is not None:
            self._session.close()

    def _semaphore_for(self, url: str) -> threading.Semaphore:
        host = (urlparse(url).hostname or "").lower()
        with self._semaphores_lock:
            sem = self._host_semaphores.get(host)
            if sem is None:
                sem = threading.Semaphore(8)
                self._host_semaphores[host] = sem
            return sem

    def _headers(self, url: str, accept: str, use_token: bool) -> dict[str, str]:
        headers = {"Accept": accept, "User-Agent": "LeviModHub-catalog-builder"}
        if use_token and self.github_token and (urlparse(url).hostname or "").lower() == "api.github.com":
            headers["Authorization"] = f"Bearer {self.github_token}"
            headers["X-GitHub-Api-Version"] = "2022-11-28"
        return headers

    def _stream_once(self, url: str, headers: dict[str, str], max_bytes: int) -> tuple[bytes, list[str]]:
        """Execute one HTTP GET and return (body, redirect_urls), or raise typed HTTP/network error."""
        if self._session is not None:
            resp = self._session.get(url, headers=headers, timeout=self.timeout, stream=True)
            try:
                status = resp.status_code
                if status in (404, 410):
                    raise ResourceNotFound(url)
                if status in TRANSIENT_HTTP_CODES or (
                    status == 403 and resp.headers.get("X-RateLimit-Remaining") == "0"
                ):
                    err = TransientHttpError(f"HTTP {status} for {url}: {resp.text[:200]}")
                    err.retry_headers = (  # type: ignore[attr-defined]
                        resp.headers.get("Retry-After"),
                        resp.headers.get("X-RateLimit-Remaining"),
                        resp.headers.get("X-RateLimit-Reset"),
                    )
                    raise err
                if status >= 400:
                    raise RuntimeError(f"HTTP {status} for {url}: {resp.text[:200]}")

                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"Payload exceeds {max_bytes} bytes: {url}")
                    chunks.append(chunk)
                redirects = [r.url for r in resp.history] + ([resp.url] if resp.history else [])
                return b"".join(chunks), redirects
            finally:
                resp.close()

        req = Request(url, headers=headers)
        try:
            with urlopen(req, timeout=self.timeout) as response:
                data = response.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise ValueError(f"Payload exceeds {max_bytes} bytes: {url}")
                final_url = response.geturl()
                redirects = [url, final_url] if final_url and final_url != url else []
                return data, redirects
        except HTTPError as error:
            if error.code in (404, 410):
                raise ResourceNotFound(url) from error
            detail = error.read().decode("utf-8", errors="replace")[:200]
            if error.code in TRANSIENT_HTTP_CODES or (
                error.code == 403 and error.headers.get("X-RateLimit-Remaining") == "0"
            ):
                err = TransientHttpError(f"HTTP {error.code} for {url}: {detail}")
                err.retry_headers = (  # type: ignore[attr-defined]
                    error.headers.get("Retry-After"),
                    error.headers.get("X-RateLimit-Remaining"),
                    error.headers.get("X-RateLimit-Reset"),
                )
                raise err from error
            raise RuntimeError(f"HTTP {error.code} for {url}: {detail}") from error

    def get_bytes(
        self,
        url: str,
        *,
        accept: str = "application/vnd.github+json",
        use_token: bool = False,
        retry_log: Optional[list[str]] = None,
        max_bytes: int = MAX_METADATA_BYTES,
    ) -> tuple[bytes, list[str]]:
        headers = self._headers(url, accept, use_token)
        sem = self._semaphore_for(url)
        last_error: Optional[Exception] = None

        for attempt in range(self.max_retries):
            try:
                with sem:
                    return self._stream_once(url, headers, max_bytes)
            except (ResourceNotFound, ValueError):
                raise
            except TransientHttpError as error:
                last_error = error
                retry_hdrs = getattr(error, "retry_headers", (None, None, None))
                if attempt < self.max_retries - 1:
                    if retry_log is not None:
                        retry_log.append(f"Retry {attempt + 1}/{self.max_retries} for {url}")
                    time.sleep(_parse_retry_delay(attempt, *retry_hdrs))
                    continue
                raise
            except (URLError, TimeoutError, OSError) as error:
                last_error = TransientHttpError(f"Network error for {url}: {error}")
            except Exception as error:
                if requests is not None and isinstance(error, requests.RequestException):
                    last_error = TransientHttpError(f"Network error for {url}: {error}")
                else:
                    raise

            if attempt < self.max_retries - 1:
                if retry_log is not None:
                    retry_log.append(f"Retry {attempt + 1}/{self.max_retries} for {url}")
                time.sleep(_parse_retry_delay(attempt, None, None, None))
            else:
                assert last_error is not None
                raise last_error

        raise TransientHttpError(f"Exhausted retries for {url}: {last_error}")

    def get_json(
        self,
        url: str,
        *,
        use_token: bool = False,
        retry_log: Optional[list[str]] = None,
    ) -> tuple[Any, list[str]]:
        raw, redirects = self.get_bytes(url, use_token=use_token, retry_log=retry_log)
        return json.loads(raw.decode("utf-8")), redirects

    def get_text(self, url: str, *, retry_log: Optional[list[str]] = None) -> str:
        raw, _ = self.get_bytes(url, accept="text/plain", retry_log=retry_log)
        return raw.decode("utf-8")

    def compute_sha256(self, url: str, *, retry_log: Optional[list[str]] = None) -> str:
        """Stream an asset over HTTPS and return its SHA-256 hex digest."""
        headers = {"User-Agent": "LeviModHub-digest-hasher"}
        sem = self._semaphore_for(url)
        for attempt in range(self.max_retries):
            try:
                with sem:
                    if self._session is not None:
                        resp = self._session.get(url, headers=headers, timeout=self.timeout, stream=True)
                        try:
                            if resp.status_code in (404, 410):
                                raise ResourceNotFound(url)
                            if resp.status_code in TRANSIENT_HTTP_CODES:
                                raise TransientHttpError(f"HTTP {resp.status_code} hashing {url}")
                            if resp.status_code >= 400:
                                raise RuntimeError(f"HTTP {resp.status_code} hashing {url}")
                            hasher = hashlib.sha256()
                            total = 0
                            for chunk in resp.iter_content(chunk_size=65536):
                                if not chunk:
                                    continue
                                total += len(chunk)
                                if total > MAX_ASSET_HASH_BYTES:
                                    raise ValueError(f"Asset exceeds {MAX_ASSET_HASH_BYTES} byte hash limit: {url}")
                                hasher.update(chunk)
                            return hasher.hexdigest()
                        finally:
                            resp.close()
                    data, _ = self._stream_once(url, headers, MAX_ASSET_HASH_BYTES)
                    return hashlib.sha256(data).hexdigest()
            except (ResourceNotFound, ValueError):
                raise
            except (TransientHttpError, URLError, TimeoutError, OSError) as error:
                if attempt < self.max_retries - 1:
                    if retry_log is not None:
                        retry_log.append(f"Retry {attempt + 1}/{self.max_retries} hashing {url}")
                    time.sleep(_parse_retry_delay(attempt, None, None, None))
                    continue
                raise TransientHttpError(f"Could not hash {url}: {error}") from error
            except Exception as error:
                if requests is not None and isinstance(error, requests.RequestException) and attempt < self.max_retries - 1:
                    time.sleep(_parse_retry_delay(attempt, None, None, None))
                    continue
                raise
        raise TransientHttpError(f"Exhausted retries hashing {url}")

    def head_status(self, url: str) -> tuple[Optional[int], str]:
        """Check availability with HEAD (falling back to Range GET on 405)."""
        sem = self._semaphore_for(url)
        headers = {"User-Agent": "LeviModHub-link-sweeper"}
        try:
            with sem:
                if self._session is not None:
                    resp = self._session.head(url, headers=headers, timeout=15, allow_redirects=True)
                    status = resp.status_code
                    resp.close()
                    if status == 405:
                        resp = self._session.get(
                            url,
                            headers={**headers, "Range": "bytes=0-0"},
                            timeout=15,
                            allow_redirects=True,
                            stream=True,
                        )
                        status = resp.status_code
                        resp.close()
                    return status, ""
                with urlopen(Request(url, headers=headers, method="HEAD"), timeout=15) as resp:
                    return resp.status, ""
        except HTTPError as error:
            return error.code, str(error.reason)
        except Exception as error:
            return None, str(error)


DIAGNOSTIC_STAGES = (
    "manifest",
    "source",
    "assets",
    "digest",
    "compatibility",
    "cache",
    "icon",
    "catalog",
    "policy",
)


@dataclass(frozen=True)
class Diagnostic:
    """One thing worth telling a maintainer, attributed to the phase that found it."""

    stage: str
    severity: str  # note | warn | error
    message: str

    def __str__(self) -> str:
        return f"[{self.stage}] {self.message}"


class DiagnosticList(list):
    """A plain message list that also records each message as a staged diagnostic.

    Loaders receive ``report.warnings`` / ``report.notes`` and append to them the
    way they always have. Recording the stage here means no call site had to
    change to gain attribution.
    """

    def __init__(self, report: "ModReport", severity: str) -> None:
        super().__init__()
        self._report = report
        self._severity = severity
        # Releases are processed concurrently inside one mod, so the current
        # stage has to be per thread or one release's phase leaks into another's.
        self._local = threading.local()

    @property
    def stage(self) -> Optional[str]:
        return getattr(self._local, "stage", None)

    @stage.setter
    def stage(self, value: Optional[str]) -> None:
        self._local.stage = value

    def append(self, message: str, stage: Optional[str] = None) -> None:  # type: ignore[override]
        super().append(message)
        self._report.diagnostics.append(
            Diagnostic(stage or self.stage or self._report.stage, self._severity, message)
        )

    def extend(self, messages) -> None:  # type: ignore[override]
        for message in messages:
            self.append(message)


@dataclass
class ModReport:
    mod_id: str
    source: Path
    provider: str = "static"
    status: str = "ok"  # ok | cached | frozen | skipped | removed | unavailable | warn | error
    releases_count: int = 0
    latest_version: str = ""
    icon_summary: str = "-"
    note: str = ""
    stage: str = "policy"
    # (version, reason) for every release left out, so the summary can list them
    # without parsing warning strings back apart.
    skips: list[tuple[str, str, str]] = field(default_factory=list)
    # Where to read more: the repository for a GitHub mod, otherwise the file
    # itself. The summary links the name and the version to these.
    source_url: str = ""
    latest_url: str = ""
    release_links: list[tuple[str, str]] = field(default_factory=list)
    diagnostics: list[Diagnostic] = field(default_factory=list)
    notes: DiagnosticList = field(init=False)
    warnings: DiagnosticList = field(init=False)
    errors: DiagnosticList = field(init=False)

    def __post_init__(self) -> None:
        self.notes = DiagnosticList(self, "note")
        self.warnings = DiagnosticList(self, "warn")
        self.errors = DiagnosticList(self, "error")

    @property
    def outcome(self) -> str:
        """What actually happened to this mod, in one word."""
        return {
            "ok": "published",
            "cached": "published",
            "warn": "published",
            "frozen": "retained",
            "skipped": "skipped",
            "removed": "removed",
            "unavailable": "dropped",
            "error": "failed",
        }.get(self.status, self.status)

    def stage_block(self, stage: str):
        """Context manager that attributes everything recorded inside it."""
        return _StageBlock(self, stage)

    def summary_counts(self) -> dict[str, int]:
        counts = {stage: 0 for stage in DIAGNOSTIC_STAGES}
        for diagnostic in self.diagnostics:
            counts[diagnostic.stage] = counts.get(diagnostic.stage, 0) + 1
        return {stage: n for stage, n in counts.items() if n}


class _StageBlock:
    def __init__(self, report: ModReport, stage: str) -> None:
        self._report = report
        self._stage = stage
        self._previous = ""

    def __enter__(self) -> ModReport:
        self._previous = self._report.stage
        self._report.stage = self._stage
        return self._report

    def __exit__(self, *exc: Any) -> bool:
        self._report.stage = self._previous
        return False


def _set_stage(*targets: Any, stage: str) -> None:
    """Attribute everything the given diagnostic lists record from now on."""
    for target in targets:
        if hasattr(target, "stage"):
            target.stage = stage


def _truncate_text(text: str, limit: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    clipped = cleaned[: limit - 1].rsplit(" ", 1)[0]
    if len(clipped) < limit // 2:
        clipped = cleaned[: limit - 1]
    return clipped.rstrip() + "…"


def require_text(data: dict[str, Any], key: str, source: Any, *, max_len: Optional[int] = None) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{source}: {key} is required")
    cleaned = value.strip()
    return _truncate_text(cleaned, max_len) if max_len else cleaned


def require_https(value: Any, field_name: str, source: Any) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{source}: {field_name} must be an HTTPS URL")
    parsed = urlparse(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or any(ch.isspace() for ch in value)
    ):
        raise ValueError(f"{source}: {field_name} must be an HTTPS URL")
    return value


def normalize_tags(value: Any, source: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError(f"{source}: tags must be a list of text values")
    return [item.strip()[:24] for item in value[:10]]


def normalize_minecraft_versions(value: Any, source: Any) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{source}: minecraft_versions must contain at least one version")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{source}: minecraft_versions must contain text values")
        ver = item.strip()
        if not MC_VERSION_PATTERN.fullmatch(ver):
            raise ValueError(f"{source}: invalid minecraft_version '{ver}'")
        result.append(ver)
    return result


def clip_description(value: str, source: Any, warnings_out: Optional[list[str]] = None) -> str:
    """Trim an over-long description and say so.

    A long description used to be clipped without a word, and in strict mode a
    schema violation would have failed the build outright. Neither is right: the
    catalog needs a bounded field, and the author needs to know theirs was cut.
    """
    cleaned = value.strip()
    if len(cleaned) <= DESCRIPTION_LIMIT:
        return cleaned
    if warnings_out is not None:
        warnings_out.append(
            f"{source}: description is {len(cleaned)} characters; trimmed to {DESCRIPTION_LIMIT} in the catalog"
        )
    return _truncate_text(cleaned, DESCRIPTION_LIMIT)


def normalize_summary(info: dict[str, Any], source: Any) -> str:
    summary = info.get("summary")
    if summary is None:
        text = " ".join(require_text(info, "description", source).split())
        return _truncate_text(text, 240)
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError(f"{source}: summary must not be empty")
    return _truncate_text(summary, 240)


def normalize_changelog(value: Any, source: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{source}: changelog must be text")
    return _truncate_text(" ".join(value.split()), CHANGELOG_PREVIEW_LIMIT)


def normalize_published_at(value: Any, source: Any) -> str:
    text = require_text({"published_at": value}, "published_at", source)
    if not is_valid_iso8601(text):
        raise ValueError(f"{source}: published_at must be an ISO-8601 timestamp with timezone")
    return text


def normalize_digest(value: Any) -> Optional[str]:
    if not isinstance(value, str) or not value:
        return None
    digest = value.split(":", 1)[1] if value.lower().startswith("sha256:") else value
    return digest.lower() if SHA256_PATTERN.fullmatch(f"sha256:{digest}") else None


def normalize_screenshots(value: Any, source: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 20:
        raise ValueError(f"{source}: screenshots must be a list of up to 20 HTTPS URLs")
    return [require_https(item, "screenshots", source) for item in value]


def normalize_dependencies(value: Any, source: Any) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{source}: dependencies must be a list")
    result: list[Any] = []
    for item in value:
        if isinstance(item, str) and ID_PATTERN.fullmatch(item.strip()):
            result.append(item.strip())
        elif isinstance(item, dict) and isinstance(item.get("id"), str) and ID_PATTERN.fullmatch(item["id"].strip()):
            dep: dict[str, Any] = {"id": item["id"].strip()}
            if isinstance(item.get("version"), str) and item["version"].strip():
                dep["version"] = item["version"].strip()
            if isinstance(item.get("optional"), bool):
                dep["optional"] = item["optional"]
            result.append(dep)
        else:
            raise ValueError(f"{source}: invalid dependency entry {item!r}")
    return result


def infer_abi_from_filename(name: str) -> Optional[str]:
    lower = name.lower()
    if "arm64-v8a" in lower or "arm64" in lower or "aarch64" in lower:
        return "arm64-v8a"
    if "armeabi-v7a" in lower or "armv7" in lower or "arm32" in lower:
        return "armeabi-v7a"
    if "x86_64" in lower or "x64" in lower:
        return "x86_64"
    if re.search(r"(?:^|[^a-z0-9])x86(?:$|[^a-z0-9_])", lower):
        return "x86"
    return None


def direct_extension(name: str) -> str:
    return Path(name).suffix.lower()


def direct_asset_name(url: str) -> str:
    return Path(urlparse(url).path).name or "download"


def raw_url(repository: str, ref: str, path: str) -> str:
    return (
        f"https://raw.githubusercontent.com/{repository}/"
        f"{quote(ref, safe='')}/"
        f"{quote(path.lstrip('/'), safe='/')}"
    )


def find_local_icon(mod_dir: Path) -> Optional[Path]:
    for ext in LOCAL_ICON_EXTENSIONS:
        candidate = mod_dir / f"icon{ext}"
        if candidate.is_file():
            return candidate
    return None


def local_icon_url(mod_id: str, icon_path: Path, hub_raw_base: str) -> str:
    return f"{hub_raw_base}/mods/{mod_id}/{icon_path.name}"


_VERSION_KEY = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$")

_RELEASE_OVERRIDE_FIELDS = (
    "minecraft_versions",
    "changelog",
    "min_launcher_version",
    "prerelease",
    "assets",
)


def _apply_override_to_entry(entry: dict[str, Any], override: dict[str, Any]) -> bool:
    """Re-apply a release override to an entry taken from the cache or carried forward.

    A cached entry was built by an earlier run, possibly before the override
    existed or with a different one. Without this the override silently did
    nothing for any release the build did not rebuild, and the old value stayed
    published. Returns True when the entry changed.
    """
    changed = False
    for key, value in override.items():
        if key == "assets":
            continue
        if entry.get(key) != value:
            entry[key] = value
            changed = True

    names = override.get("assets")
    if names:
        current = entry.get("assets") or []
        kept = [asset for asset in current if asset.get("name") in names]
        if kept and len(kept) != len(current):
            entry["assets"] = kept
            changed = True
    return changed


def extract_release_overrides(registration: dict[str, Any], source: Any) -> dict[str, dict[str, Any]]:
    """Per-release field overrides keyed by the version that appears in the catalog.

    Some tags were cut before the mod had a levimod.json, or declare compatibility
    that exists only in the release notes. A maintainer can state it here rather
    than have the hub apply the current branch's list to a two-year-old build.
    """
    raw = registration.get("release_overrides")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{source}: release_overrides must be an object keyed by version")

    result: dict[str, dict[str, Any]] = {}
    for version, fields in raw.items():
        key = str(version).strip()
        if not _VERSION_KEY.fullmatch(key):
            raise ValueError(f"{source}: release_overrides key {version!r} is not a version")
        if not isinstance(fields, dict) or not fields:
            raise ValueError(f"{source}: release_overrides[{key!r}] must be a non-empty object")
        unknown = sorted(set(fields) - set(_RELEASE_OVERRIDE_FIELDS))
        if unknown:
            raise ValueError(
                f"{source}: release_overrides[{key!r}] has unsupported field(s) {unknown}"
            )

        entry: dict[str, Any] = {}
        if "minecraft_versions" in fields:
            entry["minecraft_versions"] = normalize_minecraft_versions(
                fields["minecraft_versions"], f"{source} release_overrides[{key!r}]"
            )
        if "changelog" in fields:
            entry["changelog"] = normalize_changelog(fields["changelog"], source)
        if "min_launcher_version" in fields:
            value = fields["min_launcher_version"]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(
                    f"{source}: release_overrides[{key!r}].min_launcher_version must be text"
                )
            entry["min_launcher_version"] = value.strip()[:64]
        if "prerelease" in fields:
            if not isinstance(fields["prerelease"], bool):
                raise ValueError(
                    f"{source}: release_overrides[{key!r}].prerelease must be true or false"
                )
            entry["prerelease"] = fields["prerelease"]
        if "assets" in fields:
            names = fields["assets"]
            if not isinstance(names, list) or not names:
                raise ValueError(
                    f"{source}: release_overrides[{key!r}].assets must be a non-empty list of file names"
                )
            for name in names:
                if not isinstance(name, str) or not name.strip():
                    raise ValueError(
                        f"{source}: release_overrides[{key!r}].assets must contain file names"
                    )
                if direct_extension(name.strip()) not in ALLOWED_DIRECT_EXTENSIONS:
                    raise ValueError(
                        f"{source}: release_overrides[{key!r}].assets entry {name!r} is not a supported extension"
                    )
            entry["assets"] = [n.strip() for n in names]
        result[key] = entry
    return result


def extract_registration_overrides(registration: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    mode = registration.get("override_mode", "fallback")
    if mode not in ("fallback", "override"):
        raise ValueError("override_mode must be 'fallback' or 'override'")

    merged: dict[str, Any] = {}
    for key in (
        "name",
        "author",
        "description",
        "summary",
        "homepage_url",
        "icon_url",
        "icon",
        "tags",
        "license",
        "screenshots",
        "links",
        "dependencies",
        "min_launcher_version",
    ):
        if key in registration:
            merged[key] = registration[key]

    for block_name in ("info", "overrides"):
        block = registration.get(block_name)
        if block is not None:
            if not isinstance(block, dict):
                raise ValueError(f"{block_name} must be an object")
            merged.update(block)
    return mode, merged


def merge_info_dicts(base: dict[str, Any], custom: dict[str, Any], mode: str) -> dict[str, Any]:
    if not custom:
        return dict(base)
    if mode == "override":
        result = dict(base)
        result.update({k: v for k, v in custom.items() if v is not None})
        return result
    result = dict(custom)
    for k, v in base.items():
        if v is not None and v != "":
            result[k] = v
    return result


def apply_optional_mod_metadata(
    target: dict[str, Any],
    info: dict[str, Any],
    registration: dict[str, Any],
    source: Any,
    releases: list[dict[str, Any]],
    *,
    repository: Optional[str] = None,
) -> None:
    """Attach strictly additive v2+ fields without breaking older LeviLauncher builds."""
    if releases:
        target["latest_version"] = releases[0]["version"]
        target["updated_at"] = releases[0]["published_at"]
    if repository and not target.get("readme_url"):
        target["readme_url"] = f"https://github.com/{repository}#readme"

    license_val = info.get("license") or registration.get("license")
    if isinstance(license_val, str) and license_val.strip():
        target["license"] = license_val.strip()[:64]

    screenshots = normalize_screenshots(info.get("screenshots", registration.get("screenshots")), source)
    if screenshots:
        target["screenshots"] = screenshots

    deps = normalize_dependencies(info.get("dependencies", registration.get("dependencies")), source)
    if deps:
        target["dependencies"] = deps

    min_launcher = info.get("min_launcher_version") or registration.get("min_launcher_version")
    if isinstance(min_launcher, str) and min_launcher.strip():
        target["min_launcher_version"] = min_launcher.strip()[:64]

    if registration.get("deprecated") is True:
        target["deprecated"] = True
        reason = registration.get("deprecation_reason")
        if isinstance(reason, str) and reason.strip():
            target["deprecation_reason"] = _truncate_text(reason, 200)
        replaced_by = registration.get("replaced_by")
        if isinstance(replaced_by, str) and replaced_by.strip():
            target["replaced_by"] = replaced_by.strip()


def normalize_asset_rules(
    manifest_rules: Any,
    reg_rules: Any,
    override_mode: str,
    source: Any,
) -> tuple[list[str], list[str], dict[str, str], dict[str, str]]:
    def _clean(rules: Any) -> dict[str, Any]:
        if rules is None:
            return {}
        if not isinstance(rules, dict):
            raise ValueError(f"{source}: release_assets must be an object")
        return rules

    m_rules = _clean(manifest_rules)
    r_rules = _clean(reg_rules)
    combined = {**m_rules, **r_rules} if override_mode == "override" else {**r_rules, **m_rules}

    include = combined.get("include", ["*.levipack", "*.so", "*.zip", "*.mcmod"])
    exclude = combined.get("exclude", [])
    labels = combined.get("labels", {})
    abis = combined.get("abis", {})

    if not isinstance(include, list) or not include or any(not isinstance(item, str) or not item for item in include):
        raise ValueError(f"{source}: release_assets.include must contain patterns")
    if not isinstance(exclude, list) or any(not isinstance(item, str) or not item for item in exclude):
        raise ValueError(f"{source}: release_assets.exclude must contain patterns")
    if not isinstance(labels, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) or not v.strip() for k, v in labels.items()
    ):
        raise ValueError(f"{source}: release_assets.labels must map file names to labels")
    if not isinstance(abis, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) or v.strip() not in ALLOWED_ABIS for k, v in abis.items()
    ):
        raise ValueError(f"{source}: release_assets.abis must map file names to valid ABI names")

    return (
        include,
        exclude,
        {k: v.strip() for k, v in labels.items()},
        {k: v.strip() for k, v in abis.items()},
    )


def matches_any(name: str, patterns: list[str]) -> bool:
    lower_name = name.lower()
    return any(fnmatch.fnmatchcase(lower_name, pattern.lower()) for pattern in patterns)


def _previous_sha256_by_url(previous_mod: Optional[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Map download URL to the digest recorded for it, plus the size it described."""
    mapping: dict[str, dict[str, Any]] = {}
    if not isinstance(previous_mod, dict):
        return mapping
    for rel in previous_mod.get("releases", []) or []:
        if not isinstance(rel, dict):
            continue
        for asset in rel.get("assets", []) or []:
            if (
                isinstance(asset, dict)
                and isinstance(asset.get("download_url"), str)
                and isinstance(asset.get("sha256"), str)
            ):
                size = asset.get("size")
                mapping[asset["download_url"]] = {
                    "sha256": asset["sha256"],
                    "size": size if isinstance(size, int) else None,
                }
    return mapping


def _reusable_digest(
    prev_sha_map: Optional[dict[str, Any]],
    url: str,
    size: Any = None,
) -> Optional[str]:
    """A stored digest is only reused when the asset it described is unchanged.

    A release asset can be replaced under the same URL, so the recorded checksum
    is tied to the byte size that was hashed. A size mismatch means different
    bytes and the stored value is discarded rather than trusted.
    """
    record = (prev_sha_map or {}).get(url)
    if isinstance(record, str):  # tolerate a catalog written before sizes were recorded
        return record
    if not isinstance(record, dict):
        return None
    digest = record.get("sha256")
    if not isinstance(digest, str):
        return None
    recorded_size = record.get("size")
    if isinstance(recorded_size, int) and isinstance(size, int) and recorded_size != size:
        return None
    return digest


def _build_direct_asset(
    download_url: str,
    *,
    name: Optional[str] = None,
    label: Optional[str] = None,
    abi: Optional[str] = None,
    size: Any = None,
    explicit_sha: Any = None,
    prev_sha_map: Optional[dict[str, str]] = None,
    http: Optional[HttpClient] = None,
    strict: bool = False,
    source: Any = "",
    warnings_out: Optional[list[str]] = None,
    notes_out: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Build and validate a direct download asset, computing sha256 once when omitted."""
    parsed_host = (urlparse(download_url).hostname or "").lower()
    if parsed_host != "github.com" and warnings_out is not None:
        warnings_out.append(f"{source}: direct download is hosted on {parsed_host or 'unknown'}, not github.com")

    resolved_name = name.strip() if isinstance(name, str) and name.strip() else direct_asset_name(download_url)
    if direct_extension(resolved_name) not in ALLOWED_DIRECT_EXTENSIONS:
        raise ValueError(f"{source}: direct downloads must end in .levipack, .zip, .so, or .mcmod")

    asset: dict[str, Any] = {"name": resolved_name, "download_url": download_url}
    if isinstance(label, str) and label.strip():
        asset["label"] = label.strip()

    if isinstance(abi, str) and abi.strip() in ALLOWED_ABIS:
        asset["abi"] = abi.strip()
    else:
        inferred = infer_abi_from_filename(resolved_name)
        if inferred:
            asset["abi"] = inferred

    if not isinstance(size, bool) and isinstance(size, int) and size >= 0:
        asset["size"] = size

    digest = normalize_digest(explicit_sha) or _reusable_digest(prev_sha_map, download_url, size)
    if not digest and http is not None:
        try:
            digest = http.compute_sha256(download_url, retry_log=notes_out)
            if severity("sha256_computed", strict) == "warn" and warnings_out is not None:
                warnings_out.append(f"{source}: computed missing sha256 for {resolved_name}")
        except Exception as error:
            if severity("sha256_missing", strict) == "fail":
                raise ValueError(f"{source}: direct downloads require a sha256 digest ({error})") from error
            if warnings_out is not None:
                warnings_out.append(f"{source}: could not compute sha256 for {resolved_name}: {error}")

    if not digest and severity("sha256_missing", strict) == "fail":
        raise ValueError(f"{source}: direct downloads require a sha256 digest")

    if digest:
        asset["sha256"] = digest
    elif warnings_out is not None:
        warnings_out.append(f"{source}: direct download {resolved_name} has no sha256 digest")

    return asset


def load_static_mod(
    data: dict[str, Any],
    source: Path,
    hub_raw_base: str,
    http: Optional[HttpClient] = None,
    previous_mod: Optional[dict[str, Any]] = None,
    *,
    strict: bool = False,
    warnings_out: Optional[list[str]] = None,
    notes_out: Optional[list[str]] = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "id": require_text(data, "id", source),
        "name": require_text(data, "name", source, max_len=80),
        "author": require_text(data, "author", source, max_len=120),
        "description": clip_description(require_text(data, "description", source), source, warnings_out),
    }
    result["summary"] = normalize_summary(data, source)

    icon_url = data.get("icon_url")
    local_icon = find_local_icon(source.parent)
    if isinstance(icon_url, str) and icon_url.strip():
        result["icon_url"] = require_https(icon_url.strip(), "icon_url", source)
    elif local_icon is not None:
        result["icon_url"] = local_icon_url(result["id"], local_icon, hub_raw_base)

    homepage_url = data.get("homepage_url", "")
    if homepage_url:
        result["homepage_url"] = require_https(homepage_url, "homepage_url", source)

    result["tags"] = normalize_tags(data.get("tags", []), source)

    releases = data.get("releases")
    if not isinstance(releases, list) or not releases:
        raise ValueError(f"{source}: add at least one release")

    prev_sha_map = _previous_sha256_by_url(previous_mod)
    normalized_releases: list[dict[str, Any]] = []
    for release in releases:
        if not isinstance(release, dict):
            raise ValueError(f"{source}: releases must contain objects")

        version = require_text(release, "version", source, max_len=64)
        minecraft_versions = normalize_minecraft_versions(release.get("minecraft_versions"), source)
        download_type = require_text(release, "download_type", source).lower()
        if download_type not in ALLOWED_DOWNLOAD_TYPES:
            raise ValueError(f"{source}: download_type must be direct, browser, or ad")

        download_url = require_https(require_text(release, "download_url", source), "download_url", source)
        published_at = normalize_published_at(release.get("published_at"), source)

        normalized: dict[str, Any] = {
            "version": version,
            "minecraft_versions": minecraft_versions,
            "download_type": download_type,
            "published_at": published_at,
            "changelog": normalize_changelog(release.get("changelog"), source),
        }
        if isinstance(release.get("source_url"), str) and release["source_url"].strip():
            src_url = require_https(release["source_url"].strip(), "source_url", source)
            normalized["source_url"] = src_url
            normalized["changelog_url"] = src_url
        if isinstance(release.get("prerelease"), bool):
            normalized["prerelease"] = release["prerelease"]
        if isinstance(release.get("min_launcher_version"), str) and release["min_launcher_version"].strip():
            normalized["min_launcher_version"] = release["min_launcher_version"].strip()[:64]

        if download_type == "direct":
            normalized["assets"] = [
                _build_direct_asset(
                    download_url,
                    label=release.get("label"),
                    abi=release.get("abi"),
                    size=release.get("size"),
                    explicit_sha=release.get("sha256"),
                    prev_sha_map=prev_sha_map,
                    http=http,
                    strict=strict,
                    source=source,
                    warnings_out=warnings_out,
                    notes_out=notes_out,
                )
            ]
        else:
            normalized["download_url"] = download_url

        normalized_releases.append(normalized)

    normalized_releases.sort(key=lambda rel: rel["published_at"], reverse=True)
    result["releases"] = normalized_releases
    apply_optional_mod_metadata(result, data, data, source, normalized_releases)
    return result


def collect_release_assets(
    repository: str,
    release: dict[str, Any],
    manifest: dict[str, Any],
    registration: dict[str, Any],
    override_mode: str,
    source: Any,
    prev_sha_map: Optional[dict[str, str]] = None,
    explicit_names: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    """Collect a release's usable assets.

    ``explicit_names`` bypasses the include/exclude patterns for one release. It
    exists so a maintainer can reach an old file the mod's own rules exclude
    without widening those rules for every other release.
    """
    include, exclude, labels, abis = normalize_asset_rules(
        manifest.get("release_assets"),
        registration.get("release_assets"),
        override_mode,
        source,
    )
    assets = release.get("assets")
    if not isinstance(assets, list):
        return []

    result: list[dict[str, Any]] = []
    expected_prefix = f"/{repository}/releases/download/".lower()

    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = asset.get("name")
        url = asset.get("browser_download_url")
        if not isinstance(name, str) or not name.strip() or not isinstance(url, str):
            continue
        name = name.strip()
        if direct_extension(name) not in ALLOWED_DIRECT_EXTENSIONS:
            continue
        if explicit_names is not None:
            if name not in explicit_names:
                continue
        elif not matches_any(name, include) or matches_any(name, exclude):
            continue

        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
            continue
        if not parsed.path.lower().startswith(expected_prefix):
            continue

        entry: dict[str, Any] = {"name": name, "download_url": url}
        if name in labels:
            entry["label"] = labels[name]
        abi = abis.get(name) or infer_abi_from_filename(name)
        if abi:
            entry["abi"] = abi
        size = asset.get("size")
        if not isinstance(size, bool) and isinstance(size, int) and size >= 0:
            entry["size"] = size
        digest = normalize_digest(asset.get("digest")) or _reusable_digest(prev_sha_map, url, size)
        if digest:
            entry["sha256"] = digest
        result.append(entry)

    return result


class HashBudget:
    """Per-build ceiling on digest downloads, spent newest releases first."""

    def __init__(
        self,
        max_assets: int = HASH_MAX_ASSETS_PER_BUILD,
        max_bytes: int = HASH_MAX_BYTES_PER_BUILD,
    ) -> None:
        self._lock = threading.Lock()
        self._assets = max(0, max_assets)
        self._bytes = max(0, max_bytes)

    def claim(self, size: Optional[int]) -> bool:
        """Reserve one asset. False when the asset or byte budget is spent."""
        with self._lock:
            if self._assets <= 0:
                return False
            if isinstance(size, int) and size > self._bytes:
                return False
            self._assets -= 1
            if isinstance(size, int):
                self._bytes -= size
            return True

    @property
    def remaining_assets(self) -> int:
        with self._lock:
            return self._assets


def _backfill_digests(
    http: "HttpClient",
    entries: list[dict[str, Any]],
    source: Any,
    budget: HashBudget,
    *,
    strict: bool,
    warnings_out: Optional[list[str]] = None,
    notes_out: Optional[list[str]] = None,
) -> None:
    """Hash assets the provider left without a digest, newest release first.

    Runs after the releases are sorted, so the entries a launcher is most likely
    to offer are covered before older history. Anything the budget cannot reach
    keeps no digest and is picked up by a later build, because the values that
    were computed are published and reused through _previous_sha256_by_url.
    """
    _set_stage(warnings_out, notes_out, stage="digest")
    deferred = 0
    for entry in entries:
        for asset in entry.get("assets") or []:
            if asset.get("sha256"):
                continue
            url = asset.get("download_url")
            if not isinstance(url, str) or not url:
                continue
            size = asset.get("size")
            if not budget.claim(size if isinstance(size, int) else None):
                deferred += 1
                continue
            label = asset.get("name") or url
            try:
                asset["sha256"] = http.compute_sha256(url, retry_log=notes_out)
            except (RuntimeError, ValueError) as error:
                message = f"{source}: could not compute sha256 for {label}: {error}"
                if severity("sha256_missing", strict) == "fail":
                    raise ValueError(message) from error
                if warnings_out is not None:
                    warnings_out.append(message)
                continue
            if notes_out is not None:
                notes_out.append(f"{source}: computed missing sha256 for {label}")
    if deferred and notes_out is not None:
        notes_out.append(
            f"{source}: {deferred} asset(s) left without a digest; backfill continues on a later build"
        )


def _has_candidate_direct_asset(release: dict[str, Any]) -> bool:
    assets = release.get("assets")
    return isinstance(assets, list) and any(
        isinstance(asset, dict)
        and isinstance(asset.get("name"), str)
        and direct_extension(asset["name"].strip()) in ALLOWED_DIRECT_EXTENSIONS
        for asset in assets
    )


def build_mod_info_from_sources(
    registration: dict[str, Any],
    manifest: dict[str, Any],
    source: Any,
    reg_path: Path,
    *,
    repository: Optional[str] = None,
    ref: Optional[str] = None,
    metadata_url: Optional[str] = None,
    hub_raw_base: str = "",
    is_url_provider: bool = False,
    warnings_out: Optional[list[str]] = None,
) -> dict[str, Any]:
    if manifest and require_text(manifest, "id", source) != registration["id"]:
        raise ValueError(f"{source}: id must be {registration['id']}")

    override_mode, custom_info = extract_registration_overrides(registration)
    manifest_info = manifest.get("info") if manifest else {}
    if manifest and not isinstance(manifest_info, dict):
        raise ValueError(f"{source}: info is required")

    merged_info = merge_info_dicts(manifest_info or {}, custom_info, override_mode)

    result: dict[str, Any] = {
        "id": registration["id"],
        "name": require_text(merged_info, "name", source, max_len=80),
        "author": require_text(merged_info, "author", source, max_len=120),
        "description": clip_description(
            require_text(merged_info, "description", source), source, warnings_out
        ),
        "summary": normalize_summary(merged_info, source),
        "tags": normalize_tags(merged_info.get("tags", []), source),
    }

    default_homepage = f"https://github.com/{repository}" if repository else ""
    homepage_url = merged_info.get("homepage_url", default_homepage)
    if not homepage_url:
        links = merged_info.get("links")
        if isinstance(links, dict) and isinstance(links.get("source_url"), str) and links["source_url"].strip():
            homepage_url = links["source_url"].strip()
    if homepage_url:
        result["homepage_url"] = require_https(homepage_url, "homepage_url", source)
    elif is_url_provider or repository:
        result["homepage_url"] = ""

    local_icon = find_local_icon(reg_path.parent)
    reg_icon_url = custom_info.get("icon_url")
    manifest_icon_url = (manifest_info or {}).get("icon_url")
    manifest_icon_path = (manifest_info or {}).get("icon")

    resolved_icon = ""
    if override_mode == "override" and isinstance(reg_icon_url, str) and reg_icon_url.strip():
        resolved_icon = require_https(reg_icon_url.strip(), "icon_url", source)
    elif override_mode == "override" and local_icon is not None:
        resolved_icon = local_icon_url(registration["id"], local_icon, hub_raw_base)
    elif isinstance(manifest_icon_url, str) and manifest_icon_url.strip():
        resolved_icon = require_https(manifest_icon_url.strip(), "icon_url", source)
    elif isinstance(manifest_icon_path, str) and manifest_icon_path.strip():
        if repository and ref:
            resolved_icon = raw_url(repository, ref, manifest_icon_path.strip())
        elif metadata_url:
            resolved_icon = require_https(urljoin(metadata_url, manifest_icon_path.strip()), "icon", source)
    elif isinstance(reg_icon_url, str) and reg_icon_url.strip():
        resolved_icon = require_https(reg_icon_url.strip(), "icon_url", source)
    elif local_icon is not None:
        resolved_icon = local_icon_url(registration["id"], local_icon, hub_raw_base)

    if resolved_icon:
        result["icon_url"] = resolved_icon

    merged_extra = dict(merged_info)
    if "min_launcher_version" not in merged_extra and "min_launcher_version" in manifest:
        merged_extra["min_launcher_version"] = manifest["min_launcher_version"]
    result["_extra_info"] = merged_extra
    return result


def _version_from_tag(tag: str, prefix: str) -> Optional[str]:
    if not tag.startswith(prefix):
        return None
    return tag[len(prefix) :].strip() or None


def _collect_fallback_refs(registration: dict[str, Any]) -> list[str]:
    refs: list[str] = []
    bootstrap = registration.get("bootstrap_ref")
    if isinstance(bootstrap, str) and bootstrap.strip():
        refs.append(bootstrap.strip())
    raw_list = registration.get("fallback_refs", [])
    if raw_list is not None:
        if not isinstance(raw_list, list) or any(not isinstance(r, str) or not r.strip() for r in raw_list):
            raise ValueError("fallback_refs must be a list of branch/ref names")
        for ref in raw_list:
            cleaned = ref.strip()
            if cleaned not in refs:
                refs.append(cleaned)
    return refs


_INFO_OVERRIDE_KEYS = (
    "name",
    "author",
    "description",
    "summary",
    "homepage_url",
    "icon_url",
    "icon",
    "tags",
    "license",
    "screenshots",
    "links",
    "architectures",
    "dependencies",
    "min_launcher_version",
)


def _field_path(path: str) -> str:
    """Drop array indices so 'info.tags.0' compares as 'info.tags'."""
    return ".".join(part for part in path.split(".") if part and not part.isdigit())


def _overridden_fields(registration: dict[str, Any]) -> set[str]:
    """Manifest field paths that this registration replaces in override mode."""
    fields: set[str] = set()
    if registration.get("minecraft_versions"):
        fields.add("minecraft_versions")
    for key in _INFO_OVERRIDE_KEYS:
        if key in registration:
            fields.add(f"info.{key}")
    for block in ("info", "overrides"):
        block_data = registration.get(block)
        if isinstance(block_data, dict):
            fields.update(f"info.{key}" for key in block_data)
    return fields


def _check_manifest_schema(
    manifest: dict[str, Any],
    registration: dict[str, Any],
    override_mode: str,
    source: Any,
    *,
    strict: bool,
    warnings_out: Optional[list[str]] = None,
    notes_out: Optional[list[str]] = None,
) -> None:
    """Report upstream schema violations, ignoring the ones an override repairs.

    Validating the manifest before the merge made override_mode useless in CI: a
    field the registration replaces still failed the build. A violation is only
    fatal when nothing in mod.json replaces it.
    """
    issues = collect_schema_errors(manifest, "levimod.schema.json")
    if not issues:
        return
    overridden = _overridden_fields(registration) if override_mode == "override" else set()
    for raw_path, message in issues:
        path = _field_path(raw_path)
        if path in overridden:
            if notes_out is not None:
                notes_out.append(
                    f"{source}: upstream {path} is invalid and replaced by mod.json ({message})"
                )
            continue
        text = f"{source}: {path or '<root>'}: {message}"
        if severity("bad_manifest_or_value", strict) == "fail":
            raise ValueError(text)
        if warnings_out is not None:
            warnings_out.append(text)


def _load_remote_manifest(
    http: HttpClient,
    url: str,
    source_label: str,
    *,
    strict: bool,
    registration: Optional[dict[str, Any]] = None,
    override_mode: str = "fallback",
    warnings_out: Optional[list[str]] = None,
    notes_out: Optional[list[str]] = None,
    retry_log: Optional[list[str]] = None,
) -> dict[str, Any]:
    data = json.loads(http.get_text(url, retry_log=retry_log))
    if not isinstance(data, dict):
        raise ValueError(f"{source_label}: manifest must be a JSON object")
    if data.get("schema_version") != 1:
        raise ValueError(f"{source_label}: unsupported schema_version")
    _check_manifest_schema(
        data,
        registration or {},
        override_mode,
        source_label,
        strict=strict,
        warnings_out=warnings_out,
        notes_out=notes_out,
    )
    return data


def _asset_identity(asset: dict[str, Any]) -> tuple[Any, ...]:
    """Everything about an asset that a registration change can alter."""
    return (
        asset.get("name"),
        asset.get("download_url"),
        asset.get("label"),
        asset.get("abi"),
        asset.get("size"),
        asset.get("sha256"),
    )


def _assets_match(cached: list[dict[str, Any]], fresh: list[dict[str, Any]]) -> bool:
    if len(cached) != len(fresh):
        return False
    return [_asset_identity(a) for a in cached] == [_asset_identity(a) for a in fresh]


def _build_cached_release_index(previous_mod: Optional[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    if not isinstance(previous_mod, dict):
        return {}
    return {
        (rel["version"], rel["published_at"]): rel
        for rel in (previous_mod.get("releases") or [])
        if isinstance(rel, dict) and isinstance(rel.get("version"), str) and isinstance(rel.get("published_at"), str)
    }


def _fetch_releases(
    http: "HttpClient",
    repository: str,
    limit: int,
    deadline: float,
    *,
    known_tags: Optional[set[str]] = None,
    notes_out: Optional[list[str]] = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Page the Releases API newest-first, stopping as soon as it stops paying.

    The API caps a page at 100, so ``max_releases`` above that used to be
    silently clamped. Paging also lets an incremental build stop at the first
    tag the previous catalog already knows, instead of walking the whole history
    every run. The per-mod deadline stays the outer safety net.
    """
    per_page = 100
    collected: list[dict[str, Any]] = []
    redirects: list[str] = []
    page = 1
    while len(collected) < limit:
        if time.monotonic() > deadline:
            if notes_out is not None:
                notes_out.append(f"{repository}: stopped paging releases at the per-mod deadline")
            break
        url = f"{GITHUB_API}/repos/{repository}/releases?per_page={per_page}&page={page}"
        batch, page_redirects = http.get_json(url, use_token=True, retry_log=notes_out)
        redirects = redirects or page_redirects
        if not isinstance(batch, list) or not batch:
            break
        for release in batch:
            tag = release.get("tag_name") if isinstance(release, dict) else None
            if known_tags and isinstance(tag, str) and tag in known_tags and collected:
                return collected[:limit], redirects
            collected.append(release)
            if len(collected) >= limit:
                return collected[:limit], redirects
        if len(batch) < per_page:
            break
        page += 1
    return collected[:limit], redirects


def load_github_mod(
    registration: dict[str, Any],
    source: Path,
    http: HttpClient,
    previous_mod: Optional[dict[str, Any]],
    *,
    hub_raw_base: str,
    strict: bool,
    reuse_immutable: bool,
    digest_budget: Optional[HashBudget],
    per_mod_deadline: float = PER_MOD_DEADLINE_SECONDS,
    warnings_out: list[str],
    notes_out: list[str],
    skips_out: Optional[list[tuple[str, str]]] = None,
) -> tuple[dict[str, Any], bool]:
    deadline = time.monotonic() + per_mod_deadline
    repository = require_text(registration, "repository", source)
    if not REPO_PATTERN.fullmatch(repository):
        raise ValueError(f"{source}: repository must be owner/name")

    metadata_path = registration.get("metadata_path", "levimod.json")
    if (
        not isinstance(metadata_path, str)
        or not metadata_path.strip()
        or metadata_path.startswith("/")
        or ".." in Path(metadata_path).parts
    ):
        raise ValueError(f"{source}: metadata_path must be a repository-relative path")
    metadata_path = metadata_path.strip()

    tag_prefix = registration.get("tag_prefix", "v")
    if not isinstance(tag_prefix, str):
        raise ValueError(f"{source}: tag_prefix must be text")

    include_prereleases = registration.get("include_prereleases", False)
    if not isinstance(include_prereleases, bool):
        raise ValueError(f"{source}: include_prereleases must be true or false")

    max_releases = registration.get("max_releases", 20)
    if isinstance(max_releases, bool) or not isinstance(max_releases, int) or max_releases < 1:
        raise ValueError(f"{source}: max_releases must be a positive integer")

    manifest_mode = registration.get("manifest_mode", "tag_then_fallback")
    if manifest_mode not in ("tag_then_fallback", "branch_only", "mod_json_only"):
        raise ValueError(f"{source}: manifest_mode must be tag_then_fallback, branch_only, or mod_json_only")

    override_mode, _ = extract_registration_overrides(registration)
    release_overrides = extract_release_overrides(registration, source)
    used_overrides: set[str] = set()

    def _record_skip(version: str, reason: str, url: str = "") -> None:
        if skips_out is not None:
            skips_out.append((version, reason, url))

    fallback_refs = _collect_fallback_refs(registration)
    if manifest_mode == "branch_only" and not fallback_refs:
        fallback_refs = ["main", "master"]

    known_tags = {
        str(rel.get("_manifest_ref"))
        for rel in (previous_mod or {}).get("releases", []) or []
        if isinstance(rel, dict) and isinstance(rel.get("_manifest_ref"), str)
    }
    try:
        releases, redirects = _fetch_releases(
            http,
            repository,
            max_releases,
            deadline,
            known_tags=known_tags if manifest_mode == "tag_then_fallback" else None,
            notes_out=notes_out,
        )
    except ResourceNotFound as err:
        try:
            repo_meta, _ = http.get_json(f"{GITHUB_API}/repos/{repository}", use_token=True, retry_log=notes_out)
            if isinstance(repo_meta, dict) and repo_meta.get("archived"):
                raise ValueError(f"Repository {repository} is archived") from err
            raise ValueError(f"GitHub releases endpoint returned 404 for {repository}") from err
        except ResourceNotFound as repo_err:
            raise RepositoryNotFoundError(f"Repository {repository} does not exist or is private") from repo_err

    effective_repository = repository
    if redirects:
        try:
            repo_meta, _ = http.get_json(f"{GITHUB_API}/repos/{repository}", use_token=True, retry_log=notes_out)
            moved_repo = repo_meta.get("full_name") if isinstance(repo_meta, dict) else None
            if isinstance(moved_repo, str) and moved_repo.lower() != repository.lower():
                msg = f"Repository {repository} moved to {moved_repo}; update repository in mod.json"
                if severity("repo_moved", strict) == "fail":
                    raise RepositoryMovedError(msg)
                warnings_out.append(msg)
                effective_repository = moved_repo
        except (RepositoryMovedError, TransientHttpError):
            raise
        except Exception:
            pass

    if not isinstance(releases, list):
        raise ValueError(f"{source}: GitHub releases response was invalid")
    if not releases:
        raise ValueError(f"{source}: repository {effective_repository} has no published releases")

    candidates: list[tuple[dict[str, Any], str, str]] = []
    for release in releases:
        if not isinstance(release, dict) or release.get("draft") is True:
            continue
        if release.get("prerelease") is True and not include_prereleases:
            continue
        tag = release.get("tag_name")
        if not isinstance(tag, str):
            continue
        expected_version = _version_from_tag(tag, tag_prefix)
        if not expected_version:
            continue
        published_at = release.get("published_at") or release.get("created_at")
        if not isinstance(published_at, str) or not published_at.strip() or not is_valid_iso8601(published_at):
            continue
        if not _has_candidate_direct_asset(release):
            continue
        candidates.append((release, tag, expected_version))

    if not candidates:
        raise ValueError(f"{source}: no valid GitHub releases with supported assets were discovered")

    shared_manifest: Optional[dict[str, Any]] = None
    shared_ref: Optional[str] = None
    shared_source: str = str(source)

    if manifest_mode == "branch_only":
        for ref in fallback_refs:
            m_url = raw_url(effective_repository, ref, metadata_path)
            m_src = f"{effective_repository}@{ref}/{metadata_path}"
            try:
                shared_manifest = _load_remote_manifest(
                    http,
                    m_url,
                    m_src,
                    strict=strict,
                    registration=registration,
                    override_mode=override_mode,
                    warnings_out=warnings_out,
                    notes_out=notes_out,
                    retry_log=notes_out,
                )
                shared_ref = ref
                shared_source = m_src
                break
            except ResourceNotFound:
                continue
        if shared_manifest is None:
            raise ValueError(f"{source}: could not find {metadata_path} in fallback_refs {fallback_refs}")
    elif manifest_mode == "mod_json_only":
        shared_manifest = {}

    cached_index = _build_cached_release_index(previous_mod) if reuse_immutable else {}
    prev_sha_map = _previous_sha256_by_url(previous_mod)
    catalog_releases: list[dict[str, Any]] = []
    catalog_mod: Optional[dict[str, Any]] = None
    used_cache = False

    def _process_candidate(idx: int, release: dict[str, Any], tag: str, expected_version: str):
        nonlocal used_cache
        if time.monotonic() > deadline:
            raise TransientHttpError(f"{effective_repository}: per-mod deadline ({per_mod_deadline:.0f}s) exceeded")

        published_at = (release.get("published_at") or release.get("created_at")).strip()

        cached_rel = cached_index.get((expected_version, published_at))
        # Reuse is only sound when the manifest came from the tag. In branch_only
        # and mod_json_only a single shared manifest supplies minecraft_versions
        # for every release, so a cached entry would keep the previous
        # compatibility list after the manifest changes -- the one field that can
        # make a native mod load on the wrong Minecraft version. Those modes need
        # no per-release fetch either, so the cache saves nothing there.
        # A cached entry is only reusable when its metadata came from the same
        # immutable tag. In tag_then_fallback a release with no levimod.json of
        # its own borrows one from a mutable branch ref; once a newer release
        # arrives that release becomes idx > 0 and would otherwise be cached with
        # metadata read from a branch that has since changed.
        reusable = (
            manifest_mode == "tag_then_fallback"
            and idx > 0
            and cached_rel is not None
            and cached_rel.get("_manifest_ref") == tag
        )
        if reusable:
            preliminary_assets = collect_release_assets(
                effective_repository, release, {}, registration, override_mode, source, prev_sha_map
            )
            if _assets_match(cached_rel.get("assets") or [], preliminary_assets):
                used_cache = True
                _set_stage(warnings_out, notes_out, stage="cache")
                notes_out.append(
                    f"cache hit for {tag}: entry and assets unchanged since the previous catalog"
                )
                reused = dict(cached_rel)
                reused["changelog"] = normalize_changelog(reused.get("changelog"), source)
                if reused.get("source_url") and not reused.get("changelog_url"):
                    reused["changelog_url"] = reused["source_url"]
                cached_version = str(reused.get("version", ""))
                cached_override = release_overrides.get(cached_version) or {}
                if cached_override:
                    used_overrides.add(cached_version)
                    if _apply_override_to_entry(reused, cached_override):
                        _set_stage(warnings_out, notes_out, stage="cache")
                        notes_out.append(
                            f"{tag}: release_overrides re-applied to the cached entry"
                        )
                return reused, None, tag

        if manifest_mode == "tag_then_fallback" and idx > 0 and cached_rel is not None:
            _set_stage(warnings_out, notes_out, stage="cache")
            previous_ref = cached_rel.get("_manifest_ref")
            if previous_ref != tag:
                notes_out.append(
                    f"cache miss for {tag}: previous entry was built from {previous_ref or 'an unrecorded ref'}"
                )
            else:
                notes_out.append(f"cache miss for {tag}: release assets changed")

        if manifest_mode in ("branch_only", "mod_json_only"):
            manifest = shared_manifest or {}
            manifest_ref = shared_ref or tag
            manifest_source = shared_source
            manifest_version = expected_version
        else:
            manifest_ref = tag
            manifest = None
            manifest_source = f"{effective_repository}@{tag}/{metadata_path}"
            _set_stage(warnings_out, notes_out, stage="manifest")
            try:
                manifest = _load_remote_manifest(
                    http,
                    raw_url(effective_repository, tag, metadata_path),
                    manifest_source,
                    strict=strict,
                    registration=registration,
                    override_mode=override_mode,
                    warnings_out=warnings_out,
                    notes_out=notes_out,
                    retry_log=notes_out,
                )
            except ResourceNotFound:
                # A release that has no manifest of its own may have been produced
                # from a branch fallback in an earlier build. Re-read that same ref
                # so its metadata is refreshed rather than silently frozen; if the
                # ref no longer describes this tag, the release is dropped, which is
                # what branch_only exists to avoid in the first place.
                refs_to_try = list(fallback_refs) if idx == 0 and fallback_refs else []
                if not refs_to_try and cached_rel is not None:
                    previous_ref = cached_rel.get("_manifest_ref")
                    if isinstance(previous_ref, str) and previous_ref and previous_ref != tag:
                        refs_to_try = [previous_ref]
                if refs_to_try:
                    for ref in refs_to_try:
                        fb_src = f"{effective_repository}@{ref}/{metadata_path}"
                        try:
                            manifest = _load_remote_manifest(
                                http,
                                raw_url(effective_repository, ref, metadata_path),
                                fb_src,
                                strict=strict,
                                registration=registration,
                                override_mode=override_mode,
                                warnings_out=warnings_out,
                                notes_out=notes_out,
                                retry_log=notes_out,
                            )
                            manifest_ref = ref
                            manifest_source = fb_src
                            _set_stage(warnings_out, notes_out, stage="source")
                            notes_out.append(f"{metadata_path} missing at {tag}; read {ref} instead")
                            break
                        except ResourceNotFound:
                            continue
                if manifest is None:
                    if (release_overrides.get(expected_version) or {}).get("minecraft_versions"):
                        manifest = {}
                        _set_stage(warnings_out, notes_out, stage="manifest")
                        notes_out.append(
                            f"{effective_repository} {tag} has no {metadata_path}; "
                            f"described by release_overrides[{expected_version!r}]"
                        )
                    else:
                        warnings_out.append(
                            f"{effective_repository} {tag} has no {metadata_path}; skipping release"
                        )
                        _record_skip(
                            expected_version,
                            f"no {metadata_path} at that tag",
                            str(release.get("html_url") or ""),
                        )
                        return None, None, manifest_ref

            if manifest:
                manifest_version = require_text(manifest, "version", manifest_source, max_len=64)
                if manifest_version != expected_version:
                    warnings_out.append(
                        f"{manifest_source}: version {manifest_version} does not match tag {tag}; skipping release"
                    )
                    _record_skip(
                        expected_version,
                        f"manifest says {manifest_version} but the tag says {expected_version}",
                        str(release.get("html_url") or ""),
                    )
                    return None, None, manifest_ref
            else:
                manifest_version = expected_version

        _set_stage(warnings_out, notes_out, stage="compatibility")
        override = release_overrides.get(str(manifest_version)) or {}
        mc_raw = manifest.get("minecraft_versions")
        if mc_raw is None or (override_mode == "override" and registration.get("minecraft_versions")):
            if mc_raw is not None and mc_raw != registration.get("minecraft_versions"):
                notes_out.append(f"{tag}: minecraft_versions replaced by mod.json")
            mc_raw = registration.get("minecraft_versions", mc_raw)
        elif not mc_raw:
            mc_raw = registration.get("minecraft_versions")
        if "minecraft_versions" in override:
            # The maintainer asserted this release's compatibility; it wins over
            # both the manifest and the mod-level default.
            minecraft_versions = list(override["minecraft_versions"])
        else:
            minecraft_versions = normalize_minecraft_versions(mc_raw, manifest_source)

        _set_stage(warnings_out, notes_out, stage="assets")
        assets = collect_release_assets(
            effective_repository,
            release,
            manifest,
            registration,
            override_mode,
            manifest_source,
            prev_sha_map,
            explicit_names=override.get("assets"),
        )
        if not assets:
            warnings_out.append(f"{effective_repository} {tag} has no supported release assets; skipping release")
            _record_skip(
                expected_version,
                "no supported file in the release",
                str(release.get("html_url") or ""),
            )
            return None, None, manifest_ref

        if manifest_mode in ("branch_only", "mod_json_only"):
            raw_changelog = release.get("body") or (manifest.get("changelog") if idx == 0 else "") or ""
        else:
            raw_changelog = manifest.get("changelog", release.get("body", ""))

        release_url = require_https(
            release.get("html_url", f"https://github.com/{effective_repository}/releases"),
            "source_url",
            manifest_source,
        )
        entry: dict[str, Any] = {
            "version": manifest_version,
            "_manifest_ref": manifest_ref,
            "minecraft_versions": minecraft_versions,
            "download_type": "direct",
            "assets": assets,
            "published_at": published_at,
            "changelog": normalize_changelog(raw_changelog, manifest_source),
            "changelog_url": release_url,
            "source_url": release_url,
        }
        if isinstance(release.get("prerelease"), bool):
            entry["prerelease"] = release["prerelease"]
        if isinstance(manifest.get("min_launcher_version"), str) and manifest["min_launcher_version"].strip():
            entry["min_launcher_version"] = manifest["min_launcher_version"].strip()[:64]

        if override:
            used_overrides.add(str(manifest_version))
            # "assets" selects files for this release; it is not a catalog field.
            applied = {k: v for k, v in override.items() if k != "assets"}
            entry.update(applied)
            _set_stage(warnings_out, notes_out, stage="compatibility")
            notes_out.append(f"{tag}: {', '.join(sorted(override))} taken from release_overrides")

        return entry, (manifest, manifest_source, manifest_ref), manifest_ref

    def _process_or_freeze(idx: int, release: dict[str, Any], tag: str, expected_version: str):
        """Freeze only the release that failed, so one bad fetch does not drop the mod."""
        try:
            return _process_candidate(idx, release, tag, expected_version)
        except TransientHttpError as error:
            _set_stage(warnings_out, notes_out, stage="cache")
            published_at = (release.get("published_at") or release.get("created_at") or "").strip()
            frozen = cached_index.get((expected_version, published_at))
            if frozen is not None:
                notes_out.append(f"{tag}: {error}; kept the previously published entry for this release")
                return dict(frozen), None, tag
            notes_out.append(f"{tag}: {error}; release left out of this build")
            return None, None, tag

    if manifest_mode == "tag_then_fallback" and len(candidates) > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(candidates))) as pool:
            futures = [
                pool.submit(_process_or_freeze, idx, rel, tag, ver)
                for idx, (rel, tag, ver) in enumerate(candidates)
            ]
            processed = [f.result() for f in futures]
    else:
        processed = [_process_or_freeze(idx, rel, tag, ver) for idx, (rel, tag, ver) in enumerate(candidates)]

    processed_refs: set[str] = set()
    processed_versions: set[str] = set()
    for entry, info_ctx, _ in processed:
        if entry is None:
            continue
        catalog_releases.append(entry)
        ref = entry.get("_manifest_ref")
        if isinstance(ref, str):
            processed_refs.add(ref)
        version = entry.get("version")
        if isinstance(version, str):
            processed_versions.add(version)
        if catalog_mod is None and info_ctx is not None:
            manifest, manifest_source, manifest_ref = info_ctx
            catalog_mod = build_mod_info_from_sources(
                registration,
                manifest,
                manifest_source,
                source,
                repository=effective_repository,
                ref=manifest_ref,
                hub_raw_base=hub_raw_base,
                warnings_out=warnings_out,
            )

    # Pagination stops at the first tag the previous catalog already knows. Those
    # older entries are immutable per tag, so they carry forward untouched instead
    # of being re-fetched; anything newer was rebuilt above.
    carried = 0
    if manifest_mode == "tag_then_fallback":
        for previous_release in (previous_mod or {}).get("releases", []) or []:
            if not isinstance(previous_release, dict):
                continue
            ref = previous_release.get("_manifest_ref")
            if not isinstance(ref, str) or ref in processed_refs:
                continue
            if previous_release.get("version") in processed_versions:
                continue
            if not previous_release.get("assets"):
                continue
            entry = dict(previous_release)
            version = previous_release.get("version")
            if isinstance(version, str):
                carried_override = release_overrides.get(version) or {}
                if carried_override:
                    used_overrides.add(version)
                    _apply_override_to_entry(entry, carried_override)
            catalog_releases.append(entry)
            processed_refs.add(ref)
            if isinstance(version, str):
                processed_versions.add(version)
            carried += 1
    if carried and notes_out is not None:
        _set_stage(warnings_out, notes_out, stage="cache")
        notes_out.append(f"carried {carried} unchanged release(s) forward from the previous catalog")

    if release_overrides:
        unused = sorted(set(release_overrides) - used_overrides)
        if unused:
            warnings_out.append(
                f"{source}: release_overrides entries matched no release: {', '.join(unused)}"
            )

    if catalog_mod is None or not catalog_releases:
        raise ValueError(f"{source}: no valid GitHub releases were discovered")

    catalog_releases.sort(key=lambda rel: rel["published_at"], reverse=True)
    if digest_budget is not None:
        _backfill_digests(
            http,
            catalog_releases,
            source,
            digest_budget,
            strict=strict,
            warnings_out=warnings_out,
            notes_out=notes_out,
        )
    extra = catalog_mod.pop("_extra_info", {})
    catalog_mod["releases"] = catalog_releases
    apply_optional_mod_metadata(
        catalog_mod, extra, registration, source, catalog_releases, repository=effective_repository
    )
    return catalog_mod, used_cache and len(catalog_releases) > 1


def _release_from_url_manifest(
    manifest: dict[str, Any],
    metadata_url: str,
    prev_sha_map: Optional[dict[str, str]] = None,
    *,
    http: Optional[HttpClient] = None,
    strict: bool = False,
    warnings_out: Optional[list[str]] = None,
    notes_out: Optional[list[str]] = None,
) -> dict[str, Any]:
    version = require_text(manifest, "version", metadata_url, max_len=64)
    minecraft_versions = normalize_minecraft_versions(manifest.get("minecraft_versions"), metadata_url)
    published_at = normalize_published_at(manifest.get("published_at"), metadata_url)

    download = manifest.get("download")
    if not isinstance(download, dict):
        raise ValueError(f"{metadata_url}: download is required")

    download_type = require_text(download, "type", metadata_url).lower()
    if download_type not in ALLOWED_DOWNLOAD_TYPES:
        raise ValueError(f"{metadata_url}: download.type must be direct, browser, or ad")

    download_url = require_https(require_text(download, "url", metadata_url), "download.url", metadata_url)

    rel: dict[str, Any] = {
        "version": version,
        "minecraft_versions": minecraft_versions,
        "download_type": download_type,
        "published_at": published_at,
        "changelog": normalize_changelog(manifest.get("changelog"), metadata_url),
    }

    if isinstance(manifest.get("source_url"), str) and manifest["source_url"].strip():
        src_url = require_https(manifest["source_url"].strip(), "source_url", metadata_url)
        rel["source_url"] = src_url
        rel["changelog_url"] = src_url
    discord_source = manifest.get("discord_source")
    if isinstance(discord_source, dict):
        keys = ("guild_id", "thread_id", "message_id")
        if all(str(discord_source.get(key, "")).isdecimal() for key in keys):
            d_url = "https://discord.com/channels/" + "/".join(str(discord_source[key]) for key in keys)
            rel["source_url"] = d_url
            rel["changelog_url"] = d_url

    if isinstance(manifest.get("prerelease"), bool):
        rel["prerelease"] = manifest["prerelease"]
    if isinstance(manifest.get("min_launcher_version"), str) and manifest["min_launcher_version"].strip():
        rel["min_launcher_version"] = manifest["min_launcher_version"].strip()[:64]

    if download_type == "direct":
        rel["assets"] = [
            _build_direct_asset(
                download_url,
                name=download.get("name"),
                label=download.get("label"),
                abi=download.get("abi"),
                size=download.get("size"),
                explicit_sha=download.get("sha256"),
                prev_sha_map=prev_sha_map,
                http=http,
                strict=strict,
                source=metadata_url,
                warnings_out=warnings_out,
                notes_out=notes_out,
            )
        ]
    else:
        rel["download_url"] = download_url

    return rel


def load_url_mod(
    registration: dict[str, Any],
    source: Path,
    http: HttpClient,
    previous_mod: Optional[dict[str, Any]],
    *,
    hub_raw_base: str,
    strict: bool,
    warnings_out: list[str],
    notes_out: list[str],
) -> dict[str, Any]:
    metadata_url = require_https(require_text(registration, "metadata_url", source), "metadata_url", source)
    override_mode, _ = extract_registration_overrides(registration)
    max_releases = registration.get("max_releases", 20)
    if isinstance(max_releases, bool) or not isinstance(max_releases, int) or max_releases < 1:
        raise ValueError(f"{source}: max_releases must be a positive integer")

    history = registration.get("metadata_urls", [])
    if not isinstance(history, list) or len(history) > 100 or any(not isinstance(u, str) for u in history):
        raise ValueError(f"{source}: metadata_urls must be a list of up to 100 HTTPS URLs")
    history = list(dict.fromkeys(require_https(u, "metadata_urls", source) for u in history))

    manifest = _load_remote_manifest(
        http,
        metadata_url,
        metadata_url,
        strict=strict,
        registration=registration,
        override_mode=override_mode,
        warnings_out=warnings_out,
        notes_out=notes_out,
        retry_log=notes_out,
    )
    catalog_mod = build_mod_info_from_sources(
        registration,
        manifest,
        metadata_url,
        source,
        metadata_url=metadata_url,
        hub_raw_base=hub_raw_base,
        is_url_provider=True,
        warnings_out=warnings_out,
    )

    prev_sha_map = _previous_sha256_by_url(previous_mod)
    releases: list[dict[str, Any]] = []
    seen_versions: set[str] = set()

    inline_releases = manifest.get("releases")
    items = inline_releases if isinstance(inline_releases, list) and inline_releases else [manifest]
    for item in items:
        rel = _release_from_url_manifest(
            item, metadata_url, prev_sha_map, http=http, strict=strict, warnings_out=warnings_out, notes_out=notes_out
        )
        if rel["version"] not in seen_versions:
            releases.append(rel)
            seen_versions.add(rel["version"])

    hist_urls = [u for u in history if u != metadata_url][: max(0, max_releases - len(releases))]
    if hist_urls:
        def _fetch_hist(u: str):
            m = _load_remote_manifest(
                http,
                u,
                u,
                strict=strict,
                registration=registration,
                override_mode=override_mode,
                warnings_out=warnings_out,
                notes_out=notes_out,
                retry_log=notes_out,
            )
            return u, _release_from_url_manifest(
                m, u, prev_sha_map, http=http, strict=strict, warnings_out=warnings_out, notes_out=notes_out
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(hist_urls))) as pool:
            futs = {pool.submit(_fetch_hist, u): u for u in hist_urls}
            for fut in concurrent.futures.as_completed(futs):
                u = futs[fut]
                try:
                    _, rel = fut.result()
                    if rel["version"] not in seen_versions:
                        releases.append(rel)
                        seen_versions.add(rel["version"])
                except Exception as error:
                    warnings_out.append(f"{source}: could not load historical metadata {u}: {error}")

    if isinstance(previous_mod, dict):
        for rel in previous_mod.get("releases", []) or []:
            if isinstance(rel, dict) and rel.get("version") not in seen_versions:
                copied = dict(rel)
                copied["changelog"] = normalize_changelog(copied.get("changelog"), source)
                if copied.get("source_url") and not copied.get("changelog_url"):
                    copied["changelog_url"] = copied["source_url"]
                releases.append(copied)
                seen_versions.add(copied.get("version"))

    releases.sort(key=lambda rel: str(rel.get("published_at", "")), reverse=True)
    trimmed = releases[:max_releases]
    extra = catalog_mod.pop("_extra_info", {})
    catalog_mod["releases"] = trimmed
    apply_optional_mod_metadata(catalog_mod, extra, registration, source, trimmed)
    return catalog_mod


def _link_targets(
    report: "ModReport", mod: dict[str, Any], provider: str, repository: str = ""
) -> None:
    """Record where a reader can go for this mod and for its newest release.

    GitHub mods point at the repository and the release page. Everything else
    points at the file itself, because a url or static mod has no page of its own.
    """
    releases = mod.get("releases") or []
    newest = releases[0] if releases else {}
    assets = newest.get("assets") or []

    def _file_url(release: dict[str, Any]) -> str:
        if release.get("assets"):
            return str(release["assets"][0].get("download_url") or "")
        return str(release.get("download_url") or "")

    if provider == "github":
        homepage = str(mod.get("homepage_url") or "")
        report.source_url = f"https://github.com/{repository}" if repository else homepage
        report.latest_url = str(newest.get("source_url") or "") or _file_url(newest)
    else:
        report.source_url = str(mod.get("homepage_url") or "") or _file_url(newest)
        report.latest_url = _file_url(newest)

    report.release_links = [
        (
            str(release.get("version") or "?"),
            str(release.get("source_url") or "") or _file_url(release),
        )
        for release in releases
    ]


def _apply_legacy_names(mod: dict[str, Any], previous_mods: dict[str, dict[str, Any]]) -> dict[str, Any]:
    previous = previous_mods.get(mod["id"], {})
    names = previous.get("legacy_names", []) if isinstance(previous, dict) else []
    if not isinstance(names, list):
        names = []
    previous_name = previous.get("name") if isinstance(previous, dict) else None
    if isinstance(previous_name, str) and previous_name:
        names = [previous_name, *names]
    mod["legacy_names"] = list(
        dict.fromkeys(name for name in names if isinstance(name, str) and name and len(name) <= 160)
    )[:32]
    return mod


def _normalize_icon_with_fallback(
    raw_bytes: bytes,
    mode: str,
    icon_cache: Optional["IconNormCache"],
) -> tuple[Any, bool, Optional[str]]:
    """Encode the icon and report how it was fitted under the output cap.

    The quality ladder lives in normalize_icon_bytes, so this only adds the cache
    and surfaces the note it returns. Returns (normalized, cache_hit, note).
    """

    if icon_cache is not None:
        norm, hit = icon_cache.get_or_normalize(raw_bytes, mode)
    else:
        norm, hit = normalize_icon_bytes(raw_bytes, mode=mode), False
    return norm, hit, (getattr(norm, "note", "") or None)


DEFAULT_ICON_PATH = ROOT / "assets" / "default-mod-icon.webp"


def _default_icon() -> Optional[tuple[bytes, str]]:
    """The placeholder served when a mod's own icon cannot be used.

    Read as bytes and never re-encoded: it is already 512x512 lossless WebP, and
    running it back through the encoder would rebuild identical pixels for a
    different hash. Returns (bytes, sha256) or None when the file is missing.
    """
    try:
        data = DEFAULT_ICON_PATH.read_bytes()
    except OSError:
        return None
    return data, hashlib.sha256(data).hexdigest()


def _process_mod_icon(
    mod: dict[str, Any],
    source: Path,
    report: ModReport,
    *,
    strict: bool,
    validate_icons: bool,
    normalize_icons: bool,
    icon_normalize_mode: str,
    icons_staging_dir: Optional[Path],
    hub_pages_base: str,
    previous_mod: Optional[dict[str, Any]],
    icon_cache: Optional[IconNormCache],
    require_pillow: bool,
) -> Optional[tuple[str, str]]:
    """Validate and optionally normalize icon using centralized severity policy."""
    local_icon = find_local_icon(source.parent)
    has_remote = isinstance(mod.get("icon_url"), str) and bool(mod["icon_url"])
    if local_icon is None and not has_remote:
        report.icon_summary = "none"
        return None

    if not validate_icons and not normalize_icons:
        return None

    if local_icon is not None:
        icon_res = validate_icon_file(
            local_icon, require_pillow=require_pillow
        )
    else:
        icon_res = validate_icon_url(
            mod["icon_url"], require_pillow=require_pillow
        )

    dims = f"{icon_res.width}x{icon_res.height}" if icon_res.width and icon_res.height else ""
    fmt = icon_res.detected_format or ""
    summary = f"{fmt} {dims}".strip() or "unreadable"
    if not normalize_icons or icons_staging_dir is None:
        # Nothing is re-encoded in this run, so the format shown is the upload's,
        # not what a publish would serve. Say which, or the table reads as if PNG
        # and JPEG were being published.
        keeps_format = icon_normalize_mode == "preserve" and fmt in ("png", "jpeg", "webp")
        target = fmt if keeps_format else "webp"
        summary = f"{summary} (checked, would serve {target})"
    report.icon_summary = summary
    report.notes.extend(icon_res.notes)
    report.warnings.extend(icon_res.warnings)

    icon_strict = strict or validate_icons
    if not icon_res.ok:
        # A rejected icon has no format or size to report, so say what happened.
        reason = (icon_res.errors or icon_res.warnings or ["rejected"])[0]
        reason = reason[len("Icon rejected:"):].strip() if reason.startswith("Icon rejected:") else reason
        report.icon_summary = f"rejected — {reason}"
        # A rejected icon is never passed through: leaving the upstream URL here
        # would publish the very file that failed the check.
        mod.pop("icon_url", None)
        mod.pop("icon_sha256", None)
        kept_previous = False
        if getattr(icon_res, "transient", False) and isinstance(previous_mod, dict):
            # A timeout or a 5xx is not a verdict on the icon. Keep the file the
            # hub already serves rather than dropping a good icon over a blip.
            previous_icon = previous_mod.get("icon_url")
            if isinstance(previous_icon, str) and previous_icon.startswith(hub_pages_base):
                mod["icon_url"] = previous_icon
                if isinstance(previous_mod.get("icon_sha256"), str):
                    mod["icon_sha256"] = previous_mod["icon_sha256"]
                report.icon_summary = f"{reason} (kept the previously published icon)"
                report.warnings.append(
                    "Icon fetch failed for a reason that may not repeat; kept the previous icon"
                )
                kept_previous = True
        if not kept_previous:
            # Ship the placeholder rather than a mod with no icon at all. Every
            # rejected mod points at the same file, so the catalog gains one
            # image, not one per mod.
            placeholder = _default_icon()
            if placeholder is None:
                report.warnings.append(
                    "No icon, and assets/default-mod-icon.webp is missing; the mod ships without one"
                )
            elif icons_staging_dir is not None:
                data, digest = placeholder
                icons_staging_dir.mkdir(parents=True, exist_ok=True)
                placeholder_path = icons_staging_dir / f"{digest[:16]}.webp"
                if not placeholder_path.exists():
                    placeholder_path.write_bytes(data)
                mod["icon_url"] = f"{hub_pages_base}/icons/{placeholder_path.name}"
                mod["icon_sha256"] = digest
                report.icon_summary = f"rejected — {reason} (using the default icon)"
                report.notes.append("Icon rejected; the catalog serves the default icon for this mod")
            else:
                report.icon_summary = f"rejected — {reason} (would use the default icon)"
        if severity("icon_structural", icon_strict) == "fail":
            report.errors.extend(icon_res.errors)
            report.status = "error"
        else:
            report.warnings.extend(icon_res.errors)
        return None

    if normalize_icons and icons_staging_dir is not None and icon_res.raw_bytes is not None:
        try:
            norm, cache_hit, fallback_note = _normalize_icon_with_fallback(
                icon_res.raw_bytes, icon_normalize_mode, icon_cache
            )
            if fallback_note:
                report.notes.append(fallback_note)
            if getattr(norm, "note", ""):
                report.notes.append(norm.note)
            icons_staging_dir.mkdir(parents=True, exist_ok=True)
            # Named by content, so two mods with the same icon share one file and
            # one URL instead of the same bytes being stored and served twice.
            icon_filename = f"{norm.sha256[:16]}.{norm.ext}"
            icon_path = icons_staging_dir / icon_filename
            if not icon_path.exists():
                icon_path.write_bytes(norm.data)
            mod["icon_url"] = f"{hub_pages_base}/icons/{icon_filename}"
            mod["icon_sha256"] = norm.sha256
            prev_same = isinstance(previous_mod, dict) and previous_mod.get("icon_sha256") == norm.sha256
            tag_label = "reused" if (cache_hit or prev_same) else ("preserved" if icon_normalize_mode == "preserve" else "normalized")
            report.icon_summary = f"{norm.fmt} {norm.width}x{norm.height} ({tag_label})"
            return norm.sha256, norm.dhash
        except Exception as error:
            if severity("icon_structural", icon_strict) == "fail":
                report.errors.append(str(error))
                report.status = "error"
            else:
                report.warnings.append(str(error))
            return None

    return None


def _describe_previous_catalog(previous_catalog: Optional[dict[str, Any]]) -> Optional[str]:
    """Say how old the catalog used for fallback is, and warn when it is stale."""
    if not isinstance(previous_catalog, dict):
        return "unavailable; frozen entries cannot be carried forward"
    generated_at = previous_catalog.get("generated_at")
    if not isinstance(generated_at, str):
        return "no generated_at recorded; age unknown"
    try:
        built = datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
    except ValueError:
        return f"unreadable generated_at {generated_at!r}"
    age_days = (datetime.now(timezone.utc) - built).days
    if age_days >= FALLBACK_STALE_DAYS:
        return (
            f"built {age_days} days ago ({generated_at}); anything frozen or carried forward "
            f"is at least that old"
        )
    return f"built {age_days} day(s) ago ({generated_at})"


def load_previous_catalog(http: HttpClient, fallback_url: str) -> tuple[dict[str, dict[str, Any]], Optional[dict[str, Any]]]:
    if not fallback_url:
        return {}, None
    try:
        data, _ = http.get_json(fallback_url)
    except Exception as error:
        print(f"Warning: could not load previous catalog from {fallback_url}: {error}")
        return {}, None
    if not isinstance(data, dict) or not isinstance(data.get("mods"), list):
        return {}, None
    return (
        {mod["id"]: mod for mod in data["mods"] if isinstance(mod, dict) and isinstance(mod.get("id"), str)},
        data,
    )


def load_verified_cache(http: HttpClient, verified_url: str) -> dict[str, str]:
    if not verified_url:
        return {}
    try:
        data, _ = http.get_json(verified_url)
        if isinstance(data, dict) and isinstance(data.get("urls"), dict):
            return {k: v for k, v in data["urls"].items() if isinstance(k, str) and isinstance(v, str)}
    except Exception:
        pass
    return {}


def sweep_dead_links(
    mods: list[dict[str, Any]],
    reports_by_id: dict[str, ModReport],
    http: HttpClient,
    verified_urls: dict[str, str],
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Verify newest release URLs + slice of oldest URLs; drop 404/410 links from catalog only."""
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    updated_verified = dict(verified_urls)

    newest_urls: set[str] = set()
    older_candidates: list[tuple[str, str]] = []
    for mod in mods:
        for idx, rel in enumerate(mod.get("releases") or []):
            urls = (
                [a["download_url"] for a in (rel.get("assets") or []) if isinstance(a.get("download_url"), str)]
                if rel.get("download_type") == "direct"
                else ([rel["download_url"]] if isinstance(rel.get("download_url"), str) else [])
            )
            for u in urls:
                if idx == 0:
                    newest_urls.add(u)
                else:
                    older_candidates.append((updated_verified.get(u, ""), u))

    older_candidates.sort(key=lambda item: item[0])
    to_check = set(newest_urls) | {u for _, u in older_candidates[:SWEEP_OLD_SLICE_LIMIT]}

    results: dict[str, tuple[Optional[int], str]] = {}
    if to_check:
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            futs = {pool.submit(http.head_status, u): u for u in to_check}
            for fut in concurrent.futures.as_completed(futs):
                u = futs[fut]
                try:
                    results[u] = fut.result()
                except Exception as error:
                    results[u] = (None, str(error))

    dead_urls: set[str] = set()
    for u, (status, _) in results.items():
        if status in (404, 410):
            dead_urls.add(u)
            updated_verified.pop(u, None)
        elif status is not None and 200 <= status < 400:
            updated_verified[u] = now_iso

    surviving_mods: list[dict[str, Any]] = []
    for mod in mods:
        rep = reports_by_id.get(mod["id"])
        kept_releases: list[dict[str, Any]] = []
        dropped_count = 0

        for rel in mod.get("releases") or []:
            if rel.get("download_type") == "direct":
                kept_assets = [a for a in (rel.get("assets") or []) if a.get("download_url") not in dead_urls]
                if kept_assets:
                    kept_releases.append({**rel, "assets": kept_assets})
                else:
                    dropped_count += 1
            elif rel.get("download_url") in dead_urls:
                dropped_count += 1
            else:
                kept_releases.append(rel)

        if dropped_count and rep:
            rep.notes.append(f"Pruned {dropped_count} release(s) with 404/410 links")

        if kept_releases:
            surviving_mods.append(
                {
                    **mod,
                    "releases": kept_releases,
                    "latest_version": kept_releases[0]["version"],
                    "updated_at": kept_releases[0]["published_at"],
                }
            )
        elif rep:
            rep.status = "unavailable"
            rep.releases_count = 0
            rep.warnings.append("All releases returned 404/410; omitted from catalog")

    # Keep only URLs the catalogue still references. Dead links are already gone;
    # this also drops the ones that left with a removed mod or a pruned release,
    # which otherwise accumulate for the life of the repository.
    live_urls: set[str] = set()
    for mod in surviving_mods:
        for rel in mod.get("releases") or []:
            if rel.get("download_type") == "direct":
                live_urls.update(
                    a["download_url"]
                    for a in (rel.get("assets") or [])
                    if isinstance(a.get("download_url"), str)
                )
            elif isinstance(rel.get("download_url"), str):
                live_urls.add(rel["download_url"])
    dropped_entries = len(updated_verified) - len(set(updated_verified) & live_urls)
    updated_verified = {u: ts for u, ts in updated_verified.items() if u in live_urls}

    print(
        f"Link sweep: {len(to_check)} checked, {len(dead_urls)} dead, "
        f"{len(updated_verified)} verified in total"
        + (f", {dropped_entries} stale entr(ies) dropped" if dropped_entries else "")
    )
    return surviving_mods, updated_verified


def detect_changed_mods(base_ref: str) -> tuple[bool, set[str], set[str]]:
    """Return (full_rebuild_needed, changed_mod_ids, removed_mod_ids) relative to base_ref."""
    proc = subprocess.run(
        ["git", "diff", "--name-status", f"{base_ref}...HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git diff failed against {base_ref}: {proc.stderr.strip()}")

    full_rebuild = False
    changed: set[str] = set()
    removed: set[str] = set()
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        status = parts[0]
        for rel_path in parts[1:]:
            norm = rel_path.replace("\\", "/")
            if norm.startswith(("scripts/", "schemas/", ".github/workflows/")):
                full_rebuild = True
            elif norm.startswith("mods/"):
                segments = norm.split("/")
                if len(segments) >= 3:
                    mod_id = segments[1]
                    if status.startswith("D") and not (MODS_ROOT / mod_id / "mod.json").is_file():
                        removed.add(mod_id)
                    else:
                        changed.add(mod_id)

    return full_rebuild, changed - removed, removed


def process_single_mod(
    source: Path,
    previous_mods: dict[str, dict[str, Any]],
    http: HttpClient,
    *,
    hub_raw_base: str,
    hub_pages_base: str,
    strict: bool,
    keep_going: bool = False,
    reuse_immutable: bool,
    digest_budget: Optional[HashBudget] = None,
    per_mod_deadline: float = PER_MOD_DEADLINE_SECONDS,
    validate_icons: bool,
    normalize_icons: bool,
    output_dir: Optional[Path] = None,
    icons_staging_dir: Optional[Path] = None,
    icon_cache: Optional[IconNormCache] = None,
    require_pillow: bool,
) -> tuple[Optional[dict[str, Any]], ModReport, Optional[tuple[str, str]]]:
    mod_id = source.parent.name
    report = ModReport(mod_id=mod_id, source=source)

    report.stage = "manifest"
    schema_errors, schema_warnings = validate_mod_registration_file(source)
    report.warnings.extend(schema_warnings)
    if schema_errors:
        report.status = "error"
        report.errors.extend(schema_errors)
        return None, report, None

    data = json.loads(source.read_text(encoding="utf-8"))
    # Set the link before any early return, so a skipped mod is still reachable.
    if data.get("provider") == "github" and data.get("repository"):
        report.source_url = f"https://github.com/{data['repository']}"
    if data.get("enabled", True) is False:
        report.status = "skipped"
        report.note = "disabled"
        return None, report, None

    icon_normalize_mode = data.get("icon_normalize", "webp-lossless")
    if icon_normalize_mode not in ICON_NORMALIZE_MODES:
        report.status = "error"
        report.errors.append(f"{source}: invalid icon_normalize {icon_normalize_mode!r}")
        return None, report, None

    provider = str(data.get("provider", "static")).strip().lower()
    report.provider = provider
    previous = previous_mods.get(mod_id)

    try:
        report.stage = "source"
        if provider == "static":
            mod = load_static_mod(
                data,
                source,
                hub_raw_base,
                http,
                previous,
                strict=strict,
                warnings_out=report.warnings,
                notes_out=report.notes,
            )
            report.status = "ok"
        elif provider == "github":
            mod, used_cache = load_github_mod(
                data,
                source,
                http,
                previous,
                hub_raw_base=hub_raw_base,
                strict=strict,
                reuse_immutable=reuse_immutable,
                digest_budget=digest_budget,
                per_mod_deadline=per_mod_deadline,
                warnings_out=report.warnings,
                notes_out=report.notes,
                skips_out=report.skips,
            )
            report.status = "cached" if used_cache else "ok"
        elif provider == "url":
            mod = load_url_mod(
                data,
                source,
                http,
                previous,
                hub_raw_base=hub_raw_base,
                strict=strict,
                warnings_out=report.warnings,
                notes_out=report.notes,
            )
            report.status = "ok"
        else:
            raise ValueError(f"{source}: provider must be static, github, or url")
    except RepositoryNotFoundError as error:
        action = severity("repo_gone", strict)
        if action == "unavailable" and keep_going:
            report.status = "unavailable"
            report.warnings.append(str(error))
        elif action == "unavailable":
            report.status = "error"
            report.errors.append(str(error))
        else:
            report.status = "error"
            report.errors.append(str(error))
        return None, report, None
    except TransientHttpError as error:
        action = severity("network_error", strict)
        if action == "frozen" and previous is not None:
            mod = dict(previous)
            pinned_ver = (mod.get("releases") or [{}])[0].get("version", "?")
            report.status = "frozen"
            report.warnings.append(f"{error}; frozen at v{pinned_ver}")
        elif keep_going and not strict:
            report.status = "unavailable"
            report.warnings.append(str(error))
            return None, report, None
        else:
            report.status = "error"
            report.errors.append(str(error))
            return None, report, None
    except Exception as error:
        action = severity("bad_manifest_or_value", strict)
        if action == "warn" and previous is not None:
            mod = dict(previous)
            pinned_ver = (mod.get("releases") or [{}])[0].get("version", "?")
            report.status = "frozen"
            report.warnings.append(f"{error}; frozen at v{pinned_ver}")
        elif action == "warn" and keep_going:
            report.status = "unavailable"
            report.warnings.append(str(error))
            return None, report, None
        else:
            report.status = "error"
            report.errors.append(str(error))
            return None, report, None

    mod = _apply_legacy_names(mod, previous_mods)
    report.releases_count = len(mod.get("releases", []))
    if mod.get("releases"):
        report.latest_version = str(mod["releases"][0].get("version", ""))
    _link_targets(report, mod, provider, str(data.get("repository") or ""))

    staging_target = (
        icons_staging_dir
        if icons_staging_dir is not None
        else (output_dir / "icons" if output_dir is not None else None)
    )
    icon_hashes = _process_mod_icon(
        mod,
        source,
        report,
        strict=strict,
        validate_icons=validate_icons,
        normalize_icons=normalize_icons,
        icon_normalize_mode=icon_normalize_mode,
        icons_staging_dir=staging_target,
        hub_pages_base=hub_pages_base,
        previous_mod=previous,
        icon_cache=icon_cache,
        require_pillow=require_pillow,
    )
    if report.errors:
        return None, report, None

    if report.warnings and report.status == "ok":
        report.status = "warn"
    return mod, report, icon_hashes


def flag_duplicate_icons(
    icon_records: dict[str, tuple[str, str]],
    reports_by_id: dict[str, ModReport],
    *,
    shared_icon_ok_ids: Optional[set[str]] = None,
) -> None:
    """Warn when distinct mod IDs share identical or near-identical icons."""
    allowed = shared_icon_ok_ids or set()
    by_sha: dict[str, list[str]] = {}
    items = sorted(icon_records.items())
    for mod_id, (sha, _) in items:
        by_sha.setdefault(sha, []).append(mod_id)

    for _, ids in by_sha.items():
        if len(ids) > 1 and not all(mid in allowed for mid in ids):
            joined = ", ".join(ids)
            for mid in ids:
                if mid not in allowed and mid in reports_by_id:
                    reports_by_id[mid].warnings.append(f"Icon matches exact SHA-256 of other mod(s): {joined}")

    for idx, (id_a, (sha_a, dhash_a)) in enumerate(items):
        for id_b, (sha_b, dhash_b) in items[idx + 1 :]:
            if sha_a == sha_b or (id_a in allowed and id_b in allowed):
                continue
            if dhash_distance(dhash_a, dhash_b) <= 4:
                for mid, other in ((id_a, id_b), (id_b, id_a)):
                    if mid not in allowed and mid in reports_by_id:
                        reports_by_id[mid].warnings.append(f"Icon visually matches '{other}' (near-duplicate dHash)")


def semantic_catalog_digest(mods: list[dict[str, Any]]) -> str:
    payload = json.dumps({"schema_version": 2, "mods": mods}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _escape_gh_annotation(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def emit_github_annotations(reports: list[ModReport]) -> None:
    """Emit annotations, tagged with the stage that produced each message."""
    for rep in reports:
        rel_file = rep.source.relative_to(ROOT).as_posix() if rep.source.is_relative_to(ROOT) else str(rep.source)
        escaped_file = _escape_gh_annotation(rel_file)
        stages = {(d.severity, d.message): d.stage for d in rep.diagnostics}
        for warn in rep.warnings:
            stage = stages.get(("warn", warn), rep.stage)
            print(f"::warning file={escaped_file}::{_escape_gh_annotation(f'[{stage}] {warn}')}")
        for err in rep.errors:
            stage = stages.get(("error", err), rep.stage)
            print(f"::error file={escaped_file}::{_escape_gh_annotation(f'[{stage}] {err}')}")


def render_markdown_summary(
    reports: list[ModReport],
    *,
    catalog_size_bytes: Optional[int],
    changed: Optional[bool],
    mode_label: str,
    fallback_note: Optional[str] = None,
    catalog_url: Optional[str] = None,
    icons_normalized: bool = True,
) -> str:
    counts = {s: 0 for s in ("ok", "cached", "frozen", "skipped", "removed", "unavailable", "warn", "error")}
    for rep in reports:
        counts[rep.status] = counts.get(rep.status, 0) + 1

    published = [r for r in reports if r.status in ("ok", "cached", "warn", "frozen")]
    skipped_mods = [r for r in reports if r.status == "skipped"]
    # In a filtered PR build every untouched mod is reported as skipped; one line
    # is enough for those, or they bury the mods the PR actually changed.
    untouched = [r for r in skipped_mods if r.note == "unchanged in PR"]
    skipped_mods = [r for r in skipped_mods if r.note != "unchanged in PR"]
    removed = [r for r in reports if r.status == "removed"]
    dropped = [r for r in reports if r.status == "unavailable"]
    failed = [r for r in reports if r.status == "error"]
    releases_published = sum(r.releases_count for r in published)
    releases_excluded = sum(len(r.skips) for r in reports)

    lines = [f"## LeviModHub {mode_label}", ""]
    summary_bits = [f"**{len(published)} published**", f"{len(skipped_mods)} skipped"]
    if removed:
        summary_bits.append(f"{len(removed)} removed")
    if dropped:
        summary_bits.append(f"{len(dropped)} dropped")
    if failed:
        summary_bits.append(f"{len(failed)} failed")
    lines.append(f"- **Mods**: {len(reports)} checked · " + " · ".join(summary_bits))
    if untouched:
        lines.append(f"- **Unchanged**: {len(untouched)} mods not rebuilt")
    lines.append(
        f"- **Releases**: **{releases_published} published** · {releases_excluded} excluded"
    )
    if catalog_url:
        size = f" · {catalog_size_bytes:,} bytes" if catalog_size_bytes is not None else ""
        lines.append(f"- **Catalog**: {catalog_url}{size}")
    elif catalog_size_bytes is not None:
        lines.append(f"- **Catalog**: {catalog_size_bytes:,} bytes")
    if changed is not None:
        lines.append(f"- **Changed**: {'yes' if changed else 'no, deploy skipped'}")
    if fallback_note:
        lines.append(f"- **Previous catalog**: {fallback_note}")

    # 1. mods that were not published at all
    if skipped_mods or removed or dropped or failed:
        lines.extend(["", "### Not published", "", "| Mod | Outcome | Reason |", "| --- | --- | --- |"])
        for rep in skipped_mods:
            reason = rep.note or "disabled"
            lines.append(f"| {_mod_link(rep)} | skipped | {_cell(reason)} |")
        for rep in removed:
            lines.append(f"| {_mod_link(rep)} | removed | {_cell(rep.note or 'deleted')} |")
        for rep in dropped:
            reason = (rep.errors + rep.warnings)[0] if (rep.errors or rep.warnings) else "no releases"
            lines.append(f"| {_mod_link(rep)} | dropped | {_cell(reason)} |")
        for rep in failed:
            reason = rep.errors[0] if rep.errors else "build failed"
            lines.append(f"| {_mod_link(rep)} | failed | {_cell(reason)} |")

    # 2. releases left out, one row each
    excluded = [
        (rep.mod_id, version, reason, url)
        for rep in reports
        for version, reason, url in rep.skips
    ]
    if excluded:
        lines.extend(["", f"### Excluded releases ({len(excluded)})", "",
                      "| Release | Why |", "| --- | --- |"])
        for mod_id, version, reason, url in sorted(excluded):
            label = f"`{mod_id}` {version or '-'}"
            if url:
                lines.append(f"| [{label}]({url}) | {_cell(reason)} |")
            else:
                lines.append(f"| {label} | {_cell(reason)} |")

    # 3. icons that needed work, since a plain reuse is not worth a row
    icon_rows = [
        (r.mod_id, r.icon_summary)
        for r in reports
        if r.icon_summary and r.icon_summary not in ("-", "none") and "(reused)" not in r.icon_summary
    ]
    if icon_rows:
        heading = "Icons processed" if icons_normalized else "Icons checked"
        lines.extend(["", f"### {heading} ({len(icon_rows)})", "",
                      "| Mod | Result |", "| --- | --- |"])
        by_id = {r.mod_id: r for r in reports}
        for mod_id, summary in sorted(icon_rows):
            lines.append(f"| {_mod_link(by_id[mod_id])} | {_cell(summary)} |")

    # 4. what shipped
    total_versions = sum(len(r.release_links) for r in published)
    lines.extend(["", f"### Published ({len(published)} mods, {total_versions} versions)", "",
                  "| Mod | Versions |", "| --- | --- |"])
    for rep in published:
        if rep.release_links:
            versions = "<br>".join(
                f"[{version}]({url})" if url else version
                for version, url in rep.release_links
            )
        else:
            versions = "-"
        suffix = " *(retained)*" if rep.status == "frozen" else ""
        lines.append(f"| {_mod_link(rep)}{suffix} | {versions} |")

    detail_block = _render_diagnostics(reports)
    if detail_block:
        lines.extend(["", detail_block])
    return "\n".join(lines) + "\n"


def _mod_link(rep: ModReport) -> str:
    """The mod id, linked to its repository or its file."""
    label = f"`{rep.mod_id}`"
    return f"[{label}]({rep.source_url})" if rep.source_url else label


def _cell(text: str, limit: int = 90) -> str:
    """One markdown table cell: single line, no pipes, not endless."""
    flat = " ".join(str(text).split()).replace("|", "\\|")
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _render_diagnostics(reports: list[ModReport]) -> str:
    """Per-mod diagnostics grouped by stage, for anything that is not a plain OK."""
    interesting = [r for r in reports if r.diagnostics and r.status not in ("ok", "skipped")]
    if not interesting:
        return ""

    lines = ["### Other notes", ""]
    for rep in sorted(interesting, key=lambda r: r.mod_id):
        by_stage: dict[str, list[Diagnostic]] = {}
        for diagnostic in rep.diagnostics:
            # Releases left out are already one row each under "Excluded releases".
            if diagnostic.message.endswith("; skipping release"):
                continue
            by_stage.setdefault(diagnostic.stage, []).append(diagnostic)
        if not by_stage:
            continue
        lines.append(f"**`{rep.mod_id}`** — {rep.outcome} ({rep.status})")
        for stage in DIAGNOSTIC_STAGES:
            entries = by_stage.pop(stage, None)
            if not entries:
                continue
            lines.append(f"- *{stage}*")
            for diagnostic in entries:
                marker = {"error": "error", "warn": "warning", "note": "note"}[diagnostic.severity]
                lines.append(f"  - {marker}: {diagnostic.message}")
        for stage, entries in by_stage.items():
            lines.append(f"- *{stage}*")
            for diagnostic in entries:
                lines.append(f"  - {diagnostic.severity}: {diagnostic.message}")
        lines.append("")
    return "\n".join(lines).rstrip() if len(lines) > 2 else ""


def _select_sources(args: argparse.Namespace) -> tuple[list[Path], list[Path], list[ModReport]]:
    all_sources = sorted(MODS_ROOT.glob("*/mod.json"))
    extra_reports: list[ModReport] = []
    if args.mods:
        wanted = {m.strip() for m in args.mods.split(",") if m.strip()}
        return all_sources, [s for s in all_sources if s.parent.name in wanted], extra_reports
    if args.changed_base:
        full_rebuild, changed_ids, removed_ids = detect_changed_mods(args.changed_base)
        for rid in sorted(removed_ids):
            extra_reports.append(
                ModReport(mod_id=rid, source=MODS_ROOT / rid / "mod.json", provider="-", status="removed", note="deleted in PR")
            )
        if not full_rebuild or args.only_changed_mods:
            selected = [s for s in all_sources if s.parent.name in changed_ids]
            for s in all_sources:
                if s.parent.name not in changed_ids:
                    extra_reports.append(
                        ModReport(mod_id=s.parent.name, source=s, provider="-", status="skipped", note="unchanged in PR")
                    )
            return all_sources, selected, extra_reports
    return all_sources, all_sources, extra_reports


def _atomic_write_text(path: Path, text: str) -> None:
    """Write through a temp file in the same directory, then rename.

    ``os.replace`` is atomic within one filesystem, so a reader never sees a
    half-written file and a crash mid-write leaves the previous one intact. A
    plain ``write_text`` truncates first, which would publish a broken catalog.
    """
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _write_outputs(
    args: argparse.Namespace,
    mods: list[dict[str, Any]],
    previous_catalog: Optional[dict[str, Any]],
    staging_icons_dir: Optional[Path],
    verified_urls: dict[str, str],
) -> tuple[int, bool]:
    ids = [mod["id"] for mod in mods]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate mod id")

    mods.sort(key=lambda mod: mod["name"].casefold())
    new_digest = semantic_catalog_digest(mods)
    changed = (
        new_digest != semantic_catalog_digest(previous_catalog["mods"])
        if previous_catalog and isinstance(previous_catalog.get("mods"), list)
        else True
    )
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {"schema_version": 2, "generated_at": generated_at, "mods": mods}
    serialized = (
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
        if args.pretty
        else json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    )

    args.output_dir.mkdir(parents=True, exist_ok=True)
    out_path = args.output_dir / "catalog.json"
    _atomic_write_text(out_path, serialized)
    catalog_size = out_path.stat().st_size

    if staging_icons_dir is not None and staging_icons_dir.exists():
        final_icons_dir = args.output_dir / "icons"
        if final_icons_dir.exists():
            shutil.rmtree(final_icons_dir)
        os.replace(staging_icons_dir, final_icons_dir)

    meta_payload = {
        "schema_version": 2,
        "generated_at": generated_at,
        "mod_count": len(mods),
        "sha256": new_digest,
        "changed": changed,
        "size_bytes": catalog_size,
    }
    # Every published file is minified unless --pretty asks otherwise. meta.json
    # was the odd one out, and it is the file a client polls most often.
    meta_serialized = (
        json.dumps(meta_payload, indent=2, ensure_ascii=False) + "\n"
        if args.pretty
        else json.dumps(meta_payload, separators=(",", ":"), ensure_ascii=False)
    )
    _atomic_write_text(args.output_dir / "meta.json", meta_serialized)
    if args.sweep_links:
        _atomic_write_text(
            args.output_dir / "verified.json",
            json.dumps({"updated_at": generated_at, "urls": verified_urls}, separators=(",", ":")),
        )
    return catalog_size, changed


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build and validate the LeviModHub catalog.")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    parser.add_argument("--pretty", action="store_true", help="Write indented catalog.json instead of minified JSON.")
    parser.add_argument("--strict", action="store_true", help="Fail instead of warning/freezing on errors.")
    parser.add_argument("--keep-going", action="store_true", help="Mark permanent failures unavailable instead of failing.")
    parser.add_argument("--check-only", action="store_true", help="Validate mods without writing dist/catalog.json.")
    parser.add_argument("--changed-base", default="", help="Only build/validate mods changed relative to git ref.")
    parser.add_argument("--only-changed-mods", action="store_true", help="With --changed-base, check only changed mods.")
    parser.add_argument("--mods", default="", help="Comma-separated list of mod IDs to process.")
    parser.add_argument("--no-reuse", action="store_true", help="Do not reuse immutable releases from previous catalog.")
    parser.add_argument("--no-fallback", action="store_true", help="Skip fetching CATALOG_FALLBACK_URL.")
    parser.add_argument("--validate-icons", action="store_true", help="Validate local and remote mod icons.")
    parser.add_argument("--normalize-icons", action="store_true", help="Re-encode icons to dist/icons/ and add icon_sha256.")
    parser.add_argument("--sweep-links", action="store_true", help="HEAD-check release links and prune 404/410 entries.")
    parser.add_argument("--require-pillow", action="store_true", help="Fail if Pillow is missing during icon checks.")
    parser.add_argument("--workers", type=int, default=8, help="Concurrent mod fetch workers.")
    parser.add_argument(
        "--per-mod-deadline",
        type=float,
        default=PER_MOD_DEADLINE_SECONDS,
        help="Seconds a single mod may spend before its remaining releases are skipped.",
    )
    parser.add_argument(
        "--hash-max-assets",
        type=int,
        default=HASH_MAX_ASSETS_PER_BUILD,
        help="Assets to hash for missing digests in one build.",
    )
    parser.add_argument(
        "--hash-max-bytes",
        type=int,
        default=HASH_MAX_BYTES_PER_BUILD,
        help="Bytes to download for missing digests in one build.",
    )
    parser.add_argument("--summary-file", type=Path, default=None, help="Markdown summary path.")
    parser.add_argument("--github-annotations", action="store_true", help="Emit GitHub ::warning:: and ::error:: lines.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    fallback_url = "" if args.no_fallback else os.environ.get("CATALOG_FALLBACK_URL", "").strip()
    hub_raw_base = _default_hub_raw_base()
    hub_pages_base = _default_hub_pages_base()

    http = HttpClient(github_token=os.environ.get("GITHUB_TOKEN", "").strip())
    try:
        all_sources, selected_sources, extra_reports = _select_sources(args)
        if len(selected_sources) != len(all_sources) and not args.check_only:
            print("Refusing to write partial catalog when filtering mods; pass --check-only", file=sys.stderr)
            return 2

        previous_mods, previous_catalog = load_previous_catalog(http, fallback_url)
        fallback_note = _describe_previous_catalog(previous_catalog)
        verified_urls: dict[str, str] = {}
        if args.sweep_links and fallback_url and not args.check_only:
            verified_urls = load_verified_cache(http, fallback_url.rsplit("/", 1)[0] + "/verified.json")

        shared_icon_ok_ids: set[str] = set()
        for src in selected_sources:
            try:
                raw_cfg = json.loads(src.read_text(encoding="utf-8"))
                if isinstance(raw_cfg, dict) and raw_cfg.get("shared_icon_ok") is True:
                    shared_icon_ok_ids.add(src.parent.name)
            except Exception:
                pass

        staging_icons_dir: Optional[Path] = None
        if args.normalize_icons and not args.check_only:
            staging_icons_dir = args.output_dir / ".icons-staging"
            if staging_icons_dir.exists():
                shutil.rmtree(staging_icons_dir)

        mods: list[dict[str, Any]] = []
        reports: list[ModReport] = list(extra_reports)
        icon_records: dict[str, tuple[str, str]] = {}
        icon_cache = IconNormCache()
        digest_budget = (
            None
            if args.check_only
            else HashBudget(args.hash_max_assets, args.hash_max_bytes)
        )

        if selected_sources:
            max_workers = max(1, min(args.workers, len(selected_sources)))
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
                future_map = {
                    pool.submit(
                        process_single_mod,
                        source,
                        previous_mods,
                        http,
                        hub_raw_base=hub_raw_base,
                        hub_pages_base=hub_pages_base,
                        strict=args.strict,
                        keep_going=args.keep_going,
                        reuse_immutable=not args.no_reuse,
                        digest_budget=digest_budget,
                        per_mod_deadline=args.per_mod_deadline,
                        validate_icons=args.validate_icons,
                        normalize_icons=args.normalize_icons and not args.check_only,
                        icons_staging_dir=staging_icons_dir,
                        icon_cache=icon_cache,
                        require_pillow=args.require_pillow,
                    ): source
                    for source in selected_sources
                }
                for future in concurrent.futures.as_completed(future_map):
                    src = future_map[future]
                    try:
                        mod, rep, icon_hashes = future.result()
                    except Exception as error:
                        mod, icon_hashes = None, None
                        rep = ModReport(
                            mod_id=src.parent.name,
                            source=src,
                            status="error",
                            errors=[f"Unhandled worker error: {error}"],
                        )
                    reports.append(rep)
                    if mod is not None:
                        mods.append(mod)
                        if icon_hashes is not None:
                            icon_records[mod["id"]] = icon_hashes

        reports_by_id = {r.mod_id: r for r in reports}
        if icon_records:
            flag_duplicate_icons(icon_records, reports_by_id, shared_icon_ok_ids=shared_icon_ok_ids)
            for rep in reports:
                if rep.warnings and rep.status == "ok":
                    rep.status = "warn"

        errors = [r for r in reports if r.status == "error"]
        if not errors and args.sweep_links and not args.check_only:
            mods, verified_urls = sweep_dead_links(mods, reports_by_id, http, verified_urls)

        reports.sort(key=lambda r: r.mod_id)
        if args.github_annotations or os.environ.get("GITHUB_ACTIONS") == "true":
            emit_github_annotations(reports)

        catalog_size: Optional[int] = None
        changed: Optional[bool] = None
        if not errors and not args.check_only:
            catalog_size, changed = _write_outputs(args, mods, previous_catalog, staging_icons_dir, verified_urls)
        elif staging_icons_dir is not None and staging_icons_dir.exists():
            shutil.rmtree(staging_icons_dir)

        summary_md = render_markdown_summary(
            reports,
            catalog_size_bytes=catalog_size,
            changed=changed,
            mode_label="PR Validation" if args.check_only else "Catalog Build",
            fallback_note=fallback_note,
            catalog_url=(
                None
                if args.check_only
                else f"{_default_hub_pages_base()}/catalog.json"
            ),
            icons_normalized=bool(getattr(args, "normalize_icons", False)),
        )
        print(summary_md)

        summary_target = args.summary_file or (
            Path(os.environ["GITHUB_STEP_SUMMARY"]) if os.environ.get("GITHUB_STEP_SUMMARY") else None
        )
        if summary_target is not None:
            summary_target.parent.mkdir(parents=True, exist_ok=True)
            with summary_target.open("a", encoding="utf-8") as handle:
                handle.write(summary_md)

        if errors:
            for rep in errors:
                for err in rep.errors:
                    print(f"ERROR [{rep.mod_id}]: {err}", file=sys.stderr)
            return 1
        return 0
    finally:
        http.close()


if __name__ == "__main__":
    raise SystemExit(main())

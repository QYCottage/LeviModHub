"""Build, validate, and summarize the LeviModHub catalog."""

from __future__ import annotations

import argparse
import concurrent.futures
import fnmatch
import hashlib
import json
import os
import random
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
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
    LOCAL_ICON_EXTENSIONS,
    IconValidationResult,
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
    validate_with_schema,
)


ROOT = SCRIPT_DIR.parent
MODS_ROOT = ROOT / "mods"
GITHUB_API = "https://api.github.com"
MAX_METADATA_BYTES = 16 * 1024 * 1024
TRANSIENT_HTTP_CODES = {408, 429, 500, 502, 503, 504}


class ResourceNotFound(RuntimeError):
    """HTTP 404 or 410 permanent missing resource."""


class TransientHttpError(RuntimeError):
    """Temporary network/HTTP failure after exhausting retries."""


class RepositoryMovedError(RuntimeError):
    """GitHub repository redirected to a different owner/name."""


def _default_hub_raw_base() -> str:
    env_val = os.environ.get("HUB_RAW_BASE", "").strip()
    if env_val:
        return env_val.rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if repo:
        return f"https://raw.githubusercontent.com/{repo}/main"
    return "https://raw.githubusercontent.com/QYCottage/LeviModHub/main"


class HttpClient:
    """Thread-safe HTTP client with connection pooling, retries, and scoped GitHub auth."""

    def __init__(self, github_token: str = "", timeout: int = 25, max_retries: int = 3) -> None:
        self.github_token = github_token.strip()
        self.timeout = timeout
        self.max_retries = max_retries
        self._session = None
        if requests is not None:
            session = requests.Session()
            adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            self._session = session

    def close(self) -> None:
        if self._session is not None:
            self._session.close()

    def _headers(self, url: str, accept: str, use_token: bool) -> dict[str, str]:
        headers = {
            "Accept": accept,
            "User-Agent": "LeviModHub-catalog-builder",
        }
        host = (urlparse(url).hostname or "").lower()
        if use_token and self.github_token and host == "api.github.com":
            headers["Authorization"] = f"Bearer {self.github_token}"
            headers["X-GitHub-Api-Version"] = "2022-11-28"
        return headers

    def get_bytes(
        self,
        url: str,
        *,
        accept: str = "application/vnd.github+json",
        use_token: bool = False,
    ) -> tuple[bytes, list[str]]:
        """Fetch bytes with retries; returns (payload, redirect_urls)."""
        headers = self._headers(url, accept, use_token)
        last_error: Optional[Exception] = None

        for attempt in range(self.max_retries):
            try:
                if self._session is not None:
                    resp = self._session.get(
                        url,
                        headers=headers,
                        timeout=self.timeout,
                        stream=True,
                    )
                    status = resp.status_code
                    if status in (404, 410):
                        resp.close()
                        raise ResourceNotFound(url)
                    if status in TRANSIENT_HTTP_CODES or (
                        status == 403 and resp.headers.get("X-RateLimit-Remaining") == "0"
                    ):
                        retry_after = resp.headers.get("Retry-After")
                        detail = resp.text[:300]
                        resp.close()
                        raise TransientHttpError(
                            f"HTTP {status} for {url}: {detail}",
                        ) if attempt == self.max_retries - 1 else self._sleep_before_retry(
                            attempt, retry_after
                        )
                    if status >= 400:
                        detail = resp.text[:300]
                        resp.close()
                        raise RuntimeError(f"HTTP {status} for {url}: {detail}")

                    chunks: list[bytes] = []
                    total = 0
                    for chunk in resp.iter_content(chunk_size=65536):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > MAX_METADATA_BYTES:
                            resp.close()
                            raise ValueError(f"Metadata exceeds 16 MiB: {url}")
                        chunks.append(chunk)
                    redirects = [r.url for r in resp.history] + ([resp.url] if resp.history else [])
                    resp.close()
                    return b"".join(chunks), redirects

                # Stdlib fallback
                req = Request(url, headers=headers)
                with urlopen(req, timeout=self.timeout) as response:
                    data = response.read(MAX_METADATA_BYTES + 1)
                    if len(data) > MAX_METADATA_BYTES:
                        raise ValueError(f"Metadata exceeds 16 MiB: {url}")
                    final_url = response.geturl()
                    redirects = [url, final_url] if final_url and final_url != url else []
                    return data, redirects

            except ResourceNotFound:
                raise
            except ValueError:
                raise
            except HTTPError as error:
                if error.code in (404, 410):
                    raise ResourceNotFound(url) from error
                detail = error.read().decode("utf-8", errors="replace")[:300]
                is_transient = error.code in TRANSIENT_HTTP_CODES or (
                    error.code == 403 and error.headers.get("X-RateLimit-Remaining") == "0"
                )
                if is_transient and attempt < self.max_retries - 1:
                    self._sleep_before_retry(attempt, error.headers.get("Retry-After"))
                    last_error = TransientHttpError(f"HTTP {error.code} for {url}: {detail}")
                    continue
                if is_transient:
                    raise TransientHttpError(f"HTTP {error.code} for {url}: {detail}") from error
                raise RuntimeError(f"HTTP {error.code} for {url}: {detail}") from error
            except (URLError, TimeoutError, OSError) as error:
                last_error = error
                if attempt < self.max_retries - 1:
                    self._sleep_before_retry(attempt, None)
                    continue
                raise TransientHttpError(f"Network error for {url}: {error}") from error
            except Exception as error:
                if requests is not None and isinstance(error, requests.RequestException):
                    last_error = error
                    if attempt < self.max_retries - 1:
                        self._sleep_before_retry(attempt, None)
                        continue
                    raise TransientHttpError(f"Network error for {url}: {error}") from error
                raise

        raise TransientHttpError(f"Exhausted retries for {url}: {last_error}")

    @staticmethod
    def _sleep_before_retry(attempt: int, retry_after: Optional[str]) -> None:
        delay = (2 ** attempt) + random.uniform(0.1, 0.5)
        if retry_after and retry_after.isdigit():
            delay = max(delay, min(float(retry_after), 15.0))
        time.sleep(delay)

    def get_json(self, url: str, *, use_token: bool = False) -> tuple[Any, list[str]]:
        raw, redirects = self.get_bytes(url, use_token=use_token)
        return json.loads(raw.decode("utf-8")), redirects

    def get_text(self, url: str) -> str:
        raw, _ = self.get_bytes(url, accept="text/plain")
        return raw.decode("utf-8")


@dataclass
class ModReport:
    mod_id: str
    source: Path
    provider: str = "static"
    status: str = "ok"  # ok | cached | skipped | removed | warn | error
    releases_count: int = 0
    latest_version: str = ""
    icon_summary: str = "-"
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    note: str = ""


def require_text(data: dict[str, Any], key: str, source: Any) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{source}: {key} is required")
    return value.strip()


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
    return [item.strip() for item in value]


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


def normalize_summary(info: dict[str, Any], source: Any) -> str:
    summary = info.get("summary")
    if summary is None:
        text = " ".join(require_text(info, "description", source).split())
        return text if len(text) <= 240 else text[:237].rsplit(" ", 1)[0] + "…"
    if not isinstance(summary, str) or not summary.strip() or len(summary.strip()) > 240:
        raise ValueError(f"{source}: summary must contain 1 to 240 characters")
    return summary.strip()


def normalize_changelog(value: Any, source: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > 16000:
        raise ValueError(f"{source}: changelog must be text up to 16000 characters")
    return value.strip()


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


def normalize_architectures(value: Any, source: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, str) or item.strip() not in ALLOWED_ABIS for item in value):
        raise ValueError(f"{source}: architectures must contain valid ABI values ({', '.join(sorted(ALLOWED_ABIS))})")
    return list(dict.fromkeys(item.strip() for item in value))


def normalize_screenshots(value: Any, source: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 20:
        raise ValueError(f"{source}: screenshots must be a list of up to 20 HTTPS URLs")
    return [require_https(item, "screenshots", source) for item in value]


def normalize_links(value: Any, source: Any) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{source}: links must be an object")
    allowed = ("source_url", "issues_url", "discord_url", "donate_url", "wiki_url")
    result: dict[str, str] = {}
    for key, val in value.items():
        if key not in allowed:
            raise ValueError(f"{source}: unsupported links key '{key}'")
        if isinstance(val, str) and val.strip():
            result[key] = require_https(val.strip(), f"links.{key}", source)
    return result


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
        "architectures",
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
    # fallback mode: base takes precedence when populated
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
) -> None:
    """Attach strictly additive v2+ fields when present without changing legacy fields."""
    if releases:
        target["latest_version"] = releases[0]["version"]
        target["updated_at"] = releases[0]["published_at"]

    license_val = info.get("license") or registration.get("license")
    if isinstance(license_val, str) and license_val.strip():
        target["license"] = license_val.strip()

    screenshots = normalize_screenshots(info.get("screenshots", registration.get("screenshots")), source)
    if screenshots:
        target["screenshots"] = screenshots

    links = normalize_links(info.get("links", registration.get("links")), source)
    if links:
        target["links"] = links

    arches = normalize_architectures(info.get("architectures", registration.get("architectures")), source)
    if arches:
        target["architectures"] = arches

    deps = normalize_dependencies(info.get("dependencies", registration.get("dependencies")), source)
    if deps:
        target["dependencies"] = deps

    min_launcher = info.get("min_launcher_version") or registration.get("min_launcher_version")
    if isinstance(min_launcher, str) and min_launcher.strip():
        target["min_launcher_version"] = min_launcher.strip()

    if registration.get("deprecated") is True:
        target["deprecated"] = True
        reason = registration.get("deprecation_reason")
        if isinstance(reason, str) and reason.strip():
            target["deprecation_reason"] = reason.strip()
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
    if override_mode == "override":
        combined = {**m_rules, **r_rules}
    else:
        combined = {**r_rules, **m_rules}

    include = combined.get("include", ["*.levipack", "*.so", "*.zip"])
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


def load_static_mod(data: dict[str, Any], source: Path, hub_raw_base: str) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key in ("id", "name", "author", "description"):
        result[key] = require_text(data, key, source)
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

    normalized_releases: list[dict[str, Any]] = []
    for release in releases:
        if not isinstance(release, dict):
            raise ValueError(f"{source}: releases must contain objects")

        version = require_text(release, "version", source)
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
            normalized["source_url"] = require_https(release["source_url"].strip(), "source_url", source)
        if isinstance(release.get("prerelease"), bool):
            normalized["prerelease"] = release["prerelease"]
        rel_arches = normalize_architectures(release.get("architectures"), source)
        if rel_arches:
            normalized["architectures"] = rel_arches
        if isinstance(release.get("min_launcher_version"), str) and release["min_launcher_version"].strip():
            normalized["min_launcher_version"] = release["min_launcher_version"].strip()

        if download_type == "direct":
            name = direct_asset_name(download_url)
            if direct_extension(name) not in ALLOWED_DIRECT_EXTENSIONS:
                raise ValueError(f"{source}: direct downloads must end in .levipack, .zip, or .so")
            asset: dict[str, Any] = {"name": name, "download_url": download_url}
            if isinstance(release.get("label"), str) and release["label"].strip():
                asset["label"] = release["label"].strip()
            if isinstance(release.get("abi"), str) and release["abi"].strip() in ALLOWED_ABIS:
                asset["abi"] = release["abi"].strip()
            size = release.get("size")
            if not isinstance(size, bool) and isinstance(size, int) and size >= 0:
                asset["size"] = size
            digest = normalize_digest(release.get("sha256"))
            if digest:
                asset["sha256"] = digest
            normalized["assets"] = [asset]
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
) -> list[dict[str, Any]]:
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
        if not matches_any(name, include) or matches_any(name, exclude):
            continue

        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
            continue
        if not parsed.path.lower().startswith(expected_prefix):
            continue

        entry: dict[str, Any] = {"name": name, "download_url": url}
        if name in labels:
            entry["label"] = labels[name]
        if name in abis:
            entry["abi"] = abis[name]
        size = asset.get("size")
        if not isinstance(size, bool) and isinstance(size, int) and size >= 0:
            entry["size"] = size
        digest = normalize_digest(asset.get("digest"))
        if digest:
            entry["sha256"] = digest
        result.append(entry)

    return result


def _has_candidate_direct_asset(release: dict[str, Any]) -> bool:
    assets = release.get("assets")
    if not isinstance(assets, list):
        return False
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = asset.get("name")
        if isinstance(name, str) and direct_extension(name.strip()) in ALLOWED_DIRECT_EXTENSIONS:
            return True
    return False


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
) -> dict[str, Any]:
    if manifest:
        manifest_id = require_text(manifest, "id", source)
        if manifest_id != registration["id"]:
            raise ValueError(f"{source}: id must be {registration['id']}")

    override_mode, custom_info = extract_registration_overrides(registration)
    manifest_info = manifest.get("info") if manifest else {}
    if manifest and not isinstance(manifest_info, dict):
        raise ValueError(f"{source}: info is required")

    merged_info = merge_info_dicts(manifest_info or {}, custom_info, override_mode)

    name = require_text(merged_info, "name", source)
    author = require_text(merged_info, "author", source)
    description = require_text(merged_info, "description", source)

    result: dict[str, Any] = {
        "id": registration["id"],
        "name": name,
        "author": author,
        "description": description,
        "summary": normalize_summary(merged_info, source),
        "tags": normalize_tags(merged_info.get("tags", []), source),
    }

    default_homepage = f"https://github.com/{repository}" if repository else ""
    homepage_url = merged_info.get("homepage_url", default_homepage)
    if homepage_url:
        result["homepage_url"] = require_https(homepage_url, "homepage_url", source)
    elif is_url_provider:
        result["homepage_url"] = ""
    elif repository:
        result["homepage_url"] = ""

    # Icon resolution respects override_mode + local icon.* fallback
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
            resolved_icon = require_https(
                urljoin(metadata_url, manifest_icon_path.strip()),
                "icon",
                source,
            )
    elif isinstance(reg_icon_url, str) and reg_icon_url.strip():
        resolved_icon = require_https(reg_icon_url.strip(), "icon_url", source)
    elif local_icon is not None:
        resolved_icon = local_icon_url(registration["id"], local_icon, hub_raw_base)

    if resolved_icon:
        result["icon_url"] = resolved_icon

    # Carry manifest-level optional metadata for apply_optional_mod_metadata
    merged_extra = dict(merged_info)
    for k in ("architectures", "dependencies", "min_launcher_version"):
        if k not in merged_extra and k in manifest:
            merged_extra[k] = manifest[k]
    result["_extra_info"] = merged_extra
    return result


def _version_from_tag(tag: str, prefix: str) -> Optional[str]:
    if not tag.startswith(prefix):
        return None
    version = tag[len(prefix) :].strip()
    return version or None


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


def _load_remote_manifest(
    http: HttpClient,
    url: str,
    source_label: str,
    *,
    strict: bool,
) -> dict[str, Any]:
    data = json.loads(http.get_text(url))
    if not isinstance(data, dict):
        raise ValueError(f"{source_label}: manifest must be a JSON object")
    if data.get("schema_version") != 1:
        raise ValueError(f"{source_label}: unsupported schema_version")
    if strict:
        errs = validate_with_schema(data, "levimod.schema.json", source_label, require_jsonschema=False)
        if errs:
            raise ValueError(errs[0])
    return data


def _build_cached_release_index(previous_mod: Optional[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    if not isinstance(previous_mod, dict):
        return {}
    index: dict[tuple[str, str], dict[str, Any]] = {}
    for rel in previous_mod.get("releases", []) or []:
        if isinstance(rel, dict) and isinstance(rel.get("version"), str) and isinstance(rel.get("published_at"), str):
            index[(rel["version"], rel["published_at"])] = rel
    return index


def _assets_signature(assets: list[dict[str, Any]]) -> tuple[tuple[str, str], ...]:
    return tuple((a["name"], a["download_url"]) for a in assets)


def load_github_mod(
    registration: dict[str, Any],
    source: Path,
    http: HttpClient,
    previous_mod: Optional[dict[str, Any]],
    *,
    hub_raw_base: str,
    strict: bool,
    reuse_immutable: bool,
    warnings_out: list[str],
) -> tuple[dict[str, Any], bool]:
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
    if isinstance(max_releases, bool) or not isinstance(max_releases, int) or not 1 <= max_releases <= 100:
        raise ValueError(f"{source}: max_releases must be between 1 and 100")

    manifest_mode = registration.get("manifest_mode", "tag_then_fallback")
    if manifest_mode not in ("tag_then_fallback", "branch_only", "mod_json_only"):
        raise ValueError(f"{source}: manifest_mode must be tag_then_fallback, branch_only, or mod_json_only")

    override_mode, _ = extract_registration_overrides(registration)
    fallback_refs = _collect_fallback_refs(registration)
    if manifest_mode == "branch_only" and not fallback_refs:
        fallback_refs = ["main", "master"]

    releases_url = f"{GITHUB_API}/repos/{repository}/releases?per_page={max_releases}"
    try:
        releases, redirects = http.get_json(releases_url, use_token=True)
    except ResourceNotFound as err:
        # Verify whether the repository itself is missing/private
        try:
            repo_meta, _ = http.get_json(f"{GITHUB_API}/repos/{repository}", use_token=True)
            if isinstance(repo_meta, dict) and repo_meta.get("archived"):
                raise ValueError(f"Repository {repository} is archived") from err
            raise ValueError(f"GitHub releases endpoint returned 404 for {repository}") from err
        except ResourceNotFound as repo_err:
            raise ResourceNotFound(f"Repository {repository} does not exist or is private") from repo_err

    effective_repository = repository
    if redirects:
        try:
            repo_meta, _ = http.get_json(f"{GITHUB_API}/repos/{repository}", use_token=True)
            moved_repo = repo_meta.get("full_name") if isinstance(repo_meta, dict) else None
            if isinstance(moved_repo, str) and moved_repo.lower() != repository.lower():
                msg = f"Repository {repository} moved to {moved_repo}; update repository in mod.json"
                if strict:
                    raise RepositoryMovedError(msg)
                warnings_out.append(msg)
                effective_repository = moved_repo
        except RepositoryMovedError:
            raise
        except Exception:
            pass

    if not isinstance(releases, list):
        raise ValueError(f"{source}: GitHub releases response was invalid")
    if not releases:
        raise ValueError(f"{source}: repository {repository} has no published releases")

    # Pre-filter candidates cleanly before fetching any levimod.json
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
                shared_manifest = _load_remote_manifest(http, m_url, m_src, strict=strict)
                shared_ref = ref
                shared_source = m_src
                break
            except ResourceNotFound:
                continue
        if shared_manifest is None:
            raise ValueError(
                f"{source}: could not find {metadata_path} in fallback_refs {fallback_refs}"
            )
    elif manifest_mode == "mod_json_only":
        shared_manifest = {}

    cached_index = _build_cached_release_index(previous_mod) if reuse_immutable else {}
    catalog_releases: list[dict[str, Any]] = []
    catalog_mod: Optional[dict[str, Any]] = None
    used_cache = False

    def _process_candidate(idx: int, release: dict[str, Any], tag: str, expected_version: str):
        nonlocal used_cache
        published_at = (release.get("published_at") or release.get("created_at")).strip()

        if manifest_mode in ("branch_only", "mod_json_only"):
            manifest = shared_manifest or {}
            manifest_ref = shared_ref or tag
            manifest_source = shared_source
            manifest_version = expected_version
        else:
            # Reuse cached immutable older tag releases when assets match
            cached_rel = cached_index.get((expected_version, published_at))
            if idx > 0 and cached_rel is not None:
                preliminary_assets = collect_release_assets(
                    effective_repository, release, {}, registration, override_mode, source
                )
                cached_assets = cached_rel.get("assets") or []
                if (
                    len(cached_assets) == len(preliminary_assets)
                    and [(a.get("name"), a.get("download_url")) for a in cached_assets]
                    == [(a["name"], a["download_url"]) for a in preliminary_assets]
                ):
                    used_cache = True
                    return cached_rel, None, tag

            manifest_ref = tag
            manifest = None
            manifest_source = f"{effective_repository}@{tag}/{metadata_path}"
            try:
                manifest = _load_remote_manifest(
                    http, raw_url(effective_repository, tag, metadata_path), manifest_source, strict=strict
                )
            except ResourceNotFound:
                if idx == 0 and fallback_refs:
                    for ref in fallback_refs:
                        fb_src = f"{effective_repository}@{ref}/{metadata_path}"
                        try:
                            manifest = _load_remote_manifest(
                                http, raw_url(effective_repository, ref, metadata_path), fb_src, strict=strict
                            )
                            manifest_ref = ref
                            manifest_source = fb_src
                            break
                        except ResourceNotFound:
                            continue
                if manifest is None:
                    warnings_out.append(f"{effective_repository} {tag} has no {metadata_path}; skipping release")
                    return None, None, manifest_ref

            manifest_version = require_text(manifest, "version", manifest_source)
            if manifest_version != expected_version:
                warnings_out.append(
                    f"{manifest_source}: version {manifest_version} does not match tag {tag}; skipping release"
                )
                return None, None, manifest_ref

        mc_raw = manifest.get("minecraft_versions")
        if mc_raw is None or (override_mode == "override" and registration.get("minecraft_versions")):
            mc_raw = registration.get("minecraft_versions", mc_raw)
        elif not mc_raw:
            mc_raw = registration.get("minecraft_versions")
        minecraft_versions = normalize_minecraft_versions(mc_raw, manifest_source)

        assets = collect_release_assets(
            effective_repository, release, manifest, registration, override_mode, manifest_source
        )
        if not assets:
            warnings_out.append(f"{effective_repository} {tag} has no supported release assets; skipping release")
            return None, None, manifest_ref

        if manifest_mode in ("branch_only", "mod_json_only"):
            raw_changelog = release.get("body") or (manifest.get("changelog") if idx == 0 else "") or ""
        else:
            raw_changelog = manifest.get("changelog", release.get("body", ""))

        entry: dict[str, Any] = {
            "version": manifest_version,
            "minecraft_versions": minecraft_versions,
            "download_type": "direct",
            "assets": assets,
            "published_at": published_at,
            "changelog": normalize_changelog(raw_changelog, manifest_source),
            "source_url": require_https(
                release.get("html_url", f"https://github.com/{effective_repository}/releases"),
                "source_url",
                manifest_source,
            ),
        }
        if isinstance(release.get("prerelease"), bool):
            entry["prerelease"] = release["prerelease"]
        rel_arches = normalize_architectures(manifest.get("architectures"), manifest_source)
        if rel_arches:
            entry["architectures"] = rel_arches
        if isinstance(manifest.get("min_launcher_version"), str) and manifest["min_launcher_version"].strip():
            entry["min_launcher_version"] = manifest["min_launcher_version"].strip()

        return entry, (manifest, manifest_source, manifest_ref), manifest_ref

    # Fetch tag manifests concurrently inside the mod when in tag_then_fallback mode
    if manifest_mode == "tag_then_fallback" and len(candidates) > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(candidates))) as pool:
            futures = [
                pool.submit(_process_candidate, idx, rel, tag, ver)
                for idx, (rel, tag, ver) in enumerate(candidates)
            ]
            processed = [f.result() for f in futures]
    else:
        processed = [_process_candidate(idx, rel, tag, ver) for idx, (rel, tag, ver) in enumerate(candidates)]

    for entry, info_ctx, _ in processed:
        if entry is None:
            continue
        catalog_releases.append(entry)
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
            )

    if catalog_mod is None or not catalog_releases:
        raise ValueError(f"{source}: no valid GitHub releases were discovered")

    catalog_releases.sort(key=lambda rel: rel["published_at"], reverse=True)
    extra = catalog_mod.pop("_extra_info", {})
    catalog_mod["releases"] = catalog_releases
    apply_optional_mod_metadata(catalog_mod, extra, registration, source, catalog_releases)
    return catalog_mod, used_cache and len(catalog_releases) > 1


def _release_from_url_manifest(
    manifest: dict[str, Any],
    metadata_url: str,
) -> dict[str, Any]:
    version = require_text(manifest, "version", metadata_url)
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
        rel["source_url"] = require_https(manifest["source_url"].strip(), "source_url", metadata_url)
    discord_source = manifest.get("discord_source")
    if isinstance(discord_source, dict):
        keys = ("guild_id", "thread_id", "message_id")
        if all(str(discord_source.get(key, "")).isdecimal() for key in keys):
            rel["source_url"] = "https://discord.com/channels/" + "/".join(str(discord_source[key]) for key in keys)

    if isinstance(manifest.get("prerelease"), bool):
        rel["prerelease"] = manifest["prerelease"]
    arches = normalize_architectures(manifest.get("architectures"), metadata_url)
    if arches:
        rel["architectures"] = arches
    if isinstance(manifest.get("min_launcher_version"), str) and manifest["min_launcher_version"].strip():
        rel["min_launcher_version"] = manifest["min_launcher_version"].strip()

    if download_type == "direct":
        name = download.get("name")
        name = name.strip() if isinstance(name, str) and name.strip() else direct_asset_name(download_url)
        if direct_extension(name) not in ALLOWED_DIRECT_EXTENSIONS:
            raise ValueError(f"{metadata_url}: direct download name must end in .levipack, .zip, or .so")
        asset: dict[str, Any] = {"name": name, "download_url": download_url}
        if isinstance(download.get("label"), str) and download["label"].strip():
            asset["label"] = download["label"].strip()
        if isinstance(download.get("abi"), str) and download["abi"].strip() in ALLOWED_ABIS:
            asset["abi"] = download["abi"].strip()
        size = download.get("size")
        if not isinstance(size, bool) and isinstance(size, int) and size >= 0:
            asset["size"] = size
        digest = normalize_digest(download.get("sha256"))
        if digest:
            asset["sha256"] = digest
        rel["assets"] = [asset]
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
) -> dict[str, Any]:
    metadata_url = require_https(require_text(registration, "metadata_url", source), "metadata_url", source)
    max_releases = registration.get("max_releases", 20)
    if isinstance(max_releases, bool) or not isinstance(max_releases, int) or not 1 <= max_releases <= 100:
        raise ValueError(f"{source}: max_releases must be between 1 and 100")

    history = registration.get("metadata_urls", [])
    if not isinstance(history, list) or len(history) > 100 or any(not isinstance(u, str) for u in history):
        raise ValueError(f"{source}: metadata_urls must be a list of up to 100 HTTPS URLs")
    history = list(dict.fromkeys(require_https(u, "metadata_urls", source) for u in history))

    manifest = _load_remote_manifest(http, metadata_url, metadata_url, strict=strict)
    catalog_mod = build_mod_info_from_sources(
        registration,
        manifest,
        metadata_url,
        source,
        metadata_url=metadata_url,
        hub_raw_base=hub_raw_base,
        is_url_provider=True,
    )

    releases: list[dict[str, Any]] = []
    seen_versions: set[str] = set()

    inline_releases = manifest.get("releases")
    if isinstance(inline_releases, list) and inline_releases:
        for item in inline_releases:
            rel = _release_from_url_manifest(item, metadata_url)
            if rel["version"] not in seen_versions:
                releases.append(rel)
                seen_versions.add(rel["version"])
    else:
        current_rel = _release_from_url_manifest(manifest, metadata_url)
        releases.append(current_rel)
        seen_versions.add(current_rel["version"])

    # Fetch historical immutable snapshots concurrently
    hist_urls = [u for u in history if u != metadata_url][: max(0, max_releases - len(releases))]
    if hist_urls:
        def _fetch_hist(u: str):
            m = _load_remote_manifest(http, u, u, strict=strict)
            return u, _release_from_url_manifest(m, u)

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
                releases.append(rel)
                seen_versions.add(rel.get("version"))

    releases.sort(key=lambda rel: str(rel.get("published_at", "")), reverse=True)
    trimmed = releases[:max_releases]
    extra = catalog_mod.pop("_extra_info", {})
    catalog_mod["releases"] = trimmed
    apply_optional_mod_metadata(catalog_mod, extra, registration, source, trimmed)
    return catalog_mod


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


def _validate_mod_icon(
    mod: dict[str, Any],
    source: Path,
    report: ModReport,
    *,
    require_clamav: bool,
    require_all_decoders: bool,
) -> None:
    local_icon = find_local_icon(source.parent)
    icon_res: Optional[IconValidationResult] = None
    if local_icon is not None:
        icon_res = validate_icon_file(
            local_icon,
            run_clamav=True,
            require_clamav=require_clamav,
            require_all_decoders=require_all_decoders,
        )
    elif isinstance(mod.get("icon_url"), str) and mod["icon_url"]:
        icon_res = validate_icon_url(
            mod["icon_url"],
            run_clamav=True,
            require_clamav=require_clamav,
            require_all_decoders=require_all_decoders,
        )

    if icon_res is None:
        report.icon_summary = "none"
        return

    dims = f"{icon_res.width}x{icon_res.height}" if icon_res.width and icon_res.height else "?"
    fmt = icon_res.detected_format or "?"
    report.icon_summary = f"{fmt} {dims} ({icon_res.clamav_status})"
    report.warnings.extend(icon_res.warnings)
    report.errors.extend(icon_res.errors)
    if not icon_res.ok:
        report.status = "error"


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
    mods_map = {
        mod.get("id"): mod
        for mod in data["mods"]
        if isinstance(mod, dict) and isinstance(mod.get("id"), str)
    }
    return mods_map, data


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
        paths = parts[1:]
        for rel_path in paths:
            norm = rel_path.replace("\\", "/")
            if (
                norm.startswith("scripts/")
                or norm.startswith("schemas/")
                or norm.startswith(".github/workflows/")
            ):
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
    strict: bool,
    reuse_immutable: bool,
    validate_icons: bool,
    require_clamav: bool,
    require_all_decoders: bool,
) -> tuple[Optional[dict[str, Any]], ModReport]:
    mod_id = source.parent.name
    report = ModReport(mod_id=mod_id, source=source)

    schema_errors, schema_warnings = validate_mod_registration_file(source)
    report.warnings.extend(schema_warnings)
    if schema_errors:
        report.status = "error"
        report.errors.extend(schema_errors)
        return None, report

    data = json.loads(source.read_text(encoding="utf-8"))
    if data.get("enabled", True) is False:
        report.status = "skipped"
        report.note = "disabled"
        return None, report

    provider = str(data.get("provider", "static")).strip().lower()
    report.provider = provider
    previous = previous_mods.get(mod_id)

    try:
        if provider == "static":
            mod = load_static_mod(data, source, hub_raw_base)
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
                warnings_out=report.warnings,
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
            )
            report.status = "ok"
        else:
            raise ValueError(f"{source}: provider must be static, github, or url")
    except Exception as error:
        if previous is not None and not strict:
            report.status = "warn"
            report.warnings.append(f"{error}; kept previous published entry")
            mod = dict(previous)
        else:
            report.status = "error"
            report.errors.append(str(error))
            return None, report

    mod = _apply_legacy_names(mod, previous_mods)
    report.releases_count = len(mod.get("releases", []))
    if mod.get("releases"):
        report.latest_version = str(mod["releases"][0].get("version", ""))

    if validate_icons:
        _validate_mod_icon(
            mod,
            source,
            report,
            require_clamav=require_clamav,
            require_all_decoders=require_all_decoders,
        )
        if report.errors:
            return None, report

    if report.warnings and report.status == "ok":
        report.status = "warn"
    return mod, report


def semantic_catalog_digest(mods: list[dict[str, Any]]) -> str:
    payload = json.dumps({"schema_version": 2, "mods": mods}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def emit_github_annotations(reports: list[ModReport]) -> None:
    for rep in reports:
        rel_file = rep.source.relative_to(ROOT).as_posix() if rep.source.is_relative_to(ROOT) else str(rep.source)
        for warn in rep.warnings:
            print(f"::warning file={rel_file}::{warn}")
        for err in rep.errors:
            print(f"::error file={rel_file}::{err}")


def render_markdown_summary(
    reports: list[ModReport],
    *,
    catalog_size_bytes: Optional[int],
    changed: Optional[bool],
    mode_label: str,
) -> str:
    counts = {s: 0 for s in ("ok", "cached", "skipped", "removed", "warn", "error")}
    for rep in reports:
        counts[rep.status] = counts.get(rep.status, 0) + 1

    lines = [
        f"## LeviModHub {mode_label}",
        "",
        (
            f"- **Mods checked**: {len(reports)} | **OK**: {counts['ok']} | "
            f"**Cached**: {counts['cached']} | **Skipped**: {counts['skipped']} | "
            f"**Removed**: {counts['removed']} | **Warnings**: {counts['warn']} | **Errors**: {counts['error']}"
        ),
    ]
    if catalog_size_bytes is not None:
        lines.append(f"- **Minified catalog size**: {catalog_size_bytes:,} bytes")
    if changed is not None:
        lines.append(f"- **Catalog changed**: {'yes' if changed else 'no (deploy skipped)'}")

    lines.extend([
        "",
        "| Mod | Provider | Status | Latest | Releases | Icon | Notes |",
        "| --- | --- | --- | --- | ---: | --- | --- |",
    ])
    for rep in reports:
        detail = "; ".join(rep.errors or rep.warnings or ([rep.note] if rep.note else [])) or "-"
        detail = detail.replace("|", "\\|").replace("\n", " ")
        if len(detail) > 140:
            detail = detail[:137] + "…"
        lines.append(
            f"| `{rep.mod_id}` | {rep.provider} | {rep.status.upper()} | "
            f"{rep.latest_version or '-'} | {rep.releases_count} | {rep.icon_summary} | {detail} |"
        )
    return "\n".join(lines) + "\n"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build and validate the LeviModHub catalog.")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    parser.add_argument("--pretty", action="store_true", help="Write indented catalog.json instead of minified JSON.")
    parser.add_argument("--strict", action="store_true", help="Fail instead of falling back to previous catalog entries.")
    parser.add_argument("--check-only", action="store_true", help="Validate mods without writing dist/catalog.json.")
    parser.add_argument("--changed-base", default="", help="Only build/validate mods changed relative to git ref.")
    parser.add_argument("--only-changed-mods", action="store_true", help="With --changed-base, never expand to all mods when scripts/schemas change.")
    parser.add_argument("--mods", default="", help="Comma-separated list of mod IDs to process.")
    parser.add_argument("--no-reuse", action="store_true", help="Do not reuse immutable releases from previous catalog.")
    parser.add_argument("--no-fallback", action="store_true", help="Skip fetching CATALOG_FALLBACK_URL.")
    parser.add_argument("--validate-icons", action="store_true", help="Validate local and remote mod icons.")
    parser.add_argument("--require-clamav", action="store_true", help="Fail if clamscan is unavailable during icon checks.")
    parser.add_argument("--require-all-decoders", action="store_true", help="Fail if Pillow or pillow-jxl-plugin is missing.")
    parser.add_argument("--workers", type=int, default=8, help="Concurrent mod fetch workers.")
    parser.add_argument("--summary-file", type=Path, default=None, help="Path for Markdown summary (defaults to GITHUB_STEP_SUMMARY).")
    parser.add_argument("--github-annotations", action="store_true", help="Emit GitHub ::warning:: and ::error:: lines.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    github_token = os.environ.get("GITHUB_TOKEN", "").strip()
    fallback_url = "" if args.no_fallback else os.environ.get("CATALOG_FALLBACK_URL", "").strip()
    hub_raw_base = _default_hub_raw_base()

    http = HttpClient(github_token=github_token)
    try:
        previous_mods, previous_catalog = load_previous_catalog(http, fallback_url)

        all_sources = sorted(MODS_ROOT.glob("*/mod.json"))
        selected_sources = all_sources
        extra_reports: list[ModReport] = []

        if args.mods:
            wanted = {m.strip() for m in args.mods.split(",") if m.strip()}
            selected_sources = [s for s in all_sources if s.parent.name in wanted]
        elif args.changed_base:
            full_rebuild, changed_ids, removed_ids = detect_changed_mods(args.changed_base)
            for rid in sorted(removed_ids):
                extra_reports.append(
                    ModReport(
                        mod_id=rid,
                        source=MODS_ROOT / rid / "mod.json",
                        provider="-",
                        status="removed",
                        note="deleted in PR",
                    )
                )
            if not full_rebuild or args.only_changed_mods:
                selected_sources = [s for s in all_sources if s.parent.name in changed_ids]
                for s in all_sources:
                    if s.parent.name not in changed_ids:
                        extra_reports.append(
                            ModReport(
                                mod_id=s.parent.name,
                                source=s,
                                provider="-",
                                status="skipped",
                                note="unchanged in PR",
                            )
                        )

        mods: list[dict[str, Any]] = []
        reports: list[ModReport] = list(extra_reports)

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
                        strict=args.strict,
                        reuse_immutable=not args.no_reuse,
                        validate_icons=args.validate_icons,
                        require_clamav=args.require_clamav,
                        require_all_decoders=args.require_all_decoders,
                    ): source
                    for source in selected_sources
                }
                for future in concurrent.futures.as_completed(future_map):
                    mod, rep = future.result()
                    reports.append(rep)
                    if mod is not None:
                        mods.append(mod)

        reports.sort(key=lambda r: r.mod_id)
        errors = [r for r in reports if r.status == "error"]

        if args.github_annotations or os.environ.get("GITHUB_ACTIONS") == "true":
            emit_github_annotations(reports)

        catalog_size: Optional[int] = None
        changed: Optional[bool] = None

        if not errors and not args.check_only:
            ids = [mod["id"] for mod in mods]
            if len(ids) != len(set(ids)):
                raise ValueError("Duplicate mod id")

            mods.sort(key=lambda mod: mod["name"].casefold())
            new_digest = semantic_catalog_digest(mods)
            if previous_catalog and isinstance(previous_catalog.get("mods"), list):
                prev_digest = semantic_catalog_digest(previous_catalog["mods"])
                changed = new_digest != prev_digest
            else:
                changed = True

            generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            catalog_payload = {
                "schema_version": 2,
                "generated_at": generated_at,
                "mods": mods,
            }
            if args.pretty:
                serialized = json.dumps(catalog_payload, indent=2, ensure_ascii=False) + "\n"
            else:
                serialized = json.dumps(catalog_payload, separators=(",", ":"), ensure_ascii=False)

            args.output_dir.mkdir(parents=True, exist_ok=True)
            out_path = args.output_dir / "catalog.json"
            out_path.write_text(serialized, encoding="utf-8")
            catalog_size = out_path.stat().st_size

            meta = {
                "schema_version": 2,
                "generated_at": generated_at,
                "mod_count": len(mods),
                "sha256": new_digest,
                "changed": changed,
                "size_bytes": catalog_size,
            }
            (args.output_dir / "meta.json").write_text(
                json.dumps(meta, indent=2) + "\n",
                encoding="utf-8",
            )

        summary_md = render_markdown_summary(
            reports,
            catalog_size_bytes=catalog_size,
            changed=changed,
            mode_label="PR Validation" if args.check_only else "Catalog Build",
        )
        print(summary_md)

        summary_target = args.summary_file
        if summary_target is None and os.environ.get("GITHUB_STEP_SUMMARY"):
            summary_target = Path(os.environ["GITHUB_STEP_SUMMARY"])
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

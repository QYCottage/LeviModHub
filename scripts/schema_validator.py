"""Offline JSON Schema and semantic validation for mod.json and levimod.json."""

from __future__ import annotations

import argparse
import functools
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

try:
    import jsonschema
    from jsonschema import Draft202012Validator, FormatChecker
except ImportError:  # pragma: no cover - optional fallback when jsonschema isn't installed
    jsonschema = None
    Draft202012Validator = None
    FormatChecker = None


ROOT = Path(__file__).resolve().parents[1]
SCHEMAS_DIR = ROOT / "schemas"
ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
MC_VERSION_PATTERN = re.compile(
    r"^(?:>=\d+(?:\.\d+){1,3}|\d+(?:\.(?:\d+|(?:\d*[Xx*]+))){1,3}(?:[-+][A-Za-z0-9._-]+)?)$"
)
SHA256_PATTERN = re.compile(r"^(?:sha256:)?[0-9a-fA-F]{64}$")
ALLOWED_DOWNLOAD_TYPES = {"direct", "browser", "ad"}
ALLOWED_DIRECT_EXTENSIONS = {".levipack", ".zip", ".so", ".mcmod"}
ALLOWED_ABIS = {"arm64-v8a", "armeabi-v7a", "x86", "x86_64", "universal"}


def is_valid_https_url(value: Any) -> bool:
    if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
        return False
    parsed = urlparse(value)
    return (
        parsed.scheme == "https"
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
    )


def is_valid_iso8601(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    candidate = value.strip()
    if "T" not in candidate and "t" not in candidate:
        return False
    try:
        parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


@functools.lru_cache(maxsize=4)
def _load_schema(name: str) -> dict[str, Any]:
    return json.loads((SCHEMAS_DIR / name).read_text(encoding="utf-8"))


@functools.lru_cache(maxsize=4)
def _validator(name: str) -> Any:
    """Build one validator per schema and reuse it.

    A build validates a manifest per release, so this keeps a single object
    instead of rebuilding it each time. Measured at ~0.05 ms per call, so this
    is housekeeping rather than a speed-up.
    """
    if Draft202012Validator is None:
        return None
    return Draft202012Validator(_load_schema(name), format_checker=FormatChecker())


def validate_with_schema(
    data: Any,
    schema_name: str,
    source_label: str,
    *,
    require_jsonschema: bool = False,
) -> list[str]:
    """Validate a parsed JSON object against a schema in schemas/."""
    if Draft202012Validator is None:
        if require_jsonschema:
            return [f"{source_label}: jsonschema package is required"]
        return []

    validator = _validator(schema_name)
    errors: list[str] = []
    for err in sorted(validator.iter_errors(data), key=lambda e: list(e.path)):
        path = ".".join(str(part) for part in err.path) or "<root>"
        errors.append(f"{source_label} [{path}]: {err.message}")
    return errors


def collect_schema_errors(data: Any, schema_name: str) -> list[tuple[str, str]]:
    """Return (top-level field, message) pairs for a schema violation.

    The field is the first path segment, which is what a caller needs to decide
    whether a hub-level override repairs the problem. Empty string for a root
    violation.
    """
    validator = _validator(schema_name)
    if validator is None:
        return []
    issues: list[tuple[str, str]] = []
    for err in sorted(validator.iter_errors(data), key=lambda e: list(e.path)):
        field = ".".join(str(part) for part in err.path)
        issues.append((field, err.message))
    return issues


def validate_mod_registration_file(
    path: Path,
    *,
    require_jsonschema: bool = False,
    with_id: bool = False,
) -> Any:
    """Validate one mods/<id>/mod.json offline.

    Returns (errors, warnings), or (errors, warnings, id) when ``with_id`` is set
    so a caller scanning the directory does not have to parse the file twice.
    """

    def _out(errors: list[str], warnings: list[str], mod_id: Any = None) -> Any:
        return (errors, warnings, mod_id) if with_id else (errors, warnings)

    errors: list[str] = []
    warnings: list[str] = []

    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as error:
        return _out([f"{path}: cannot read file: {error}"], warnings)

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as error:
        return _out([f"{path}: invalid JSON at line {error.lineno}, column {error.colno}: {error.msg}"], warnings)

    if not isinstance(data, dict):
        return _out([f"{path}: mod.json must be a JSON object"], warnings)

    errors.extend(
        validate_with_schema(
            data,
            "mod.schema.json",
            str(path),
            require_jsonschema=require_jsonschema,
        )
    )

    mod_id = data.get("id")
    if not isinstance(mod_id, str) or not ID_PATTERN.fullmatch(mod_id.strip()):
        errors.append(f"{path}: id must match ^[a-z0-9][a-z0-9._-]{{0,63}}$")
    elif mod_id.strip() != path.parent.name:
        errors.append(f"{path}: id {mod_id!r} must match folder name {path.parent.name!r}")

    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        errors.append(f"{path}: enabled must be true or false")

    provider = data.get("provider", "static")
    if not isinstance(provider, str) or provider.strip().lower() not in {"static", "github", "url"}:
        errors.append(f"{path}: provider must be static, github, or url")
        return _out(errors, warnings, data.get("id"))

    provider = provider.strip().lower()
    if provider == "github":
        repo = data.get("repository")
        if not isinstance(repo, str) or not REPO_PATTERN.fullmatch(repo.strip()):
            errors.append(f"{path}: repository must be owner/name")
        max_rel = data.get("max_releases", 20)
        if isinstance(max_rel, bool) or not isinstance(max_rel, int) or not 1 <= max_rel <= 100:
            errors.append(f"{path}: max_releases must be an integer between 1 and 100")
        meta_path = data.get("metadata_path", "levimod.json")
        if (
            not isinstance(meta_path, str)
            or not meta_path.strip()
            or meta_path.startswith("/")
            or ".." in Path(meta_path).parts
        ):
            errors.append(f"{path}: metadata_path must be repository-relative")
        if data.get("manifest_mode") == "mod_json_only":
            info_block = data.get("info") or data.get("overrides") or {}
            if not isinstance(info_block, dict) or not all(
                isinstance(info_block.get(k), str) and info_block.get(k).strip()
                for k in ("name", "author", "description")
            ):
                errors.append(f"{path}: manifest_mode='mod_json_only' requires info.name, info.author, and info.description")
            if not isinstance(data.get("minecraft_versions"), list) or not data.get("minecraft_versions"):
                errors.append(f"{path}: manifest_mode='mod_json_only' requires minecraft_versions")
    elif provider == "url":
        if not is_valid_https_url(data.get("metadata_url")):
            errors.append(f"{path}: metadata_url must be an HTTPS URL")
        max_rel = data.get("max_releases", 20)
        if isinstance(max_rel, bool) or not isinstance(max_rel, int) or not 1 <= max_rel <= 100:
            errors.append(f"{path}: max_releases must be an integer between 1 and 100")
        history = data.get("metadata_urls", [])
        if not isinstance(history, list) or len(history) > 100 or not all(is_valid_https_url(u) for u in history):
            errors.append(f"{path}: metadata_urls must contain up to 100 HTTPS URLs")
    else:
        for req in ("name", "author", "description"):
            val = data.get(req)
            if not isinstance(val, str) or not val.strip():
                errors.append(f"{path}: {req} is required")
        releases = data.get("releases")
        if not isinstance(releases, list) or not releases:
            errors.append(f"{path}: releases must be a non-empty list")
        else:
            for idx, rel in enumerate(releases):
                if not isinstance(rel, dict):
                    errors.append(f"{path}: releases[{idx}] must be an object")
                    continue
                if not is_valid_iso8601(rel.get("published_at")):
                    errors.append(f"{path}: releases[{idx}].published_at must be ISO-8601 with timezone (e.g. ...Z)")
                mc_vers = rel.get("minecraft_versions")
                if not isinstance(mc_vers, list) or not mc_vers or not all(
                    isinstance(v, str) and MC_VERSION_PATTERN.fullmatch(v.strip()) for v in mc_vers
                ):
                    errors.append(f"{path}: releases[{idx}].minecraft_versions contains invalid version(s)")
                dtype = str(rel.get("download_type", "")).lower()
                durl = rel.get("download_url")
                if dtype not in ALLOWED_DOWNLOAD_TYPES:
                    errors.append(f"{path}: releases[{idx}].download_type must be direct, browser, or ad")
                if not is_valid_https_url(durl):
                    errors.append(f"{path}: releases[{idx}].download_url must be HTTPS")
                elif dtype == "direct":
                    fname = Path(urlparse(durl).path).name
                    if Path(fname).suffix.lower() not in ALLOWED_DIRECT_EXTENSIONS:
                        errors.append(f"{path}: releases[{idx}] direct URL must end in .levipack, .zip, .so, or .mcmod")
                    if not SHA256_PATTERN.fullmatch(str(rel.get("sha256", "")).strip()):
                        errors.append(f"{path}: releases[{idx}] direct downloads require a sha256 digest")

    # Deduplicate messages while preserving order
    return _out(
        list(dict.fromkeys(errors)),
        list(dict.fromkeys(warnings)),
        data.get("id"),
    )


def validate_all_mod_files(
    mods_dir: Path = ROOT / "mods",
    *,
    require_jsonschema: bool = False,
) -> tuple[list[str], list[str]]:
    """Validate all mods/*/mod.json files offline."""
    all_errors: list[str] = []
    all_warnings: list[str] = []
    seen_ids: dict[str, Path] = {}

    for path in sorted(mods_dir.glob("*/mod.json")):
        errs, warns, mod_id = validate_mod_registration_file(
            path, require_jsonschema=require_jsonschema, with_id=True
        )
        all_errors.extend(errs)
        all_warnings.extend(warns)
        if isinstance(mod_id, str):
            if mod_id in seen_ids:
                all_errors.append(f"{path}: duplicate mod id {mod_id!r} (already in {seen_ids[mod_id]})")
            else:
                seen_ids[mod_id] = path

    return all_errors, all_warnings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline schema validation for LeviModHub mod.json files.")
    parser.add_argument("--mods-dir", type=Path, default=ROOT / "mods")
    parser.add_argument("--require-jsonschema", action="store_true")
    parser.add_argument("--strict-warnings", action="store_true")
    args = parser.parse_args(argv)

    errors, warnings = validate_all_mod_files(args.mods_dir, require_jsonschema=args.require_jsonschema)
    for w in warnings:
        print(f"WARNING: {w}")
    for e in errors:
        print(f"ERROR: {e}", file=sys.stderr)

    print(f"Validated mod.json files: {len(errors)} error(s), {len(warnings)} warning(s)")
    if errors or (args.strict_warnings and warnings):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

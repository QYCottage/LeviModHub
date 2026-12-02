# Hub Behavior, Fallbacks & Error Handling

This page explains how `scripts/build_catalog.py` discovers mods, handles errors and retries, caches immutable data, and keeps `catalog.json` available even when individual upstream hosts fail.

## 1. Build pipeline overview

For each `mods/<id>/mod.json` file:

1. **Offline schema validation** runs first (`scripts/schema_validator.py`).
2. Disabled registrations (`"enabled": false`) are marked `SKIPPED` and omitted from `dist/catalog.json`.
3. Enabled mods are processed concurrently across a thread pool (`--workers`, default `8`) using per-host semaphores:
   - `api.github.com`: up to `4` concurrent requests
   - `raw.githubusercontent.com`: up to `8` concurrent requests
   - Other HTTPS hosts: up to `8` concurrent requests
4. Each mod has a **45-second per-mod deadline** (`PER_MOD_DEADLINE_SECONDS`) so one slow host cannot stall the entire catalog build.
5. When all mods finish cleanly (or permanent failures are skipped under `--keep-going`), `dist/catalog.json` is written in minified JSON (`schema_version: 2`).

## 2. Retries and rate-limit handling

`HttpClient` retries **only transient failures** up to `3` attempts (`0.5 * 2^attempt + jitter`, capped at `8s`, or `15s` when guided by headers):

- **Retried**: network timeouts, `URLError`, `OSError`, HTTP `408`, `429`, `500`, `502`, `503`, `504`, and `403` when `X-RateLimit-Remaining: 0`.
- **Header-aware backoff**: respects `Retry-After` (seconds or HTTP-date) and `X-RateLimit-Reset`.
- **Never retried**: `404`/`410` (`ResourceNotFound`) and other `4xx` errors fail immediately so missing tag manifests do not waste API quota.

## 3. Exception catches and fallback behavior

LeviModHub separates **PR checks** (`--strict`) from **scheduled/push catalog publishes** (`--keep-going`, `not strict`):

| Failure type | PR check (`--strict`) | Publish build (`--keep-going`) |
| --- | --- | --- |
| Local `mod.json` schema/JSON error | `ERROR` (fails build) | `ERROR` (fails build) |
| GitHub repository `404` / deleted / private (`RepositoryNotFoundError`) | `ERROR` | `UNAVAILABLE` (excluded from catalog; never frozen) |
| GitHub repository moved (`RepositoryMovedError`) | `ERROR` | `UNAVAILABLE` (or warns & follows redirect in non-strict without `--keep-going`) |
| Missing `sha256` on `direct` download (`PolicyValidationError`) | `ERROR` | `UNAVAILABLE` (must not freeze unverified downloads) |
| Transient HTTP / rate-limit / timeout (`TransientHttpError`) | `ERROR` | `FROZEN` (reuses `previous_mods[id]` if present; otherwise `UNAVAILABLE`) |
| Upstream manifest / release error on a still-existing repo | `ERROR` | `FROZEN` (reuses `previous_mods[id]` if present; otherwise `UNAVAILABLE`) |

### Release-level skipping inside `github` mods

- Releases marked `draft: true`, unwanted `prerelease: true`, missing timestamps, missing matching `tag_prefix`, or missing `.levipack` / `.zip` / `.so` / `.mcmod` assets are **skipped before fetching `levimod.json`**.
- In `tag_then_fallback` mode:
  - Missing `levimod.json` at a tag tries `fallback_refs` / `bootstrap_ref` on the **newest candidate release (`idx == 0`)** only; older tags without manifests are skipped with a warning.
  - Releases whose `manifest.version` does not match the tag (after stripping `tag_prefix`) are skipped with a warning so older valid releases can still publish.
- In `branch_only` mode:
  - `levimod.json` is fetched once from `fallback_refs` / `bootstrap_ref` (default `["main", "master"]`) and applied across all matching GitHub releases, using each GitHub release's own release notes as changelog.

## 4. Caching and reuse

- **Immutable release reuse**: For older releases (`idx > 0`), if `previous_mods[id]` already contains `(version, published_at)` with identical asset names and download URLs, `build_catalog.py` reuses that release directly (`CACHED`) without re-fetching `levimod.json` (`--no-reuse` disables this).
- **Same-image icon reuse**:
  - `IconNormCache` hashes raw icon bytes (`SHA-256`) so identical icons shared across multiple mods are decoded and WebP-encoded only once per build.
  - Across builds, identical normalized icons yield the same deterministic `icon_sha256`, keeping `semantic_catalog_digest` unchanged and marking the icon `(reused)` in the build summary.
- **No-op deploy skipping**: `catalog.yml` compares the semantic `mods` digest against the live catalog (ignoring `generated_at`). If nothing changed, `configure-pages`, `upload-pages-artifact`, and `deploy` are skipped.

## 5. Catalog-only dead-link sweep (`--sweep-links`)

During publish builds, `sweep_dead_links` verifies download URLs via `HEAD` (falling back to `Range: bytes=0-0` `GET` on `405`):

- **Scope**: Checks the newest release of every mod on every run, plus up to `50` oldest-verified URLs (`SWEEP_OLD_SLICE_LIMIT = 50`) tracked in `dist/verified.json`.
- **404 / 410**: Drops the dead asset; if a release has no remaining assets, drops the release (updating `latest_version` and `updated_at` to the next surviving release); if no releases remain, marks the mod `UNAVAILABLE` and omits it from `dist/catalog.json`.
- **Transient errors (`403`, `429`, `5xx`, timeouts)**: Fails open and keeps the release.
- **Source safety**: `mods/*/mod.json` is never edited by the builder.

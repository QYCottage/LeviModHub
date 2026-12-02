# Hub Behavior, Fallbacks & Error Handling

How `scripts/build_catalog.py` discovers mods, handles errors, caches assets, and keeps `catalog.json` online.

## 1. Build pipeline

1. **Schema check** (`scripts/schema_validator.py`) validates every `mods/<id>/mod.json` offline.
2. Disabled mods (`"enabled": false`) are `SKIPPED` and excluded.
3. Enabled mods run concurrently (up to `4` per `api.github.com`, `8` per `raw.githubusercontent.com` / other hosts) with a **45s per-mod deadline**.
4. Validated outputs write atomically into `dist/` (minified `catalog.json`, `meta.json`, `verified.json`, and `icons/`).

## 2. Severity policy (`severity(kind, strict)`)

One rule applies everywhere: **daily publish warns/freezes and keeps going; PR (`--strict`) fails.**

| Situation | Daily publish | PR (`--strict`) |
| --- | --- | --- |
| `sha256` missing on `direct` URL (reachable) | Stream, hash once, `WARN` | Hash or `ERROR` |
| `sha256` missing on `direct` URL (unreachable) | `WARN`, publish anyway | `ERROR` |
| Bad manifest / value on active repo | `FROZEN` (reuse last good entry if present), else `UNAVAILABLE` | `ERROR` |
| Invalid upstream manifest field, replaced by `mod.json` | `NOTE`, value from `mod.json` | `NOTE`, value from `mod.json` |
| Invalid upstream manifest field, not replaced | `WARN`, field kept as-is | `ERROR` |
| Repo deleted / private (`404`) | `UNAVAILABLE` (never frozen) | `ERROR` |
| Network / timeout / `5xx` / `429` | `FROZEN` (reuse last good entry if present) | `ERROR` |
| Repo redirected (`301`) | `WARN` and follow new name | `ERROR` |
| Icon cosmetic (input size, >512px, non-square, JPEG, ext mismatch) | Resize + `NOTE` | `NOTE` |
| Icon structural (SVG, polyglot, bomb, animated, >256 KB out) | `WARN` and keep upstream URL | `ERROR` |
| Dead download URL (`404`/`410`) | Pruned from catalog | Pruned / `ERROR` |

## 3. Retries, caching & dead-link sweep

- **Retries**: `HttpClient` retries `URLError`, `TimeoutError`, `408`, `429`, `5xx`, and `403` rate-limits (`3` attempts, `0.5 * 2^attempt + jitter`, honoring `Retry-After` and `X-RateLimit-Reset`). Never retries `404`/`410`.
- **Release cache**: only in `tag_then_fallback`, where the manifest is read per tag and is therefore immutable. Older releases (`idx > 0`) reuse an entry from the live catalog (`CACHED`) when the full asset record matches. `branch_only` and `mod_json_only` never reuse: one shared manifest supplies `minecraft_versions` for every release, so a cached entry would keep the previous compatibility list, and those modes need no per-release fetch anyway.
- **Digest reuse**: `_previous_sha256_by_url` carries a computed `sha256` forward, so an asset is hashed at most once regardless of mode.
- **Icon cache**: `IconNormCache` deduplicates encoding by `(raw_sha256, icon_normalize)` across mods in a build.
- **Digest fallback**: when neither `asset.digest` nor the previous catalog supplies one, the newest `HASH_NEWEST_RELEASES` (`3`) releases of a mod are streamed through `compute_sha256`. `--check-only` skips this; a PR does not download binaries.
- **Dead-link sweep (`--sweep-links`)**: `HEAD`-checks the newest release of every mod plus `SWEEP_OLD_SLICE_LIMIT` (`50`) rotating older URLs (`dist/verified.json`). Older links are therefore verified on a rotation rather than every run. `404`/`410` drops the asset/release from `catalog.json` (failing open on `403`/`429`/`5xx`/timeouts and never touching `mods/*/mod.json`).

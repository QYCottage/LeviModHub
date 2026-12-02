# Hub Behavior, Fallbacks & Error Handling

How `scripts/build_catalog.py` decides what to publish, what to skip and what to carry over, and what it tells you when it does. Read [Reading a build report](#2-reading-a-build-report) first if you are looking at a red or yellow run.

## 1. Build pipeline

1. **Schema check** (`scripts/schema_validator.py`) validates every `mods/<id>/mod.json` offline.
2. Disabled mods (`"enabled": false`) are `SKIPPED` and excluded.
3. Enabled mods run concurrently (up to `4` per `api.github.com`, `8` per `raw.githubusercontent.com` / other hosts) with a **180s per-mod deadline** (`--per-mod-deadline`). The deadline bounds one mod, not the job: when it fires the remaining releases of that mod are skipped and the build continues. The publish job sets no overall timeout, because a daily run over a few dozen mods has nothing to gain from one.
4. Validated outputs write atomically into `dist/` (minified `catalog.json`, `meta.json`, `verified.json`, and `icons/`).

## 2. Reading a build report

Every message is a diagnostic with a **stage** and a **severity**. The summary's
`Outcome` column answers the question an operator actually has:

| Outcome | Status | Meaning |
| --- | --- | --- |
| published | `ok`, `warn`, `cached` | In `catalog.json`, built this run |
| retained | `frozen` | Kept from the previous catalog after a transient failure |
| skipped | `skipped` | `enabled: false` or unchanged in a filtered PR build |
| removed | `removed` | Registration deleted |
| dropped | `unavailable` | Could not be built; not in the catalog |
| failed | `error` | Blocked the build (`--strict`) or would have |

Below the table, a `Diagnostics` block groups every message by stage —
`manifest`, `source`, `assets`, `digest`, `compatibility`, `cache`, `icon`,
`catalog`, `policy` — so "why is this mod a warning" is answered without reading
the builder. GitHub annotations carry the stage in the message text.

## 3. Severity policy (`severity(kind, strict)`)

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

## 4. Retries, caching & dead-link sweep

- **Retries**: `HttpClient` retries `URLError`, `TimeoutError`, `408`, `429`, `5xx`, and `403` rate-limits (`3` attempts, `0.5 * 2^attempt + jitter`, honoring `Retry-After` and `X-RateLimit-Reset`). Never retries `404`/`410`.
- **Release cache**: only in `tag_then_fallback`, and only when the cached entry's `_manifest_ref` equals the release's own tag. A release that borrowed a branch manifest while it was the newest is never reused after it ages out, because that manifest has moved on. `branch_only` and `mod_json_only` never reuse: one shared manifest supplies `minecraft_versions` for every release, and those modes need no per-release fetch anyway. An aged-out release whose `_manifest_ref` is a branch re-reads that same ref so its metadata is refreshed, and is dropped if the ref no longer describes the tag.
- **Digest reuse**: `_previous_sha256_by_url` carries a computed `sha256` forward together with the byte size it described. `_reusable_digest` discards the stored value when the size no longer matches, so an asset replaced under the same URL is hashed again instead of being trusted.
- **Icon cache**: `IconNormCache` deduplicates encoding by `(raw_sha256, icon_normalize)` across mods in a build.
- **Digest backfill**: when neither `asset.digest` nor the previous catalog supplies one, the asset is streamed through `compute_sha256`, newest release first, until `HashBudget` is spent — `--hash-max-assets` (`40`) and `--hash-max-bytes` (`512 MiB`) per build. Anything the budget cannot reach keeps no digest and is picked up by a later build, so a cold catalog is covered over several runs rather than never. `--check-only` allocates no budget, so a PR never downloads binaries.
- **Release pagination**: the Releases API caps a page at 100, so `max_releases` above that pages until the limit is met, the per-mod deadline fires, or the next tag is one the previous catalog already knows. Tags already described are carried forward untouched rather than re-fetched, which is what makes an incremental build cheap.
- **Partial freeze**: a transient failure freezes only the release that failed, keeping its previous entry; the rest of the mod publishes normally. A failure outside the release loop still freezes the whole mod, since there is no release list to publish.
- **Previous-catalog age**: the summary reports how old the catalog used for fallback is and flags it past `FALLBACK_STALE_DAYS` (`7`), because every frozen entry is at least that stale.
- **Dead-link sweep (`--sweep-links`)**: `HEAD`-checks the newest release of every mod plus `SWEEP_OLD_SLICE_LIMIT` (`50`) rotating older URLs (`dist/verified.json`). Older links are therefore verified on a rotation rather than every run. `404`/`410` drops the asset/release from `catalog.json` (failing open on `403`/`429`/`5xx`/timeouts and never touching `mods/*/mod.json`).

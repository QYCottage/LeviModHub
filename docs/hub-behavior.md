# Hub Behavior, Fallbacks & Error Handling

How `scripts/build_catalog.py` decides what to publish, what to skip and what to carry over, and what it tells you when it does. Read [Reading a build report](#2-reading-a-build-report) first if you are looking at a red or yellow run.

## 1. Build pipeline

1. **Schema check** (`scripts/schema_validator.py`) validates every `mods/<id>/mod.json` offline.
2. Disabled mods (`"enabled": false`) are `SKIPPED` and excluded.
3. Enabled mods run concurrently (up to `4` per `api.github.com`, `8` per `raw.githubusercontent.com` / other hosts) with a **180s per-mod deadline** (`--per-mod-deadline`). The deadline bounds one mod, not the job: when it fires the remaining releases of that mod are skipped and the build continues. The publish job sets no overall timeout, because a daily run over a few dozen mods has nothing to gain from one.
4. Validated outputs write atomically into `dist/`: each file goes to `.<name>.tmp` in the same directory and is renamed with `os.replace`, so a reader never sees a half-written catalog and a crash mid-write leaves the previous one in place. The icon directory is staged in `.icons-staging` and swapped after the catalog is written.

## 2. Reading a build report

Every message is a diagnostic with a **stage** and a **severity**, and the summary
is ordered so the answer to "what happened" is the first thing on the page.

```
- **Mods**: 26 checked · 24 published · 2 skipped · 0 dropped · 0 failed
- **Releases**: 52 published · 20 excluded
- **Catalog**: https://<owner>.github.io/<repo>/catalog.json · 53,190 bytes
```

The catalog URL is derived at run time from `HUB_PAGES_BASE`, falling back to
`GITHUB_REPOSITORY`, so a fork reports its own address rather than the upstream
one. It is omitted in `--check-only`, where nothing is deployed.

Then four sections, in this order:

| Section | Lists |
| --- | --- |
| **Not published** | Mods that produced no catalog entry, one row each: `skipped` (`enabled: false`), `dropped` (could not be built), `failed` (blocked the build) |
| **Excluded releases** | One row per release left out, linked to that release on GitHub, with the reason: no `levimod.json` at that tag, no supported file, or manifest/tag version mismatch |
| **Icons processed** | Only mods whose icon was normalized or rejected; a plain reuse is not worth a row. In `--check-only` nothing is re-encoded, so the heading reads **Icons checked** and each row says what a publish would serve, e.g. `png 256x256 (checked, would serve webp)` |
| **Published** | Every mod that shipped, with its latest version and release count |

**Other notes** follows when there is anything left that those sections do not
cover — cache decisions, `release_overrides` in effect, icon advisories. Per-release
skips are deliberately not repeated there; they are already one row each above.

Every name is a link, so a row can be acted on without searching for it:

| Column | Links to |
| --- | --- |
| Mod, in any section | `https://github.com/<owner>/<repo>` for a `github` mod; otherwise the file itself — the direct or ad download URL |
| Latest, under **Published** | The release page for a `github` mod; otherwise the file |
| Release, under **Excluded releases** | That release's page on GitHub |

A `github` mod links its repository even when it is skipped, so a disabled mod is
still one click away.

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
- **Release overrides on a cached entry**: `release_overrides` is re-applied to any release taken from the cache or carried forward, because that entry was built by an earlier run — possibly before the override existed. A key that applied this way counts as matched, so it is not also reported as matching no release.
- **Rejected icons**: a rejected icon is never passed through, so the file that failed the check is not published. The mod falls back to `assets/default-mod-icon.webp` instead of shipping with no icon at all; every rejected mod points at the same content-hashed file, so the catalog gains one image rather than one per mod. When the failure is transient (`5xx`, `429`, a timeout or a dropped connection) the previously published hub-hosted icon is kept instead, because a real icon beats a placeholder. The summary says which of the three happened, and `--check-only` reports what a publish would do.
- **Digest backfill**: when neither `asset.digest` nor the previous catalog supplies one, the asset is streamed through `compute_sha256`, newest release first, until `HashBudget` is spent — `--hash-max-assets` (`40`) and `--hash-max-bytes` (`512 MiB`) per build. Anything the budget cannot reach keeps no digest and is picked up by a later build, so a cold catalog is covered over several runs rather than never. `--check-only` allocates no budget, so a PR never downloads binaries.
- **Release pagination**: the Releases API caps a page at 100, so `max_releases` above that pages until the limit is met, the per-mod deadline fires, or the next tag is one the previous catalog already knows. Tags already described are carried forward untouched rather than re-fetched, which is what makes an incremental build cheap.
- **Partial freeze**: a transient failure freezes only the release that failed, keeping its previous entry; the rest of the mod publishes normally. A failure outside the release loop still freezes the whole mod, since there is no release list to publish.
- **Previous-catalog age**: the summary reports how old the catalog used for fallback is and flags it past `FALLBACK_STALE_DAYS` (`7`), because every frozen entry is at least that stale.
- **Dead-link sweep (`--sweep-links`)**: `HEAD`-checks the newest release of every mod plus `SWEEP_OLD_SLICE_LIMIT` (`50`) rotating older URLs (`dist/verified.json`). Older links are therefore verified on a rotation rather than every run. `404`/`410` drops the asset/release from `catalog.json` (failing open on `403`/`429`/`5xx`/timeouts and never touching `mods/*/mod.json`). `verified.json` is pruned to URLs the catalog still references, so a link that left with a removed mod or a pruned release does not stay in the file for the life of the repository.

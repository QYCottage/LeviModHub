# Changelog

All notable changes to the LeviModHub catalog format are documented in this file.

The format is versioned with [Semantic Versioning](https://semver.org/spec/v2.0.0.html),
and this file follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## How the version here relates to `schema_version`

`schema_version` is the integer a launcher checks before it will read the file.
It stays at **`2`**, deliberately. A reader rejects any value it does not
recognise, so raising it would break every installed client rather than announce
an addition. The version below tracks the documented shape of the catalog, which
only ever grows: a consumer written against 2.0.0 keeps working against 2.1.0
because every new field is optional and every old field keeps its meaning.

- **Minor** — new optional fields or files. Old readers are unaffected.
- **Major** — a reader must be updated before it can read the file. This is
  exactly what a `schema_version` change would mean, so the two move together.

## [Unreleased]

Nothing yet.

## [2.1.0] - 2026-12-02

Everything below is additive for consumers. A launcher written against 2.0.0
ignores the new fields and continues to work.

### Added

**In the catalog document**

- `generated_at` at the top level, so a client can see how old the document is
  without depending on HTTP headers.
- Per mod: `latest_version`, `updated_at`, `readme_url`, `icon_sha256`,
  `license`, `screenshots`, `links` (`source_url`, `issues_url`, `discord_url`,
  `donate_url`, `wiki_url`), `architectures`, `dependencies`,
  `min_launcher_version`, `deprecated`, `deprecation_reason`, `replaced_by`.
- Per release: `changelog_url`, `prerelease`, `architectures`,
  `min_launcher_version`.
- Per asset: `abi`, either declared through `release_assets.abis` or inferred
  from the file name (`libFoo-arm64-v8a.so` → `arm64-v8a`).
- `.mcmod` is accepted as a direct asset extension alongside `.levipack`, `.zip`
  and `.so`.

**Alongside it, in `dist/`**

- `meta.json` — `mod_count`, `sha256` (a digest of the semantic content, not of
  the bytes), `changed`, `size_bytes`. Small enough for a client to poll before
  deciding to download the catalog.
- `verified.json` — `{ "urls": { "<url>": "<last verified ISO-8601>" } }`, the
  bookkeeping behind the incremental link sweep.
- `icons/<id>.webp` — the icon the catalog points at, hosted here rather than
  upstream.

### Changed

- **`catalog.json` is minified.** No indentation and no trailing newline, which
  is roughly a third of the bytes of the previous pretty-printed output.
  `meta.json` reports the result as `size_bytes`. If you need to read it by hand,
  `python -m json.tool` is one pipe away.
- `description` is capped at **320 characters** in the catalog — enough for the
  card, not the whole readme. A longer value is trimmed and the build says so;
  it never drops the mod over it, in any mode including `--strict`. The full
  text stays in the manifest.
- `changelog` is a 280-character preview. `changelog_url` carries the full notes
  and is set for every release that has a release page.
- `icon_url` points at a hub-hosted WebP rather than the upstream file, so the
  bytes served are the bytes that were validated. PNG, WebP and JPEG are
  accepted; JPEG XL and AVIF are not, because Android cannot decode them.
- `assets[].sha256` is a bare 64-character lowercase hex digest. A `sha256:`
  prefix from the GitHub API or a manifest is normalised away — a prefixed value
  makes the launcher discard the asset rather than verify it.
- `max_releases` has no upper bound. Values above 100 page through the Releases
  API instead of being clamped to a single page.

### Fixed

- A release whose download URL no longer resolves is pruned from `catalog.json`
  instead of being offered as a broken link.
- A release whose metadata came from a mutable branch manifest is no longer
  cached after it ages out, so compatibility data cannot silently go stale.
- An asset GitHub reports without a digest is hashed by the builder instead of
  being published unverified, and a stored digest is discarded when the asset's
  byte size changes under the same URL.
- One failed release freezes that release only; the rest of the mod still
  publishes.

### Operations

Not part of the format, but they change what a build reports.

- Every message carries a stage (`manifest`, `source`, `assets`, `digest`,
  `compatibility`, `cache`, `icon`, `catalog`, `policy`) and a severity, and the
  summary says whether a mod was published, retained from the previous catalog,
  skipped, dropped or failed.
- The summary names how old the previous catalog is, and flags it once it is
  more than a week old.
- Missing digests are backfilled newest-release-first under a per-build budget
  (`--hash-max-assets`, `--hash-max-bytes`), so a cold catalog fills in over
  several runs instead of never.
- Releases already described by the previous catalog are carried forward
  untouched rather than re-fetched.

### Removed

Nothing. Every 2.0.0 field is still emitted, with the same meaning.

## [2.0.0] - 2025-01-01

The `schema_version: 2` catalog LeviModHub has published since its first release.
Recorded here so 2.1.0 has something to be compared against.

### Added

- Top level: `schema_version`, `mods`.
- Per mod: `id`, `name`, `author`, `description`, `summary`, `homepage_url`,
  `tags`, `icon_url`, `releases`, `legacy_names`.
- Per release: `version`, `minecraft_versions`, `download_type`, `assets`,
  `download_url` (for `browser` and `ad` releases), `published_at`, `changelog`,
  `source_url`.
- Per asset: `name`, `label`, `download_url`, `size`, `sha256`.

[Unreleased]: https://github.com/QYCottage/LeviModHub/compare/catalog-2.1.0...HEAD
[2.1.0]: https://github.com/QYCottage/LeviModHub/releases/tag/catalog-2.1.0
[2.0.0]: https://github.com/QYCottage/LeviModHub/releases/tag/catalog-2.0.0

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

### Where the dates come from

LeviModHub does not tag its own catalog releases, so the dates below are the
commit that changed the shape `build_catalog.py` emits, cross-checked against the
launcher release that first read it. They are accurate to the day, not to a
release tag.

Two gaps are recorded rather than papered over: the 2.x line grew for about three
months without a version of its own, and the fields that arrived during that
stretch are listed in 2.1.0 under "added earlier, recorded here for the first
time" instead of being back-dated into 2.0.0.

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
- `mod.json` accepts `release_overrides`, keyed by catalog version, so a release
  whose own manifest is missing or wrong can be described without changing the
  default for every other release. An override may also name the files to take
  from that release, which reaches an old `.so` the mod's `release_assets` rules
  exclude.

**Added earlier in the 2.x line, recorded here for the first time** — these
predate this release but were never given a version of their own:

- Per mod: `summary` and `legacy_names`.
- Per release: `changelog` and `source_url`.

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
- `description` is capped at **1 000 characters** in the catalog. A longer value
  is trimmed and the build says so; it never drops the mod over it, in any mode
  including `--strict`. The full text stays in the manifest.
- `changelog` is a **500-character** preview per release. `changelog_url` carries
  the full notes and is set for every release that has a release page.
- `icon_url` points at a hub-hosted file rather than the upstream one. Every icon
  is decoded to pixels and re-encoded, which drops all metadata — EXIF, ICC, XMP,
  PNG text chunks — so only the pixels reach the catalog. The file is named by its
  content hash, so mods sharing an icon share one file and one URL.
- `icon_normalize: "preserve"` keeps the original format instead of converting to
  WebP. It is still re-encoded from pixels, and an oversized source is resized
  rather than rejected.
- Icons accept AVIF, JPEG XL, static GIF, TIFF and BMP as input. They are decoded
  and re-encoded to WebP, so a format the reference client cannot draw still works
  as a source. `preserve` has no effect on them and they are always WebP. PNG, WebP and JPEG are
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

- `dist/catalog.json`, `meta.json` and `verified.json` are written through a temp
  file and renamed, so a crash mid-write leaves the previous catalog serving
  rather than a truncated one.
- The build summary is sectioned rather than one wide table: the deployed catalog
  URL and counts first, then **Not published**, **Excluded releases** (one row per
  release, linked to it on GitHub, with the reason), **Icons processed** and
  **Published**. Every mod name links to its repository, or to the file itself for
  a `url` or `static` mod, and each latest version links to its release page. The catalog URL is derived from `HUB_PAGES_BASE` or
  `GITHUB_REPOSITORY`, so a fork reports its own address.
- Every message carries a stage (`manifest`, `source`, `assets`, `digest`,
  `compatibility`, `cache`, `icon`, `catalog`, `policy`) and a severity.
- The summary names how old the previous catalog is, and flags it once it is
  more than a week old.
- Missing digests are backfilled newest-release-first under a per-build budget
  (`--hash-max-assets`, `--hash-max-bytes`), so a cold catalog fills in over
  several runs instead of never.
- Releases already described by the previous catalog are carried forward
  untouched rather than re-fetched.

### Removed

Nothing. Every 2.0.0 field is still emitted, with the same meaning.

## [2.0.0] - 2026-09-13

`schema_version: 2`, introduced by `3df3acf` ("implement automatic mod catalog
update", 2026-09-12 23:15 UTC) and read by LeviLauncher v1.5.23, which shipped
about two hours later.

### Added

- Per release: `assets[]`, so one release can carry several files with a label,
  size and digest instead of a single `download_url`.
- Per asset: `name`, `download_url`, and later in the 2.x line `label`, `size`
  and `sha256`.
- Upstream manifests: a mod can point at its own `levimod.json` instead of
  listing releases here.
- `download_url` is kept alongside `assets[]` for `browser` and `ad` releases,
  which have no file for the hub to describe.

### Changed

- `schema_version` goes from `1` to `2`. A schema 1 reader cannot read this and
  must be updated, which is why the integer moved.

## [1.0.0] - 2026-09-11

The first catalog, from the `initial` commit (2026-09-11 00:05 UTC) and read by
LeviLauncher v1.5.22, released that morning.

### Added

- Top level: `schema_version` (`1`), `mods`.
- Per mod: `id`, `name`, `author`, `description`, `icon_url`, `homepage_url`,
  `tags`, `releases`.
- Per release: `version`, `minecraft_versions`, `download_type`, `download_url`,
  `published_at`.

A release described exactly one file, and there was no digest: the launcher
downloaded whatever `download_url` returned. That legacy shape is still accepted
by current readers, which synthesise an asset from a bare `download_url` when
`assets[]` is absent.

[Unreleased]: https://github.com/QYCottage/LeviModHub/compare/catalog-2.1.0...HEAD
[2.1.0]: https://github.com/QYCottage/LeviModHub/commits/main
[2.0.0]: https://github.com/QYCottage/LeviModHub/commit/3df3acf54282131d6766404a765b3b943cb2e41b
[1.0.0]: https://github.com/QYCottage/LeviModHub/commit/408b1ef442023f813efdd7b550c9131adbca104e

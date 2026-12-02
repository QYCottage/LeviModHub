# Changelog

All notable changes to the LeviModHub catalog format are documented in this file.

The format is versioned with [Semantic Versioning](https://semver.org/spec/v2.0.0.html),
and this file follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## How this version relates to `schema_version`

`schema_version` is the integer a launcher checks before it will read the file.
It stays at **`2`**, and that is deliberate: a reader rejects any value it does
not recognise, so bumping it would break every installed client rather than
announce an addition. The version below therefore tracks the documented shape of
the catalog, which only ever grows — a consumer written against 2.0.0 keeps
working against 2.1.0 because every new field is optional.

Treat a **minor** bump as "new optional fields, old readers unaffected", and a
**major** bump as "a reader must be updated before it can read this" — which is
exactly what a `schema_version` change would mean, so the two would move
together.

## [Unreleased]

Nothing yet.

## [2.1.0] - 2026-12-02

Everything here is additive. A launcher written against 2.0.0 ignores the new
fields and continues to work unchanged.

### Added

- **Top level**: `generated_at`, the build timestamp, so a client can tell how
  old the document is without relying on HTTP headers alone.
- **Per mod**: `latest_version`, `updated_at`, `readme_url`, `icon_sha256`,
  `license`, `screenshots`, `links` (`source_url`, `issues_url`, `discord_url`,
  `donate_url`, `wiki_url`), `architectures`, `dependencies`,
  `min_launcher_version`, `deprecated`, `deprecation_reason` and `replaced_by`.
- **Per release**: `changelog_url`, `prerelease`, `architectures` and
  `min_launcher_version`.
- **Per asset**: `abi`, either declared through `release_assets.abis` or inferred
  from the file name.
- **`.mcmod`** is accepted as a direct asset extension alongside `.levipack`,
  `.zip` and `.so`.
- **Published files**: `meta.json` (mod count, semantic digest, `changed` flag,
  byte size), `verified.json` (link-sweep timestamps) and `icons/<id>.webp`
  (hub-hosted, metadata-stripped icons referenced by `icon_url`).

### Changed

- `description` is capped at 1 000 characters in the catalog. The full text
  remains available from the upstream manifest.
- `changelog` is reduced to a 280-character preview on each release;
  `changelog_url` carries the full release notes.
- `icon_url` points at a hub-hosted WebP rather than the upstream file, so the
  bytes served are the bytes that were validated.
- `assets[].sha256` is a bare 64-character hex digest. A `sha256:` prefix from
  the GitHub API or a manifest is normalised away.

### Fixed

- A release whose download URL no longer resolves is pruned from `catalog.json`
  instead of being offered to clients as a broken link.
- A release whose metadata came from a mutable branch manifest is no longer
  cached once it ages out, so compatibility data cannot go stale.
- An asset that GitHub reports without a digest is hashed by the builder rather
  than published unverified.

### Removed

- Nothing. Every 2.0.0 field is still emitted with the same meaning.

## [2.0.0] - 2025-01-01

The `schema_version: 2` catalog that LeviModHub has published since its first
release. Baseline, recorded here so the shape of 2.1.0 has something to be
compared against.

### Added

- **Top level**: `schema_version`, `mods`.
- **Per mod**: `id`, `name`, `author`, `description`, `summary`, `homepage_url`,
  `tags`, `icon_url`, `releases`, `legacy_names`.
- **Per release**: `version`, `minecraft_versions`, `download_type`, `assets`,
  `download_url` (for `browser` and `ad` releases), `published_at`, `changelog`,
  `source_url`.
- **Per asset**: `name`, `label`, `download_url`, `size`, `sha256`.

[Unreleased]: https://github.com/QYCottage/LeviModHub/compare/catalog-2.1.0...HEAD
[2.1.0]: https://github.com/QYCottage/LeviModHub/releases/tag/catalog-2.1.0
[2.0.0]: https://github.com/QYCottage/LeviModHub/releases/tag/catalog-2.0.0

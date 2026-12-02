# LeviModHub

LeviModHub is the external mod catalog used by LeviLauncher on Android.

Mods can still use the old manual catalog format. Mods can also use automatic updates through GitHub Releases or through a stable `levimod.json` URL.

Discord developers can publish releases and updates using `[LeviMod]` messages in the forum posts they created. See [Discord publishing](docs/discord-publishing.md) for ownership rules, the release format, optional update fields and attachment mirroring.

The catalog supports `summary` for the mod card, `description` for the full explanation, and a `changelog` on each release. Add `info.summary` and top-level `changelog` to release manifests to use these fields. Existing manifests remain compatible; a card summary is derived from their description. URL registrations may retain immutable snapshots in `metadata_urls` so closely spaced updates preserve release history.

## GitHub Releases

For mods that publish files through GitHub Releases, add a `levimod.json` file to the root of the mod repository.

A working example can be found here:

[QYCottage/BedrockTools - levimod.json](https://github.com/QYCottage/BedrockTools/blob/main/levimod.json)

Example:

```json
{
  "schema_version": 1,
  "id": "your-mod-id",
  "version": "1.0.0",
  "minecraft_versions": [
    "1.26.45.1"
  ],
  "info": {
    "name": "Your Mod",
    "author": "Your Name",
    "description": "A short description of your mod.",
    "homepage_url": "https://github.com/you/your-mod",
    "icon": "assets/icon.png",
    "tags": [
      "Utility"
    ]
  },
  "release_assets": {
    "include": [
      "*.levipack",
      "*.so"
    ],
    "labels": {
      "YourMod.levipack": "LeviPack",
      "libYourMod.so": "Native library"
    }
  }
}
```

Then add this to LeviModHub:

```text
mods/your-mod-id/mod.json
```

```json
{
  "id": "your-mod-id",
  "provider": "github",
  "repository": "you/your-mod",
  "metadata_path": "levimod.json",
  "include_prereleases": false,
  "max_releases": 20,
  "enabled": true
}
```

After the mod is accepted, future GitHub releases are picked up automatically.

## Custom download links

Mods that use MediaFire, a website, a CDN, or another download service can also update automatically.

The important part is that the `levimod.json` URL stays the same. The actual download link inside it can change every release.

A simple way to do this is to keep `levimod.json` in the mod's GitHub repository, even if the mod file itself is hosted somewhere else.

Example:

```json
{
  "schema_version": 1,
  "id": "your-mod-id",
  "version": "2.0.0",
  "minecraft_versions": [
    "1.26.45.1"
  ],
  "published_at": "2026-09-13T00:00:00Z",
  "info": {
    "name": "Your Mod",
    "author": "Your Name",
    "description": "A short description of your mod.",
    "homepage_url": "https://github.com/you/your-mod",
    "tags": [
      "Utility"
    ]
  },
  "download": {
    "type": "browser",
    "url": "https://example.com/your-new-download-link"
  }
}
```

Then add this to LeviModHub:

```json
{
  "id": "your-mod-id",
  "provider": "url",
  "metadata_url": "https://raw.githubusercontent.com/you/your-mod/main/levimod.json",
  "max_releases": 20,
  "enabled": true
}
```

For a page such as MediaFire, use:

```json
"type": "browser"
```

For a direct `.levipack`, `.so`, or `.zip` URL, use:

```json
"download": {
  "type": "direct",
  "url": "https://example.com/YourMod.levipack"
}
```

If a direct URL does not end with the real file name, add `name`:

```json
"download": {
  "type": "direct",
  "url": "https://example.com/download?id=123",
  "name": "YourMod.levipack"
}
```

When releasing a new version, only update the mod's own `levimod.json`:

- `version`
- `minecraft_versions`
- `published_at`
- `download.url`

LeviModHub checks the metadata automatically. No new LeviModHub pull request is needed for normal updates.

Previously published versions are kept from the existing catalog, up to `max_releases`.

## Minecraft versions

Use an exact Minecraft version:

```json
"minecraft_versions": [
  "1.26.45.1"
]
```

Multiple versions can be listed:

```json
"minecraft_versions": [
  "1.26.45.1",
  "1.26.50.2"
]
```

`X` can be used for a compatible range:

```json
"minecraft_versions": [
  "1.26.5X.X"
]
```

`>=` can be used when a mod supports one version and every newer version:

```json
"minecraft_versions": [
  ">=1.26.45.1"
]
```

## Existing mods

The old manual `mod.json` format is still supported.

Developers can move to either `provider: "github"` or `provider: "url"` when they are ready.

## Advanced `mod.json` controls and fallbacks

For `github` and `url` providers, `mods/<id>/mod.json` can also define hub-level fallbacks or overrides without breaking upstream manifests:

- `override_mode`: `"fallback"` (default, fills missing fields) or `"override"` (`mod.json` values replace upstream `levimod.json` values).
- `info` / `overrides`: override or supply `name`, `author`, `summary`, `description`, `icon_url`, `homepage_url`, `tags`, `license`, `screenshots`, `links`, `architectures`, `dependencies`, or `min_launcher_version`.
- `release_assets`: override or supply `include`, `exclude`, `labels`, and `abis` mappings.
- `fallback_refs`: ordered branch/ref list (e.g. `["main", "master"]`) checked when a release tag lacks `levimod.json`.
- `manifest_mode` (`github` provider):
  - `"tag_then_fallback"` (default): fetch `levimod.json` at the release tag, falling back to `fallback_refs` on the newest candidate release only.
  - `"branch_only"`: fetch `levimod.json` once from `fallback_refs` and apply its metadata to all matching releases.
  - `"mod_json_only"`: generate releases directly from GitHub Releases using `mod.json` (`info`, `minecraft_versions`, `release_assets`) with no `levimod.json` needed.
- `deprecated` (`true`), `deprecation_reason`, `replaced_by`, and `maintainers`: mark migrated mods or record hub maintainers.

Example GitHub override / tagless configuration:

```json
{
  "id": "your-mod-id",
  "provider": "github",
  "repository": "you/your-mod",
  "manifest_mode": "branch_only",
  "fallback_refs": ["main", "master"],
  "override_mode": "override",
  "info": {
    "summary": "Custom summary shown in the hub.",
    "icon_url": "https://example.com/custom-icon.webp",
    "license": "MIT"
  },
  "release_assets": {
    "abis": {
      "libYourMod-arm64.so": "arm64-v8a"
    }
  }
}
```

## Extended `levimod.json` and `catalog.json` fields

`catalog.json` keeps `schema_version: 2` and all existing fields intact so older LeviLauncher builds continue working unchanged. New fields are strictly additive and ignored by older launchers:

- Top-level: `generated_at` (plus minified JSON formatting for smaller downloads).
- Per mod (`info` in `levimod.json` or `mod.json`, or derived by the hub): `readme_url`, `icon_sha256`, `license`, `screenshots`, `dependencies`, `min_launcher_version`, `deprecated`, `deprecation_reason`, `replaced_by`, `latest_version`, and `updated_at`.
- Per release / asset: `changelog_url`, `prerelease`, `min_launcher_version`, and `abi` (`arm64-v8a`, `armeabi-v7a`, `x86`, `x86_64`, `universal` — set explicitly or inferred from asset filenames). Inline `changelog` is capped to a 280-character preview (`changelog_url` holds the full release notes) and `description` is capped at 1,000 characters.
- Direct asset extensions: `.levipack`, `.zip`, `.so`, and `.mcmod`.
- Inline `releases[]` for `url` provider: `levimod.json` may include a `releases` array directly so `url` mods can publish release history in a single manifest file instead of maintaining separate snapshot URLs.
- Required `sha256` on `direct` downloads: `static` (`mod.json`) and `url` (`levimod.json`) releases with `download_type: "direct"` must provide a 64-hex `sha256` digest; non-`github.com` direct hosts are allowed with a warning.

### Generated publish artifacts (`dist/`)

- `catalog.json` — minified `schema_version: 2` mod catalog.
- `meta.json` — `generated_at`, `mod_count`, `sha256` (digest of the catalog's `mods` array), `changed`, and `size_bytes` for cheap change detection.
- `verified.json` — `{ "updated_at": ..., "urls": { "<url>": "<last verified ISO-8601>" } }` backing the incremental link sweep.
- `icons/<id>.webp` — hub-hosted, metadata-stripped, `≤ 512×512` icons (`icon_url` points here; `icon_sha256` records the served digest).

## Icons and validation

- Supported icon formats: **static PNG, WebP, and JPEG** (matching Android Glide support via `icon_url`, `info.icon`, or local `mods/<id>/icon.<ext>`). Animated PNG/WebP, GIF, SVG, AVIF, and JPEG XL are rejected; PNG or WebP is recommended because JPEG lacks alpha transparency.
- Limits: `32×32` to `1024×1024` (recommended `≤ 512×512`, square), max `1 MiB` (recommended `≤ 256 KiB`). Add `"shared_icon_ok": true` when multiple mods intentionally share author branding.
- Hub normalization & security: during catalog builds, valid icons are decoded, stripped of metadata, resized to `≤ 512×512`, re-encoded to canonical WebP under `icons/<id>.webp` with `icon_sha256`, and checked for exact/near-duplicate hashes. Opt-in `--clamav` remains available for local scans only (not run in CI).
- Pull requests run offline schema validation (`schemas/mod.schema.json` and `schemas/levimod.schema.json`), unit tests, a live 3-provider smoke check, and strict diff-only checks on changed mods.
- The catalog publish workflow runs with `--keep-going` every **24 hours**, checks the newest release of every mod plus 50 rotating older asset URLs (`SWEEP_OLD_SLICE_LIMIT = 50`), prunes 404/410 links from `catalog.json` only (never editing `mod.json`), freezes transient upstream failures, and skips GitHub Pages deployment when the catalog has not changed.

Local validation commands:

```bash
python scripts/schema_validator.py
python scripts/build_catalog.py --check-only --mods your-mod-id --strict --validate-icons
python -m unittest discover -s tests -v
```


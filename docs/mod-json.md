# `mod.json` Reference

This is the file you add to LeviModHub to register a mod. Its folder name must match `id` exactly, and it is validated offline against [schemas/mod.schema.json](../schemas/mod.schema.json).

Only `id` is required for every provider; each provider section below lists just the fields that provider reads. If you are unsure which one you need, start with [Choosing a provider](../README.md#choosing-a-provider).

## 1. Common fields (all providers)

| Field | Type | Required | Description |
| --- | --- | --- | --- |
| `id` | string | Yes | Unique lowercase ID matching folder name (`^[a-z0-9][a-z0-9._-]{0,63}$`). |
| `provider` | string | No | `"static"` (default when omitted), `"github"`, or `"url"`. |
| `enabled` | boolean | No | Set `false` to disable a mod cleanly without deleting its registration (`true` by default). |
| `schema_version` | integer | No | Optional registration schema version (`1` or `2`). |
| `override_mode` | string | No | `"fallback"` (default) fills only fields the upstream manifest leaves empty; `"override"` replaces them, and an invalid upstream value for a replaced field becomes a note instead of a build failure. See [the override example](#example-github-with-override-hub-branding). |
| `info` / `overrides` | object | No | Hub-level metadata overrides/fallbacks (`name`, `author`, `summary`, `description`, `homepage_url`, `icon_url`, `icon`, `tags`, `license`, `screenshots`, `links`, `dependencies`, `min_launcher_version`). |
| `release_assets` | object | No | Override or default asset rules (`include`, `exclude`, `labels`, `abis`). |
| `minecraft_versions` | string[] | Conditional | Fallback/override Minecraft versions; required when `manifest_mode: "mod_json_only"`. |
| `release_overrides` | object | No | Per-release overrides keyed by catalog version. See [Overriding a single release](#4-overriding-a-single-release). |
| `shared_icon_ok` | boolean | No | Set `true` when multiple mods intentionally share author branding to suppress duplicate-icon warnings. |
| `icon_normalize` | string | No | `"webp-lossless"` (default), `"webp-lossy"`, or `"preserve"` (keeps the original format for PNG/JPEG/WebP only; still re-encoded from pixels, ≤1024 px and ≤1 MiB). AVIF, JPEG XL, GIF, TIFF and BMP are always converted to WebP. |
| `deprecated` | boolean | No | Marks the mod as deprecated in `catalog.json`. |
| `deprecation_reason` | string | No | Short explanation (capped at `200` chars in `catalog.json`). |
| `replaced_by` | string | No | Replacement mod `id` when migrating users. |
| `maintainers` | string[] | No | GitHub usernames of hub maintainers for this mod. |

## 2. `provider: "github"` fields

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `repository` | string | Required | `owner/name` GitHub repository slug. |
| `metadata_path` | string | `"levimod.json"` | Repository-relative path to the upstream manifest. |
| `tag_prefix` | string | `"v"` | Prefix stripped from release tags before comparing to `version` (use `""` for untagged prefixes like `1.0.0`). |
| `bootstrap_ref` | string \| null | `""` | Legacy single fallback branch/ref name (merged into `fallback_refs`). |
| `fallback_refs` | string[] | `[]` | Ordered list of branch/ref names (e.g. `["main", "master"]`). |
| `manifest_mode` | string | `"tag_then_fallback"` | `"tag_then_fallback"` (check tag, fallback to `fallback_refs` on newest candidate only), `"branch_only"` (read manifest once from `fallback_refs` for all releases), or `"mod_json_only"` (use `mod.json` without any `levimod.json`). |
| `include_prereleases` | boolean | `false` | Set `true` to include GitHub prereleases. |
| `max_releases` | integer | `20` | Releases fetched and retained. No upper bound; above 100 the API is paged. |

### Example: `github` with `branch_only` (stale tag manifests)

```json
{
  "id": "your-mod-id",
  "provider": "github",
  "repository": "owner/your-mod",
  "metadata_path": "levimod.json",
  "bootstrap_ref": "main",
  "manifest_mode": "branch_only",
  "include_prereleases": false,
  "max_releases": 20,
  "enabled": true
}
```

### Example: `github` with `mod_json_only` (no upstream `levimod.json`)

```json
{
  "id": "your-mod-id",
  "provider": "github",
  "repository": "you/your-mod",
  "manifest_mode": "mod_json_only",
  "minecraft_versions": ["1.26.5X.X"],
  "info": {
    "name": "Your Mod",
    "author": "Your Name",
    "description": "Full explanation of your mod.",
    "tags": ["Utility"],
    "license": "MIT"
  },
  "release_assets": {
    "include": ["*.levipack", "*.so"],
    "abis": {
      "libYourMod-arm64-v8a.so": "arm64-v8a"
    }
  }
}
```

### Example: `github` with `override` hub branding

```json
{
  "id": "your-mod-id",
  "provider": "github",
  "repository": "you/your-mod",
  "override_mode": "override",
  "shared_icon_ok": true,
  "info": {
    "summary": "Short custom hub card summary.",
    "icon_url": "https://example.com/custom-icon.webp"
  }
}
```

## 3. `provider: "url"` fields

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `metadata_url` | string | Required | HTTPS URL to the current `levimod.json`. |
| `metadata_urls` | string[] | `[]` | Up to `100` immutable historical `levimod.json` snapshot URLs. |
| `max_releases` | integer | `20` | Releases retained. No upper bound. |

```json
{
  "id": "your-mod-id",
  "provider": "url",
  "metadata_url": "https://raw.githubusercontent.com/you/your-mod/main/levimod.json",
  "max_releases": 20,
  "enabled": true
}
```

## 4. Overriding a single release

Some tags were cut before the mod had a `levimod.json`, or the compatibility they
support exists only in the release notes. `release_overrides` states it by
version, and every other release keeps whatever the manifest or the mod-level
default says.

```json
{
  "id": "your-mod-id",
  "provider": "github",
  "repository": "owner/your-mod",
  "release_overrides": {
    "1.0.4": {
      "minecraft_versions": ["1.26.40", "1.26.45"],
      "changelog": "Rebuilt against 26.40 - 26.45."
    }
  }
}
```

### What each field does

| Field | Effect |
| --- | --- |
| `minecraft_versions` | Replaces the compatibility list for this release. Also makes a tag usable when its own `levimod.json` is missing, provided `info` comes from somewhere — `branch_only`, or an `info` block here. |
| `changelog` | Replaces the release notes preview. |
| `min_launcher_version` | Sets the client version gate for this release. |
| `prerelease` | Marks the release as a prerelease, so it only appears when the mod sets `include_prereleases`. |
| `assets` | Names the files to take from this release. See below. |

### Rules

- Keys are the **catalog version** — the tag with `tag_prefix` removed, not the
  tag itself. `v1.0.4` with the default prefix is the key `1.0.4`.
- An override applies to that version only. There is no wildcard.
- A key that matches no release produces a warning, so a typo does not sit silent.
- Unknown fields are rejected, not ignored.

### Reaching a file the mod's rules exclude

A project that moved from `.so` to `.levipack` often has its old files filtered
out by its own `release_assets.include`. `assets` names them for one release:

```json
{
  "id": "your-mod-id",
  "provider": "github",
  "repository": "owner/your-mod",
  "manifest_mode": "branch_only",
  "release_overrides": {
    "1.0.4": {
      "minecraft_versions": ["1.26.40", "1.26.41", "1.26.42", "1.26.43", "1.26.44", "1.26.45"],
      "assets": ["libYourMod.so"]
    }
  }
}
```

That publishes 1.0.4 with the range it actually supports, and leaves the older
releases out because nothing describes them.

Do **not** widen `release_assets` instead. That rule is per mod, so a broader
`include` admits every release that matches, and under `branch_only` those pick up
the shared manifest's compatibility list — a claim nobody made.

## 5. `provider: "static"` fields

Used when `provider` is omitted or `"static"`. Requires `name`, `author`, `description`, and a non-empty `releases` array.

- Each release requires `version`, `minecraft_versions`, `download_type` (`"direct"`, `"browser"`, or `"ad"`), `download_url` (HTTPS), and `published_at` (ISO-8601 with timezone).
- **`direct` releases require `sha256`** (64-hex digest) and must end in `.levipack`, `.zip`, `.so`, or `.mcmod`. Optional fields: `label`, `abi`, `size`, `changelog`, `source_url`, `prerelease`, `min_launcher_version`.
- `browser` and `ad` releases do **not** require `sha256`.

```json
{
  "id": "example-static",
  "name": "Example Mod",
  "author": "Your Name",
  "description": "Manual static mod entry.",
  "tags": ["Utility"],
  "releases": [
    {
      "version": "1.0.0",
      "minecraft_versions": ["1.26.45.1"],
      "download_type": "direct",
      "download_url": "https://github.com/you/repo/releases/download/v1.0.0/Example.levipack",
      "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
      "published_at": "2026-10-01T00:00:00Z"
    }
  ]
}
```

# LeviModHub

[LeviModHub](https://github.com/QYCottage/LeviModHub) publishes a mod catalog for Minecraft: Bedrock launchers. `catalog.json` is a plain HTTPS document with no client-specific format, so any launcher that reads it can offer these mods; [LeviLauncher](https://github.com/LiteLDev/LeviLauncher-Android) for Android is the reference consumer.

A mod can be registered here as a static entry, or it can publish its own manifest so that new releases are discovered automatically — from GitHub Releases, or from a stable `levimod.json` URL.

Discord developers can publish releases and updates using `[LeviMod]` messages in the forum posts they created. See [Discord publishing](docs/discord-publishing.md) for ownership rules, the release format, optional update fields and attachment mirroring.

## Documentation

| Page | Covers |
| --- | --- |
| [Discord publishing](docs/discord-publishing.md) | `[LeviMod]` forum publishing, ownership rules, and attachment mirroring |
| [Hub behavior & error handling](docs/hub-behavior.md) | Retries, exception catches, `branch_only` / `frozen` fallbacks, caching, and dead-link sweep |
| [`mod.json` reference](docs/mod-json.md) | All registration fields, `override_mode`, `manifest_mode`, and provider examples |
| [`levimod.json` reference](docs/levimod-json.md) | Upstream manifest fields, `release_assets`, inline `releases[]`, and `sha256` rules |
| [Icons, catalog output & CI](docs/icons-catalog-and-ci.md) | Allowed icon formats, normalization, additive `catalog.json` fields, artifacts, and workflows |
| [Changelog](CHANGELOG.md) | Catalog format versions, what each release added, and how that maps to `schema_version` |

Each mod carries `summary` for the mod card, `description` for the full explanation, and a `changelog` per release. Set `info.summary` and a top-level `changelog` in the manifest to control them; when `summary` is absent the hub derives one from `description`. URL registrations can keep immutable snapshots in `metadata_urls`, newest first, so closely spaced updates preserve release history.

## GitHub Releases

For mods that publish files through GitHub Releases, add a `levimod.json` file to the root of the mod repository.

A working example can be found here:

[BedrockTools `levimod.json`](https://github.com/QYCottage/BedrockTools/blob/main/levimod.json)

Example:

```json
{
  "schema_version": 1,
  "id": "your-mod-id",
  "version": "1.0.0",
  "minecraft_versions": [
    "1.26.6X.X"
  ],
  "info": {
    "name": "Your Mod",
    "author": "Your Name",
    "description": "A short description of your mod.",
    "homepage_url": "https://github.com/you/your-mod",
    "icon": "assets/icon.png",
    "tags": [
      "Utility",
      "HUD"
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

Once the registration is merged, new GitHub releases are picked up automatically.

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

Use `"type": "ad"` for a link shortener that shows an interstitial before the file, which is what several published mods use today.

For a direct `.levipack`, `.so`, `.zip`, or `.mcmod` URL, include `sha256`:

```json
"download": {
  "type": "direct",
  "url": "https://example.com/YourMod.levipack",
  "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
}
```

If a direct URL does not end with the real file name, add `name`:

```json
"download": {
  "type": "direct",
  "url": "https://example.com/download?id=123",
  "name": "YourMod.levipack",
  "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
}
```

When releasing a new version, only update the mod's own `levimod.json`:

- `version`
- `minecraft_versions`
- `published_at`
- `download.url`

LeviModHub checks the metadata automatically. No new LeviModHub pull request is needed for normal updates.

The hub keeps previously published versions, up to `max_releases`.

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

## Choosing a provider

| Provider | Use when |
| --- | --- |
| `static` | The mod has no upstream release feed, or you want to pin exact downloads inside `mod.json`. |
| `github` | Releases are published on GitHub, optionally with a `levimod.json` in the repository. |
| `url` | Metadata lives at a stable HTTPS URL, wherever the files themselves are hosted. |

See the [`mod.json` reference](docs/mod-json.md) for per-provider fields and hub-level overrides.



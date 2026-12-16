**NOTE** Almost all changes currently in this fork are LLM-written and mostly unreviewed. Use with extra caution.

# Complete The Stash

This plugin compares your primary Stash library against StashDB and/or TPDB and creates any missing scenes in a separate "missing Stash" instance, organized by **performers**, **studios**, or **tags**.

By default, this plugin does not add, modify, or delete anything in your main Stash instance (unless you enable optional fingerprint tagging for unmatched scenes, which only adds/removes the `cts_needs_match` tag on your main Stash). It reads your configured selection tags from your main Stash (matching tagged performers, tagged studios + their stashbox sub-studios, and child tags under the configured selection tags), queries StashDB/TPDB for scenes, and creates the missing scenes in your separate missing Stash instance so you can filter and browse what you don't have yet.

Complete The Stash requires `stashapp-tools` to be installed:

```
pip install -U stashapp-tools
```

## History

This plugin was originally developed by Serechops but due to major overhaul it was split as a separate plugin.

You can find the original plugin here: https://github.com/Serechops/Serechops-Stash/tree/main/plugins/performerSceneCompare#performer-scene-compare

## Features

- **Performers, Studios, and Tags modes**: Complete missing scenes for tagged performers, tagged studios (descending recursively into both local sub-studio hierarchies and StashDB/TPDB sub-studios), and child tags (recursively descending into un-stash-id'd local tag groups) under configured selection tags.
- **Primary-first metadata & hierarchy syncing**: Copies rich performer, studio, and tag metadata/portraits/hierarchies from your primary Stash before falling back to remote stashbox data, links co-stars on created scenes across all modes, and keeps existing missing-Stash studios and tags in sync via one-time backfill (initial run or after clearing cache) plus incremental `updated_at` watermark updates.
- **Scene exclusion filtering**: Exclude scenes matching configured tags (e.g., `Compilation`, `Virtual Reality`).
- **Scene provenance tracking**: Optionally annotate why each missing scene exists using `cts_performer`, `cts_studio`, and `cts_tag` tags, per-source custom fields, and a prepended description header (`enableSceneProvenance`, enabled by default). Scenes whose last remaining `cts_*` provenance is cleared are automatically pruned from missing Stash.
- **Automatic & incremental cleanup**: Removes missing scenes once you add or match them in your main Stash — incrementally at the end of runs, on-demand via **Remove Newly-Added Scenes**, or immediately via optional scene hooks.
- **StashDB rate limiting & SQLite caching**: Enforces 60 req/min rate limiting, large pages/batched queries, and an incremental local SQLite cache (clearable via **Clear StashDB Cache**). Tag resolution downloads and incrementally caches the full StashDB tag catalog locally (matching by stash-box ID, then canonical name, then alias) so local tag names are never sent to StashDB or TPDB.
- **Optional fingerprint matching (`cts_needs_match`)**: Optionally match primary Stash scenes that lack a stash-box ID against missing scenes by file fingerprint (`oshash`, `md5`, `phash` with Hamming distance ≤ 4 and duration tolerance), tagging matches with `cts_needs_match` on your primary Stash for easy review while still creating them in missing Stash, and automatically removing `cts_needs_match` once matched to a stash-box ID (`tagUnmatchedByFingerprint`, disabled by default).

## Setting up a second (or a third) Stash instance

These instructions are for Windows users which the majority of the users probably are.

Quick start:

1. Open a PowerShell
2. `mkdir C:\Stash_Missing_StashDB`
3. `cd C:\Stash_Missing_StashDB`
4. `& stash-win.exe --config C:\Stash_Missing_StashDB\config.yml --port 9998`
5. Open http://localhost:9998
6. Complete first time set up
7. Set up credentials by setting username and password. This is required for setting up API key.
8. Create an API key which will be used in the Configuration section.

### Troubleshooting

```
&: The term 'stash-win.exe' is not recognized as a name of a cmdlet, function, script file, or executable program.
Check the spelling of the name, or if a path was included, verify that the path is correct and try again.
```

Your stash-win.exe is somewhere that PowerShell cannot find it from. Please find it for example with Windows Explorer and copy the full path to it by right-clicking on stash-win.exe and clicking Copy Path. After that adjust the command to: `& C:\some\full\path\stash-win.exe --config C:\Stash_Missing_StashDB\config.yml --port 9998`

```
ERRO[2024-08-23 05:16:19] http server error: listen tcp 0.0.0.0:9999: bind: Only one usage of each socket address (protocol/network address/port) is normally permitted.
```

In this case your selected port was already being used. Choose another one such as 9997 and try again.

## Configuration

All configuration is done in Plugins settings in your primary Stash.

Required configuration values:

- At least one missing Stash source:
  - **StashDB - Missing Stash URL** & **StashDB - Missing Stash API key**
  - **TPDB - Missing Stash URL** & **TPDB - Missing Stash API key**
- **Selection tags (performers, studios, and parent tags)** (`performerTags` key)
  - Comma-separated tag names selecting what to complete: performers and studios tagged with any of these tags, plus child tags under any of these tags. (Required for **Performers**, **Studios**, and **Tags** tasks; optional for **Remove Newly-Added Scenes**.)

Optional configuration values:

- **Exclude scenes with tags**
  - Comma-separated tags of scenes to exclude from processing (e.g., `Compilation`).
- **Enable scene hooks**
  - Automatically remove missing scenes from missing Stash instances when matching scenes are created or updated in your main Stash (requires uncommenting the `hooks` block in `CompleteTheStash.yml`; adds a few seconds per scene update).
- **Record scene provenance**
  - Record why each missing scene exists via `cts_performer`/`cts_studio`/`cts_tag` tags, custom fields, and a prepended description header (defaults to enabled when unset).
- **Tag unmatched scenes by fingerprint**
  - Match primary Stash scenes without a stash-box ID against missing scenes by file fingerprint (`oshash`, `md5`, `phash`) and tag them with `cts_needs_match` on your primary Stash instance (`cts_needs_match` is removed automatically once a scene receives a stash-box ID; note existing cached StashDB scenes need **Clear StashDB Cache** or a periodic full resync before their fingerprints are populated).

## Usage

Run any of the plugin's tasks from **Settings → Tasks → CompleteTheStash** in your primary Stash:

- **Update All**: Run **Performers**, **Studios**, and **Tags** together, then prune orphaned scenes and remove newly-added scenes once at the end.
- **Performers**: Sync tagged performers and create their missing scenes.
- **Studios**: Create missing scenes for tagged studios and their stashbox sub-studios.
- **Tags**: Create missing scenes for child tags under configured selection tags.
- **Remove Newly-Added Scenes**: Incrementally check scenes added or updated in your main Stash since the last run and remove matching scenes from missing Stash (without hitting StashDB/TPDB).
- **Clear StashDB Cache**: Clear the local StashDB SQLite cache to force a full resync on the next run.

Optionally, you can enable hooks so missing scenes are removed immediately when added to your main Stash. However, due to Stash's plugin architecture, each hook starts a separate Python process and takes a few seconds, which can noticeably slow down batch imports/tagging — **Remove Newly-Added Scenes** is recommended instead for bulk workflows.

Hooks can be enabled by uncommenting the `hooks` block in `CompleteTheStash.yml` and toggling **Enable scene hooks**.

## Requirements for development

Running the plugin from VS Code during development reads sensitive values from .env file. This requires `python-dotenv`.

```
pip install -U python-dotenv
```

For development Python's pytest is used. You need to install it:

```
pip install -U pytest pytest-mock
```

You can tests like:

```
pytest
```

To run from Visual Studio Code with debugger

- with your actual local Stash, use launch.json.
- with E2E tests, debug E2E tests from Testing tab.

Both utilize .env file.

```
# For running with your actual local stash, following are required.
LOCAL_STASH_SCHEME=   #
LOCAL_STASH_HOST=
LOCAL_STASH_PORT=
LOCAL_STASH_API_KEY=

# For E2E tests, following are required.
STASH_BIN=            # Path to Stash binary
STASHDB_API_KEY=      # API key to StashDB, needed for E2E tests
TPDB_API_KEY=         # API key to TPDB, needed for E2E tests
```

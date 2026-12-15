# iPod Library Manager

Prepare a local music library for an iPod, keep source-version evidence, run silent audio diagnostics, and build separate ALAC/AAC profiles. This software does **not** sync, restore, erase, or patch an iPod database.

The tested native conversion and audit workflow requires macOS, Apple's `afconvert`, and Python 3.11 or newer. Node is recommended for current YouTube extraction. Source availability and anonymous Spotify access can change.

## Install

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
ipod-library --help
```

Or use `uv sync`/`uv run` if you prefer uv. Runtime collection data defaults to `./ipod-data`, separate from the installed package. Set `--data-root` or `IPOD_LIBRARY_DATA` to use another local directory. Keep it outside this source checkout when possible.

## Prepare a collection

Create `../my-ipod-data/playlists.txt` with one Spotify playlist or album URL per line. Put optional per-track local paths or direct HTTPS source URLs in `../my-ipod-data/sources.json`; keys are Spotify track IDs. These files are user configuration and must not be committed.

```sh
ipod-library --data-root ../my-ipod-data resolve
ipod-library --data-root ../my-ipod-data download --lossless-only --limit 3
ipod-library --data-root ../my-ipod-data retry --lossless-only --upgrade --youtube-after-lossless --watch --merge --workers 4
```

Lossless input is preferred. Optional YouTube fallback follows three recorded failed lossless passes. The source selector rejects obvious unrequested live/performance, playthrough, surround, soundfont and altered-arrangement sources. Archive sources that declare vinyl transfers, hybrid restoration, or compressed derivation are rejected. Artist/title/duration and metadata checks are useful filters; they do not authenticate a recording master or prove that a FLAC was never upconverted.

A compressed stream stays limited by its source quality when stored in ALAC. Bitrate settings cannot recover lost detail. Covers and song tags are embedded. Original source downloads and completed files are retained; retries stage results separately and publish completed tracks incrementally.

## Plan profiles and audit silently

```sh
ipod-library --data-root ../my-ipod-data plan
ipod-library --data-root ../my-ipod-data audit
ipod-library --data-root ../my-ipod-data profile --workers 4
ipod-library --data-root ../my-ipod-data track --port 8765
```

The profile planner uses explicit file genre tags, never artist guesses. FLAC/ALAC-input rock/progressive/metal or explicitly tagged R&B/Soul is retained as ALAC; other tracks use AAC-LC at 320 kbps. Files without current source-selection evidence remain in review. The source freeze, profile plan and source-QC plan are bound by SHA-256 so later collection changes cannot silently change a running plan.

The native profile converter writes to a separate `mixed-library/` directory. Input-library, output and plan paths must not overlap. It preserves song tags and artwork while keeping the new encoder's own delay/gapless metadata. Silent diagnostics decode full files with FFmpeg and Apple's decoder; they do not play audio or use a microphone. Lossless comparisons require identical decoded PCM; lossy codecs permit decoder rounding and bounded padding differences, while retaining both hashes as diagnostics. A native repair candidate is optional (`audit --repair-attempts 1`) and never replaces its source.

The tracker binds to loopback only. It reads local progress and has no device-write controls. Its acquisition panel distinguishes a live worker with a fresh heartbeat from stale status and existing-file references. Playlist membership counts come from the matching selected target; a recording available elsewhere on the device is shown separately.

## Device transfer

Use Music/Finder or another explicitly selected sync tool after reviewing the local results. Back up the existing device first. Test a small batch on the physical device before transferring a full collection. Passing Mac decoders is **not** proof that stock firmware will play every file. Nothing in this repository automatically imports into Music or writes to an attached iPod.

The acquisition profile targets 16-bit stereo ALAC at the input rate capped at 48 kHz. Stock-firmware behavior must be checked on the actual model. High-resolution sources are reduced to that profile; 44.1 kHz sources are not upsampled.

## Tests

```sh
python -m unittest discover -s tests -v
```

Native codec tests require macOS framework access. All test audio is synthetic and temporary. Tests do not require a Spotify login, browser cookies, a physical iPod, or real music files.

## Repository boundaries

Collection files, audio, caches, backups, runtime manifests, credentials and private playlist lists do not belong in this repository. No service credentials are bundled. License selection is pending. No LICENSE file is included, and this public source package is not presented as open-source licensed. Network downloads do not bypass DRM, authentication, or bot challenges.

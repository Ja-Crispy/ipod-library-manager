# Scope

One Python package and one command-line entry point wrap the reusable preparation, source checks, retries, silent diagnostics, profile conversion and read-only tracker.

All mutable collection data lives under a chosen local data root. The package contains no collection metadata, device backup, audio, account token, private playlist list, or device-database writer. Each command produces local files that can be reviewed before an external sync action.

The download parent alone publishes manifests. Workers stage independent track results. Source-version filters are separate from encoding checks: neither matching metadata nor a successful Mac decode proves original-master provenance or physical-device playback.

Supported native audit/profile environment: macOS with `afconvert`. Other systems may use the preparation components but have not been validated as complete replacements for the native workflow.

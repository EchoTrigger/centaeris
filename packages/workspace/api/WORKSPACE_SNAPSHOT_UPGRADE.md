# Upgrade to complete Workspace versions

This upgrade converts released per-file snapshots to standalone tar.zst archives. Existing frame and tar.zst snapshots continue to use their original bytes. An empty version still has no stored object.

1. Pause API admission and Runtime workers. Stop garbage collectors and other writers to the Workspace database and storage. Keep the database and snapshot storage mounted for the migration command.
2. Settle any active lifecycle lease for an affected Session. Complete or cancel active Runs whose Session still has a legacy head. Finish any pending cleanup still bound to the exact stopped allocation in an old preservation receipt. Use the old deployment's lifecycle controls to resolve those responsibilities.
3. Run the Workspace API's Django migrations with its normal PostgreSQL connection and storage settings. If migration reports a pending owner or missing bytes, leave writers paused, resolve the reported dependency, and rerun migrations. It can resume from Sessions whose whole versions already committed.
4. Start the matching API and Runtime. Verify that the current head restores and that any retained recovery checkpoint restores across the new download path, preserving paths, contents, executable bits, empty directories and links.

The upgrade hashes the original manifest against its exact registered key, checks ownership and physical file ranges, and verifies every archived file body. It syncs and installs the archive before atomically updating the head and publishing the historical backing mapping. Signed authorizations, original checkpoint descriptors and preservation receipts keep their issued identity. Reverting the binaries after new archive writes is unsupported.

When verification and the deployment's retention window are complete, run this command with the same database and snapshot storage configuration to list old standalone file objects and packs eligible for cleanup.

```sh
python manage.py gc_legacy_workspace_files
```

Add `--apply` to remove the reported legacy objects. The existing retention window is 30 days by default. The command accepts `--older-than-seconds` when the operator needs an explicitly chosen cutoff. Complete Workspace snapshots and their temporary storage remain under the normal Workspace snapshot collector.

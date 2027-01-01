# Upgrade to complete Workspace versions

> Historical migration procedure for [revision c306564a](https://github.com/EchoTrigger/centaeris/blob/c306564ab97a3f02417230ab156855dc10220f73/packages/workspace/api/WORKSPACE_SNAPSHOT_UPGRADE.md).
> For current installation and upgrade steps, follow [Self-hosted Workspace](../../../docs/workspace/operations/SelfHosting.md).

This upgrade converts released per-file snapshots to standalone tar.zst archives. Existing frame and tar.zst snapshots continue to use their original bytes. An empty version still has no stored object.

1. Pause admission of new Runs. Use the old release to complete or cancel active Runs on Sessions that still have a legacy head. Finish pending cleanup for allocations bound to a legacy preservation receipt.
2. Stop the API, Runtime workers, and garbage collectors. Wait for outstanding lifecycle leases on affected Sessions to settle or expire. Keep PostgreSQL and snapshot storage available to the migration command.
3. Run the Workspace API's Django migrations with its normal PostgreSQL connection and storage settings. If migration reports a pending owner or missing bytes, leave writers paused, resolve the reported dependency, and rerun migrations. It can resume from Sessions whose whole versions already committed.
4. Start the matching API, Runtime, host supervisor, execution helper, and GC. Keep the Runtime, API, and GC directory volume and pool identity aligned. Leave the pool empty for complete tar.zst versions. Verify that the current head restores and that any retained recovery checkpoint restores across the new download path, preserving paths, contents, executable bits, empty directories and links.

Before enabling a directory pool, verify its named volume shares the Docker
data root's XFS device with reflink and enforced project quotas. For native
versions, reflink isolates writes and Runtime checks the receipt and tree size.
PostgreSQL publishes versions and tracks references. A generated portable archive
hashes the file bodies and archive bytes it reads, and readers verify those
digests. XFS checks metadata. Silent file data corruption detection depends on
the deployed storage. See [directory version integrity](WORKSPACE_DIRECTORY_VERSIONS.md#integrity-and-reclamation).

The upgrade hashes the original manifest against its exact registered key, checks ownership and physical file ranges, and verifies every archived file body. It syncs and installs the archive before atomically updating the head and publishing the historical backing mapping. Signed authorizations, original checkpoint descriptors and preservation receipts keep their issued identity. Reverting the binaries after new archive writes is unsupported.

When verification and the deployment's retention window are complete, run this command with the same database and snapshot storage configuration to list old standalone file objects and packs eligible for cleanup.

```sh
python manage.py gc_legacy_workspace_files
```

Add `--apply` to remove the reported legacy objects. The existing retention window is 30 days by default. The command accepts `--older-than-seconds` when the operator needs an explicitly chosen cutoff. Complete Workspace snapshots and their temporary storage remain under the normal Workspace snapshot collector.

# Workspace directory versions

> Historical storage contract for [revision c306564a](https://github.com/EchoTrigger/centaeris/blob/c306564ab97a3f02417230ab156855dc10220f73/packages/workspace/api/WORKSPACE_DIRECTORY_VERSIONS.md).
> For new installations, leave `CENTAERIS_WORKSPACE_DIRECTORY_POOL` empty.
> During [upgrade](../../../docs/workspace/operations/SelfHosting.md#upgrade-an-existing-installation--升级已有实例), keep the original pool ID and named volume.
> The API and GC use them to read and reclaim existing `directoryV1` versions.

A workspace can use an independent writable XFS directory and immutable reflink versions. Docker overlay2 continues to own the container root. The host supervisor verifies the mounted subdirectory and applies the container's existing XFS project ID before user execution. The container root and its writable workspace share the signed storage limit. Version storage consumes its own blocks and quota accounting. A reflink may consume project budget without allocating an equivalent number of new physical blocks.

Set `CENTAERIS_WORKSPACE_DIRECTORY_POOL` to a stable, unique identifier of up to 64 lowercase ASCII letters, digits and hyphens. Leave it empty for full tar.zst versions. Compose mounts the same `workspace-directory` named volume at `/var/lib/centaeris-workspace-directory` in Runtime, API, and GC. Startup confirms the host daemon sees the same volume on the Docker data root's XFS device, project quota enforcement is active, and reflink succeeds. Use one directory-controlling Runtime process per pool. The process uses four file synchronization workers per workspace and shares 32 synchronization permits across publication and restore on each device.

A quiescent capture clones supported nodes into a private staging tree. After synchronizing the files and directories, Runtime installs the tree and sends its sealed receipt. PostgreSQL uses the existing execution lease and generation checks to advance the workspace head. A restore on the same pool clones into an independent writable tree, including when the caller restores a version into a separate execution. The recovery gate keeps user execution outside a partial restore.

The API returns a complete tar.zst to a Runtime without access to the source pool. It durably installs that archive in the platform snapshot store on first transfer. The new representation binds the original receipt and includes its own byte digest and length. A remote Runtime can continue saving and restoring full archives using the same API. A platform API instance accepts native writes from its configured pool. A second native writer pool requires its own placement configuration and routing.

## Publication generation

The Session generation increases once for each accepted head publication.
The generation fences concurrent writers and binds recovery to a committed
head. A read-only Run can advance the head when final capture or stopped
preservation publishes another version with equivalent content.

A new allocation can publish a different directory receipt even when the
paths, bodies and portable metadata match the previous version. A stopped
instance may publish the same archive bytes under a new generation to bind
its exact allocation to the durable preservation proof. Replays of an
accepted publication retain its recorded generation. Compare file paths,
bodies, executable bits, directories and literal symlink targets to establish
content equality.

A second archive retains another full compressed object until collection.
A second directory version retains another receipt, tree and filesystem
metadata. Reflink allows versions to share physical blocks while each version
consumes logical quota. A portable export adds a full archive for that receipt.

## Integrity and reclamation

- On the same pool, XFS reflink isolates writes between versions and restored trees. Runtime validates the version receipt and the restored tree's size and node count. PostgreSQL publishes the head atomically and tracks recovery references.
- On first cross-pool export, API computes a digest for each file body and for the full tar.zst archive. Transfer and restore verify the appropriate archive and file digests. An archive digest describes the contents read when the archive was generated.
- XFS verifies filesystem metadata. Detection of silent file data corruption depends on the deployed storage's end-to-end data integrity features. A directory receipt binds version identity and size. It carries no per-file data digest.

The normal Compose GC process reclaims expired versions after the head and
recovery references no longer select them. Active readers pin their directory
versions. GC keeps shared physical versions while any live receipt still refers
to them and removes the portable copy with its own receipt. Interrupted directory
deletion resumes from a detached path. PostgreSQL records cleanup claims and
their lease expiry so a restarted GC can finish an interrupted attempt.

Keep the prior workspace data volume mounted during upgrade. Complete [the legacy snapshot migration](WORKSPACE_SNAPSHOT_UPGRADE.md) before enabling the new Runtime. Preserve both the directory volume and platform snapshot store when a Session can still reference versions from them. Retain the original pool until required archives have been materialized and verified.

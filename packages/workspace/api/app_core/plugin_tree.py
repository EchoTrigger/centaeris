"""Canonical bytes for activation, static inspection and guest commands."""
from hashlib import sha256

from .plugin_catalog import _read_plugin_metadata, _require_resource_path, plugin_package_root
from .plugin_install_source import (
    MAX_PLUGIN_ARCHIVE_ENTRIES, MAX_PLUGIN_ARCHIVE_EXPANDED_BYTES, MAX_PLUGIN_ARCHIVE_FILE_BYTES,
)


def _hash_file(digest, name, data):
    for field in (name.encode(), data):
        digest.update(len(field).to_bytes(8, "big"))
        digest.update(field)


def plugin_files(root):
    """Yield bounded regular files in the canonical tree digest order."""
    files = {}
    for path in root.rglob("*"):
        if path.is_symlink() or not path.resolve(strict=True).is_relative_to(root):
            raise ValueError("invalid plugin path")
        if path.is_dir():
            continue
        if not path.is_file() or len(files) >= MAX_PLUGIN_ARCHIVE_ENTRIES:
            raise ValueError("invalid plugin tree")
        name = path.relative_to(root).as_posix()
        _require_resource_path(name)
        files[name] = path
    budget = MAX_PLUGIN_ARCHIVE_EXPANDED_BYTES
    for name, path in sorted(files.items()):
        data = _read_plugin_metadata(path, min(budget, MAX_PLUGIN_ARCHIVE_FILE_BYTES))
        budget -= len(data)
        yield name, data


def tree_hash():
    return sha256(b"centaeris.plugin.tree.v1\0")


def measure_tree(root, resources, select):
    tree = tree_hash()
    selected = {}
    hashes = {path: tree_hash() for path in resources}
    found = set()
    for name, data in plugin_files(root):
        _hash_file(tree, name, data)
        if select(name):
            selected[name] = data
        # A file contributes to each declared parent directory and its own declaration.
        current = name
        while current and hashes:
            if current in hashes:
                found.add(current)
                _hash_file(hashes[current], name, data)
            current = current.rpartition("/")[0]
    if found != hashes.keys():
        raise ValueError("missing plugin resource")
    return ("sha256:" + tree.hexdigest(),
            {name: "sha256:" + digest.hexdigest() for name, digest in hashes.items()}, selected)


def verified_files(package, select, resources=()):
    """Only return bytes covered by this exact activation."""
    expected = {item["path"]: item["digest"] for item in resources}
    digest, actual, selected = measure_tree(plugin_package_root(package), expected, select)
    if digest != package["packageDigest"] or expected != actual:
        raise ValueError("plugin package changed")
    return selected

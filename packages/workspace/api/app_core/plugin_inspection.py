"""Inspect inert declarations. Never start a tool or contact a provider during installation."""
from pathlib import Path
import re

from django.conf import settings

from .chat_local_plugins import _path, hook_handlers
from .chat_mcp import _servers
from .plugin_catalog import (
    MAX_PLUGIN_METADATA_BYTES, PLUGIN_ACTIVATION_SCHEMA, _read_plugin_metadata,
    _require_resource_path, activation_digest, plugin_document, plugin_interface, validate_plugin_activation,
)
from .plugin_install_source import PLUGIN_MANIFEST_PATH
from .plugin_tree import measure_tree, verified_files
from .workspace_skills import plugin_skills, skill_roots


def request_plugin_inspection(package_path):
    if not isinstance(package_path, str) or not re.fullmatch(r"\.upload-[0-9a-f]{32}/package", package_path):
        raise ValueError("plugin_inspection_path_invalid")
    root = Path(settings.PLUGIN_CATALOG_ROOT).resolve(strict=True)
    package = root / package_path
    for parent in (package.parent, package):
        if parent.is_symlink() or not parent.is_dir() or parent.resolve(strict=True) != parent:
            raise ValueError("plugin_inspection_path_invalid")
    return inspect_package(package)


def inspect_package(root):
    try:
        package = _snapshot(root)
        for _, server in _servers(package, root=root):
            if server["transport"]["type"] == "stdio":
                _path(server["transport"])
        list(hook_handlers(package, root=root))
        return package
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        raise ValueError("plugin_package_invalid") from exc


def _snapshot(root):
    path = root / PLUGIN_MANIFEST_PATH
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
        raise ValueError("invalid plugin manifest")
    raw = _read_plugin_metadata(path, MAX_PLUGIN_METADATA_BYTES)
    manifest = plugin_document(raw)
    package = {"name": manifest["name"], "version": manifest["version"]}
    plugin_interface(manifest, package)
    paths = manifest.get("paths", {})
    kinds = ("skills", "cli", "mcpServers", "hooks")
    if not isinstance(paths, dict) or set(paths) - {*kinds, "apps"} or paths.get("apps", []) != []:
        raise ValueError("invalid plugin paths")
    resources = set()
    for kind in kinds:
        names = paths.get(kind, [])
        if not isinstance(names, list) or len(set(names)) != len(names):
            raise ValueError("invalid plugin resources")
        for name in names:
            _require_resource_path(name)
            entry = root / name
            if not entry.is_file() and not (kind == "skills" and entry.is_dir()):
                raise ValueError("plugin resource missing")
            resources.add(name)

    key = PLUGIN_MANIFEST_PATH.as_posix()
    roots = set(paths.get("skills", []))
    digest, hashes, selected = measure_tree(root, resources, lambda name: name == key or skill_roots(name, roots))
    if selected.get(key) != raw:
        raise ValueError("plugin manifest changed")
    package["packageDigest"] = digest
    for kind in kinds:
        package[kind] = [{"path": name, "digest": hashes[name]}
                         for name in sorted(paths.get(kind, []))]
    validate_plugin_activation({"schema": PLUGIN_ACTIVATION_SCHEMA, "packages": [package],
                                "digest": activation_digest([package])})
    # Reject malformed skills before enabling the package for all members.
    for _ in plugin_skills(package, selected):
        pass
    return package


def request_workspace_hook_catalog(catalog):
    validate_plugin_activation(catalog)
    plugins = []
    for package in catalog["packages"]:
        verified_files(package, lambda _: False)
        hooks = [{"id": h["id"], "event": h["event"], "matcher": h.get("matcher"),
                  "timeoutMs": h.get("timeoutMs", 5000)} for h in hook_handlers(package)]
        plugins.append({"pluginName": package["name"], "hooks": sorted(hooks, key=lambda h: h["id"])})
    return {"schema": "workspace.hook.catalog.result.v1", "plugins": plugins}

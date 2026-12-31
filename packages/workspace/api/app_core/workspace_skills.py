"""Read system and enabled plugin skills without exposing host paths."""
from pathlib import Path, PurePosixPath
import re

from .plugin_catalog import _is_lower_kebab, _read_plugin_metadata, validate_plugin_activation
from .plugin_tree import verified_files


MAX_SKILL_BYTES = 512 * 1024


def _frontmatter(content):
    """The skill format permits scalar fields, folded blocks and a list of tool names."""
    lines = content.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("missing skill frontmatter")
    fields = {}
    i = 1
    while i < len(lines):
        line = lines[i]
        i += 1
        if line.strip() == "---":
            return fields
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if not sep or not key or line[0].isspace() or key in fields:
            raise ValueError("invalid skill field")
        if value in ("", ">", ">-", "|", "|-"):
            block = []
            while i < len(lines) and lines[i].startswith((" ", "\t")):
                block.append(lines[i].strip())
                i += 1
            if not value:
                value = ",".join(row[1:].strip() for row in block if row.startswith("-"))
            else:
                value = (" " if value.startswith(">") else "\n").join(block)
        elif len(value) >= 2 and value[0] in ("'", '"') and value[-1] == value[0]:
            value = value[1:-1]
        fields[key] = value
    raise ValueError("unterminated skill frontmatter")


def _skill(source, parent, data):
    if len(data) > MAX_SKILL_BYTES:
        raise ValueError("skill too large")
    content = data.decode()
    fields = _frontmatter(content)
    name = fields.get("name", "")
    description = fields.get("description", "")
    disabled = fields.get("disable-model-invocation", "false").lower()
    if (name != parent or not _is_lower_kebab(name)
            or not description.strip() or len(description) > 1024 or disabled not in ("true", "false")):
        raise ValueError("invalid skill declaration")
    tools = re.split(r"[,\s]+", fields.get("allowed-tools", "").strip("[]"))
    summary = {"skillId": f"{source}:{name}", "name": name, "description": description,
               "enabled": True, "allowImplicitInvocation": disabled == "false",
               "allowedTools": sorted({t.strip("'\"") for t in tools} - {""})}
    return summary, content


def _system_skills():
    installed = Path("/opt/centaeris/system-skills")
    if installed.is_dir():
        directories = list(installed.iterdir())
    else:
        repo = Path(__file__).resolve().parents[4]
        directories = [*(repo / "skills/system").iterdir(), repo / "system-skills/inline-visualizations"]
    for directory in sorted(directories, key=lambda entry: entry.name):
        path = directory / "SKILL.md"
        if directory.is_symlink() or path.is_symlink():
            raise ValueError("invalid system skill path")
        if path.is_file():
            yield _skill("centaeris-workspace-system-skills", directory.name,
                         _read_plugin_metadata(path, MAX_SKILL_BYTES))


def skill_roots(name, roots):
    """An explicit skill file, or SKILL.md directly inside a child of a declared directory."""
    path = PurePosixPath(name)
    keys = [name]
    if path.name == "SKILL.md":
        keys.append(path.parent.parent.as_posix())
    return [key for key in keys if key in roots]


def plugin_skills(package, files):
    roots = {entry["path"]: i for i, entry in enumerate(package["skills"])}
    for name, data in files.items():
        for key in skill_roots(name, roots):
            source = f"plugin-{package['name']}-{roots[key]}"
            yield _skill(source, PurePosixPath(name).parent.name, data)


def _skills(catalog):
    validate_plugin_activation(catalog)
    try:
        yield from _system_skills()
        for package in catalog["packages"]:
            roots = {entry["path"] for entry in package["skills"]}
            if roots:
                files = verified_files(package, lambda name: skill_roots(name, roots), package["skills"])
                yield from plugin_skills(package, files)
    except OSError as error:
        raise ValueError("skill unavailable") from error


def request_workspace_skill_catalog(catalog):
    skills = [skill for skill, _ in _skills(catalog)]
    skills.sort(key=lambda skill: tuple(skill["skillId"].split(":")))
    return {"schema": "workspace.skill.catalog.result.v1", "skills": skills}


def request_workspace_skill_detail(catalog, skill_id):
    for skill, content in _skills(catalog):
        if skill["skillId"] == skill_id:
            return {"schema": "workspace.skill.detail.result.v1", "skill": skill, "content": content}
    raise LookupError("skill_not_found")

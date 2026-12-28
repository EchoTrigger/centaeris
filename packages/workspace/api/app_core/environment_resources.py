"""Deployment defaults and the existing environment resource transport contract."""
from django.conf import settings


RESOURCE_FIELDS = frozenset({"cpuMilli", "memoryBytes", "pidsLimit", "workspaceBytes", "storageBytes"})
MAX_RESOURCE_COUNT = 2**32 - 1
MAX_RESOURCE_BYTES = 2**64 - 1


def validate_environment_resources(value):
    if not isinstance(value, dict) or set(value) != RESOURCE_FIELDS:
        raise ValueError("environment profile resources fields mismatch")
    for field, number in value.items():
        maximum = MAX_RESOURCE_COUNT if field in {"cpuMilli", "pidsLimit"} else MAX_RESOURCE_BYTES
        if type(number) is not int or number <= 0:
            raise ValueError("environment profile resources must be positive integers")
        if number > maximum:
            raise ValueError(f"environment profile resources.{field} exceeds transport range")


def managed_environment_resources():
    resources = {
        "cpuMilli": 2000,
        "memoryBytes": 8 * 1024**3,
        "pidsLimit": settings.SANDBOX_PIDS_LIMIT,
        "workspaceBytes": 10 * 1024**3,
        "storageBytes": 10 * 1024**3,
    }
    validate_environment_resources(resources)
    return resources


def default_environment_resources():
    """Deployment values used by migration 0056 and isolated acceptance fixtures."""
    resources = {"cpuMilli": settings.SANDBOX_CPU_MILLI,
        "memoryBytes": settings.SANDBOX_MEMORY_BYTES, "pidsLimit": settings.SANDBOX_PIDS_LIMIT,
        "workspaceBytes": settings.SANDBOX_WORKSPACE_BYTES, "storageBytes": settings.SANDBOX_WORKSPACE_BYTES}
    validate_environment_resources(resources)
    return resources

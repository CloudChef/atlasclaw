# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""Manifest-driven activation rules for provider packages."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping


@lru_cache(maxsize=128)
def _manifest_activation(manifest_name: str, modified_ns: int) -> tuple[bool, str]:
    """Cache manifest activation metadata by path and modification time."""
    del modified_ns
    manifest_path = Path(manifest_name)
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False, manifest_path.parent.name.lower()
    if not isinstance(manifest, Mapping):
        return False, manifest_path.parent.name.lower()
    catalog = manifest.get("catalog", {})
    requires_entry = bool(catalog.get("requires_config_entry", False)) if isinstance(catalog, Mapping) else False
    provider_type = str(manifest.get("provider_type") or manifest_path.parent.name).strip().lower()
    return requires_entry, provider_type


def provider_requires_config_entry(provider_dir: Path) -> tuple[bool, str]:
    """Read cached activation metadata without importing provider code."""
    manifest_path = Path(provider_dir) / "provider.schema.json"
    try:
        modified_ns = manifest_path.stat().st_mtime_ns
    except OSError:
        modified_ns = 0
    return _manifest_activation(str(manifest_path), modified_ns)


def provider_is_configured(
    provider_dir: Path,
    service_providers: Mapping[str, Any] | None,
) -> bool:
    """Check explicit JSON config presence for providers declaring the opt-in flag."""
    requires_entry, provider_type = provider_requires_config_entry(provider_dir)
    if not requires_entry:
        return True
    if not isinstance(service_providers, Mapping):
        return False
    instances = next(
        (value for key, value in service_providers.items() if str(key).strip().lower() == provider_type),
        None,
    )
    if not isinstance(instances, Mapping):
        return False
    return any(
        isinstance(instance_name, str) and bool(instance_name.strip()) and isinstance(value, Mapping)
        for instance_name, value in instances.items()
    )


def filter_unconfigured_opt_in_providers(
    instances: Mapping[str, Any],
    service_providers: Mapping[str, Any] | None,
    providers_root: Path,
) -> dict[str, Any]:
    """Remove DB/runtime buckets for manifest-opted providers lacking JSON entries."""
    root = Path(providers_root)
    if not root.is_dir():
        return dict(instances)
    blocked: set[str] = set()
    for provider_dir in root.iterdir():
        if not provider_dir.is_dir():
            continue
        requires_entry, provider_type = provider_requires_config_entry(provider_dir)
        if requires_entry and not provider_is_configured(provider_dir, service_providers):
            blocked.add(provider_type)
    return {
        provider_type: value
        for provider_type, value in instances.items()
        if str(provider_type).strip().lower() not in blocked
    }

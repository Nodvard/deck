"""Aktionsarten eines Servers und ihre erlaubten Felder, gemeinsam für die Server-Route und das Gate."""

from __future__ import annotations

from typing import Any

from nodvard_sdk import ActionSpec, HostProvider

from ..models import Host


async def provider_action_specs(host: Host) -> list[ActionSpec]:
    from ..ext.runtime import get_extension_runtime

    if host.provider_ext_id is None:
        return []
    provider = get_extension_runtime().capabilities.provided_by(HostProvider, host.provider_ext_id)
    if provider is None:
        return []
    return [spec for spec in await provider.host_actions(host.provider_ref) if spec.host_bound]


def _named_fields(schema: Any) -> set[str]:  # noqa: ANN401 - jedes Schema eines Moduls
    if not isinstance(schema, dict):
        return set()
    properties, required = schema.get("properties"), schema.get("required")
    named = set(properties) if isinstance(properties, dict) else set()
    if isinstance(required, list):
        named.update(key for key in required if isinstance(key, str))
    for keyword in ("allOf", "anyOf", "oneOf"):
        branches = schema.get(keyword)
        for branch in branches if isinstance(branches, list) else []:
            named |= _named_fields(branch)
    return named


def undeclared_field(payload: dict[str, Any], spec: ActionSpec) -> str | None:
    """Das erste Feld, das weder `params_schema` noch `command_field` nennt; `None`, wenn das Schema weitere erlaubt."""
    schema = spec.params_schema or {}
    extra = schema.get("additionalProperties")
    if extra is True or isinstance(extra, dict):
        return None
    named = _named_fields(schema)
    return next((key for key in payload if key != spec.command_field and key not in named), None)

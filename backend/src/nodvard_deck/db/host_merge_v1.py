"""Zusammenführung und Rückweg für Server-Zuordnungen."""

from __future__ import annotations

import ipaddress
import json
from collections.abc import Collection
from datetime import UTC, datetime

import sqlalchemy as sa
from nodvard_sdk._system_warning_settings import AlarmRulesIn, valid_temp_limit
from pydantic import ValidationError

from ..core.ssh_identity import ssh_identity


def normalize_address(value: str) -> str:
    value = value.strip().lower().removesuffix(".")
    try:
        return ipaddress.ip_address(value).compressed
    except ValueError:
        return value


def _key(table, row):
    return {column.name: row[column.name] for column in table.primary_key}


def _where(table, values):
    return sa.and_(*(table.c[name] == value for name, value in values.items()))


def _values(table, values):
    return {
        name: datetime.fromisoformat(value) if isinstance(table.c[name].type, sa.DateTime) and isinstance(value, str) else value
        for name, value in values.items()
    }


def _realtime_order(row) -> tuple[datetime, bool]:
    state = row["data"] or {}
    try:
        changed = datetime.fromisoformat(state.get("changed_at", ""))
    except (TypeError, ValueError):
        changed = row["updated_at"]
    return changed if changed.tzinfo else changed.replace(tzinfo=UTC), bool(state.get("enabled"))


def _confirmed_realtime_endpoint(state: dict) -> str | None:
    identity = state.get("ssh_identity")
    if not isinstance(identity, str):
        return None
    # Der erste Teil der gebundenen SSH-Kennung beschreibt den Server unabhängig vom Zugang.
    endpoint, _, login = identity.partition(".")
    return endpoint if login else None


def _system_host_settings(connection, table, key: str) -> tuple[dict, dict]:
    settings = connection.scalar(sa.select(table.c.settings).where(table.c.id == "system"))
    if not isinstance(settings, dict):
        return {}, {}
    by_host = settings.get(key)
    return settings, by_host if isinstance(by_host, dict) else {}


def _merge_alarm_rules(connection, table, source_id: str, host_id: str) -> dict | None:
    settings, by_host = _system_host_settings(connection, table, "warn_metric_by_host")
    source_rules = by_host.get(source_id)
    if not isinstance(source_rules, dict):
        return None
    before = {key: by_host[key] for key in (source_id, host_id) if key in by_host}
    target_before = by_host.get(host_id)
    target_rules = target_before if isinstance(target_before, dict) else {}
    imported = {}
    for metric, rule in source_rules.items():
        if metric in target_rules:
            continue
        try:
            AlarmRulesIn(rules={metric: rule})
        except ValidationError:
            continue
        imported[metric] = rule
    merged = dict(by_host)
    del merged[source_id]
    if imported or not source_rules:
        merged[host_id] = {**imported, **target_rules}
    connection.execute(table.update().where(table.c.id == "system").values(
        settings={**settings, "warn_metric_by_host": merged},
    ))
    return {"table": table.name, "alarm_rules_before": before, "alarm_rules_imported": list(imported)}


def _merge_temp_limit(connection, table, source_id: str, host_id: str) -> dict | None:
    settings, by_host = _system_host_settings(connection, table, "warn_temp_by_host")
    if source_id not in by_host:
        return None
    before = {key: by_host[key] for key in (source_id, host_id) if key in by_host}
    merged = dict(by_host)
    source_limit = merged.pop(source_id)
    imported = valid_temp_limit(source_limit) and not valid_temp_limit(merged.get(host_id))
    if imported:
        merged[host_id] = source_limit
    connection.execute(table.update().where(table.c.id == "system").values(
        settings={**settings, "warn_temp_by_host": merged},
    ))
    return {"table": table.name, "temp_limits_before": before, "temp_limit_imported": imported}


def merge_matches(
    connection, identities: dict[str, list[str]] | None = None, *, excluded_host_ids: Collection[str] = (),
) -> dict[str, str]:
    schema = sa.MetaData()
    schema.reflect(connection)
    hosts = schema.tables["hosts"]
    journal = schema.tables["host_merges"]
    rows = [
        row for row in connection.execute(sa.select(hosts).order_by(hosts.c.id)).mappings()
        if not (row["metadata"] or {}).get("gone_since")
    ]
    manual = [row for row in rows if row["provider_ext_id"] is None and row["id"] not in excluded_host_ids]
    discovered = [row for row in rows if row["provider_ext_id"] is not None]
    addresses = {}
    for row in discovered:
        values = identities.get(row["id"], []) if identities is not None else (row["metadata"] or {}).get("identity_addresses", [])
        addresses[row["id"]] = {normalize_address(value) for value in values if isinstance(value, str) and value.strip()}
    matches = {}
    for host in manual:
        address = normalize_address(host["address"])
        if not address:
            continue
        candidates = [row for row in discovered if address in addresses[row["id"]]]
        if len(candidates) == 1:
            matches[host["id"]] = candidates[0]
    merged = {}
    for host in manual:
        source = matches.get(host["id"])
        if source is None or sum(row["id"] == source["id"] for row in matches.values()) != 1:
            continue
        if connection.execute(sa.select(journal.c.source_id).where(journal.c.host_id == source["id"])).first():
            continue
        actions = schema.tables.get("actions")
        if actions is not None and connection.execute(sa.select(actions.c.id).where(
            actions.c.host_id.in_([host["id"], source["id"]]), actions.c.status == "executing",
        )).first():
            continue
        settings = schema.tables["settings"]
        if connection.execute(sa.select(settings.c.key).where(
            settings.c.key == "ssh.host_key_confirm_required", settings.c.scope == "host",
            settings.c.user_id == host["id"],
        )).first():
            continue
        known_hosts = schema.tables["known_hosts"]
        keys = {host["id"]: [], source["id"]: []}
        for row in connection.execute(sa.select(known_hosts).where(
            known_hosts.c.host_id.in_([host["id"], source["id"]]),
        )).mappings():
            keys[row["host_id"]].append((row["key_type"], row["fingerprint"]))
        # Ein Schlüssel der Quelle, den der von Hand angelegte Server nicht schon kennt, würde sonst ungeprüft übernommen.
        if set(keys[source["id"]]) - set(keys[host["id"]]):
            continue
        credentials = schema.tables["host_credentials"]
        default_credentials = sa.select(credentials.c.username, credentials.c.port, credentials.c.id).where(
            credentials.c.is_default.is_(True),
        )
        target_credential = connection.execute(default_credentials.where(
            credentials.c.host_id == host["id"],
        )).first()
        same_realtime_route = False
        same_confirmed_endpoint = False
        baselines = schema.tables.get("ext_nexus_soc_baselines")
        if baselines is not None:
            source_state_id, target_state_id = f"{source['id']}:realtime", f"{host['id']}:realtime"
            states = dict(connection.execute(sa.select(baselines.c.id, baselines.c.data).where(
                baselines.c.id.in_([source_state_id, target_state_id]),
            )).all())
            realtime = states.get(source_state_id) or {}
            if realtime:
                target_realtime = states.get(target_state_id) or {}
                endpoint = _confirmed_realtime_endpoint(realtime)
                same_confirmed_endpoint = endpoint is not None and endpoint == _confirmed_realtime_endpoint(target_realtime)
                source_credential = connection.execute(default_credentials.where(
                    credentials.c.host_id == source["id"],
                )).first()
                different_port = (
                    target_credential is not None and source_credential is not None
                    and target_credential.port != source_credential.port
                )
                same_realtime_route = not different_port and (
                    normalize_address(source["address"]) == normalize_address(host["address"])
                )
                if realtime.get("enabled"):
                    credential = target_credential or source_credential
                    identity = realtime.get("ssh_identity")
                    keeps_realtime_target = source_credential is not None and target_credential is None
                    if identity:
                        keeps_realtime_target = credential is not None and identity == ssh_identity(
                            host["address"], (credential.username, credential.port, credential.id), dict(keys[host["id"]]),
                        )
                    if not keeps_realtime_target or not same_realtime_route or (
                        target_realtime and not same_confirmed_endpoint
                    ):
                        continue
        changes = []
        for table in schema.sorted_tables:
            if table.name == "host_merges":
                continue
            if "host_id" in table.c:
                column, condition = "host_id", table.c.host_id == source["id"]
            elif table.name == "settings":
                column = "user_id"
                condition = sa.and_(table.c.scope == "host", table.c.user_id == source["id"])
            elif table.name == "secret_usages":
                column = "consumer_id"
                condition = sa.and_(table.c.consumer_type == "host", table.c.consumer_id == source["id"])
            else:
                continue
            for row in connection.execute(sa.select(table).where(condition)).mappings():
                old_key = _key(table, row)
                values = {column: host["id"]}
                if table.name == "host_credentials" and target_credential is not None:
                    values["is_default"] = False
                if "id" in old_key and "kind" in table.c and row["id"] == f"{source['id']}:{row['kind']}":
                    values["id"] = f"{host['id']}:{row['kind']}"
                new_key = {name: values.get(name, value) for name, value in old_key.items()}
                collision = new_key != old_key and connection.execute(
                    sa.select(table).where(_where(table, new_key))
                ).mappings().first()
                if table.name == "known_hosts":
                    collision = connection.execute(sa.select(table).where(
                        table.c.host_id == host["id"], table.c.key_type == row["key_type"],
                        table.c.fingerprint == row["fingerprint"],
                    )).first()
                if table is baselines and row["kind"] == "realtime":
                    if not same_realtime_route:
                        changes.append({"table": table.name, "deleted": dict(row)})
                        connection.execute(table.delete().where(_where(table, old_key)))
                        continue
                    if collision and (
                        not collision["data"] or (same_confirmed_endpoint and _realtime_order(row) > _realtime_order(collision))
                    ):
                        values_to_keep = {name: row[name] for name in ("data", "updated_at")}
                        changes.append({"table": table.name, "key": new_key,
                                        "before": {name: collision[name] for name in values_to_keep}})
                        connection.execute(table.update().where(_where(table, new_key)).values(**values_to_keep))
                if collision:
                    if table is baselines and row["kind"] == "pentest_tool_excludes":
                        # Die übernommenen Funde bleiben durch beide Ausnahmelisten rückgängig zu machen.
                        target_data = collision["data"] or {}
                        source_data = row["data"] or {}
                        target_folders = target_data.get("folders") or []
                        folders = list(dict.fromkeys([*target_folders, *(source_data.get("folders") or [])]))
                        checked = dict(target_data.get("checked") or {})
                        for folder, identities in (source_data.get("checked") or {}).items():
                            checked[folder] = list(dict.fromkeys([*checked.get(folder, []), *identities]))
                        data = {**target_data, "folders": folders}
                        if checked:
                            data["checked"] = checked
                        if data != target_data:
                            changes.append({"table": table.name, "key": new_key, "before": {"data": collision["data"]}})
                            connection.execute(table.update().where(_where(table, new_key)).values(data=data))
                    changes.append({"table": table.name, "deleted": dict(row)})
                    connection.execute(table.delete().where(_where(table, old_key)))
                else:
                    changes.append({"table": table.name, "key": new_key, "before": {name: row[name] for name in values}})
                    connection.execute(table.update().where(_where(table, old_key)).values(**values))
        jobs = schema.tables.get("jobs")
        if jobs is not None:
            for row in connection.execute(sa.select(jobs)).mappings():
                if (row["target"] or {}).get("host_id") == source["id"]:
                    key = _key(jobs, row)
                    changes.append({"table": jobs.name, "key": key, "before": {"target": row["target"]}})
                    connection.execute(jobs.update().where(_where(jobs, key)).values(
                        target={**row["target"], "host_id": host["id"]},
                    ))
        extensions = schema.tables.get("extensions")
        if extensions is not None:
            for merge_settings in (_merge_alarm_rules, _merge_temp_limit):
                change = merge_settings(connection, extensions, source["id"], host["id"])
                if change is not None:
                    changes.append(change)
        metadata = {**(host["metadata"] or {}), **(source["metadata"] or {})}
        for name in ("login_ok", "setup_run", "sudo_full_wanted"):
            if name in (host["metadata"] or {}):
                metadata[name] = host["metadata"][name]
        metadata["manual_entry"] = {name: host[name] for name in ("id", "name", "display_name", "address")}
        before = {name: host[name] for name in ("provider_ext_id", "provider_ref", "kind", "status", "metadata")}
        snapshot = json.loads(json.dumps({"host": before, "source": dict(source), "changes": changes}, default=str))
        connection.execute(journal.insert().values(source_id=source["id"], host_id=host["id"], snapshot=snapshot))
        connection.execute(hosts.delete().where(hosts.c.id == source["id"]))
        connection.execute(hosts.update().where(hosts.c.id == host["id"]).values(
            provider_ext_id=source["provider_ext_id"], provider_ref=source["provider_ref"],
            kind=source["kind"], status=source["status"], metadata=metadata,
        ))
        merged[source["id"]] = host["id"]
    return merged


def _restore_alarm_rules(connection, table, source_id: str, host_id: str, change: dict, edited: set[str]) -> None:
    before = change["alarm_rules_before"]
    settings, by_host = _system_host_settings(connection, table, "warn_metric_by_host")
    restored = {**by_host, source_id: before[source_id]}
    source_rules = before[source_id]
    target_before = before.get(host_id)
    target_rules = target_before if isinstance(target_before, dict) else {}
    imported = set(change.get("alarm_rules_imported", source_rules.keys() - target_rules.keys()))
    merged_rules = {**target_rules, **{metric: source_rules[metric] for metric in imported}}
    current = by_host.get(host_id)
    if not (imported & edited) and current == merged_rules:
        restored.pop(host_id)
        if host_id in before:
            restored[host_id] = target_before
    elif isinstance(current, dict):
        # Übernommene Regeln nur entfernen, solange sie seit der Zuordnung unverändert sind.
        restored[host_id] = {
            metric: rule for metric, rule in current.items()
            if metric not in imported or metric in edited or rule != source_rules[metric]
        }
    connection.execute(table.update().where(table.c.id == "system").values(
        settings={**settings, "warn_metric_by_host": restored},
    ))


def _restore_temp_limit(connection, table, source_id: str, host_id: str, change: dict, edited: bool) -> None:
    before = change["temp_limits_before"]
    settings, by_host = _system_host_settings(connection, table, "warn_temp_by_host")
    restored = {**by_host, source_id: before[source_id]}
    imported = change.get("temp_limit_imported", host_id not in before)
    if not edited and imported and restored.get(host_id) == before[source_id]:
        restored.pop(host_id, None)
        if host_id in before:
            restored[host_id] = before[host_id]
    connection.execute(table.update().where(table.c.id == "system").values(
        settings={**settings, "warn_temp_by_host": restored},
    ))


def restore_merges(connection) -> None:
    schema = sa.MetaData()
    schema.reflect(connection)
    hosts = schema.tables["hosts"]
    journal = schema.tables["host_merges"]
    for merge in connection.execute(sa.select(journal)).mappings():
        snapshot = merge["snapshot"]
        current = connection.execute(sa.select(hosts).where(hosts.c.id == merge["host_id"])).mappings().first()
        if current is None:
            continue
        connection.execute(hosts.update().where(hosts.c.id == merge["host_id"]).values(**_values(hosts, snapshot["host"])))
        connection.execute(hosts.insert().values(**_values(hosts, snapshot["source"])))
        for change in reversed(snapshot["changes"]):
            table = schema.tables.get(change["table"])
            if table is None:
                continue
            if "alarm_rules_before" in change:
                _restore_alarm_rules(
                    connection, table, merge["source_id"], merge["host_id"], change,
                    set(snapshot.get("alarm_rules_edited", ())),
                )
            elif "temp_limits_before" in change:
                _restore_temp_limit(
                    connection, table, merge["source_id"], merge["host_id"], change,
                    snapshot.get("temp_limit_edited", False),
                )
            elif "deleted" in change:
                connection.execute(table.insert().values(**_values(table, change["deleted"])))
            else:
                connection.execute(table.update().where(_where(table, _values(table, change["key"]))).values(
                    **_values(table, change["before"]),
                ))

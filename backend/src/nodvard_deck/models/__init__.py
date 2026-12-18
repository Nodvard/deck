"""Alle Kern-Modelle; der Import hier macht sie für Alembic sichtbar.

Tabellen von Erweiterungen liegen bei der Erweiterung (Präfix `ext_<id>_`, eigener Alembic-Zweig)."""

from __future__ import annotations

from ..db.base import Base
from .identity import ApiToken, RecoveryCode, RefreshToken, Role, RolePermission, User, user_roles
from .infra import (
    Host,
    HostCredential,
    HostGroup,
    HostMerge,
    HostTag,
    KnownHostKey,
    host_group_members,
)
from .platform import (
    ConnectorInstance,
    CustomApp,
    DailyNotificationMarker,
    DashboardLayout,
    ExtensionRecord,
    Job,
    JobRun,
    Notification,
    NotificationDelivery,
    Setting,
)
from .security import Action, ActionFlapHistory, AuditEntry, Secret, SecretUsage

__all__ = [
    "Base",
    "User", "Role", "RolePermission", "RefreshToken", "RecoveryCode", "ApiToken", "user_roles",
    "Host", "HostTag", "HostGroup", "HostMerge", "HostCredential", "KnownHostKey", "host_group_members",
    "Secret", "SecretUsage", "AuditEntry", "Action", "ActionFlapHistory",
    "ExtensionRecord", "ConnectorInstance", "CustomApp", "Job", "JobRun",
    "Notification", "NotificationDelivery", "DailyNotificationMarker", "Setting", "DashboardLayout",
]

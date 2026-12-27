# Bestandsaufnahme der Listen-APIs

Diese Datei ist die Bestandsliste. `backend/tests/test_grossmengen_guard.py` gleicht die erkannten Funktionskennungen mit den Fundstellen ab und prüft die Angaben zu Docker-Ereignissen gesondert. Andere Angaben zu Grenzen, Sortierung und Filtern sind nicht maschinell geprüft; allgemeine Angaben wie „Quelle oder stabiler Dienststand“, „keine“ und „keine Begrenzung“ sind ungeprüfte Platzhalter, sofern die Zeile keinen konkreten Codebezug oder Verhaltenstest nennt. Objektantworten werden konservativ erfasst, damit darin verpackte Listen nicht vom Funktionsnamen abhängen. Zusammengesetzte Widget-Antworten ohne eigenständige Listenroute werden bei ihren Zählern aufgeführt.

| Quelle | Route | Sortierung | Mengengrenze | Begrenzung | Zähler und Anzeige |
|---|---|---|---|---|---|
| `backend/src/nodvard_deck/api/v1/actions.py::list_actions` | `` | Quelle oder stabiler Dienststand | siehe Quelle | vor Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/apps.py::list_apps` | `` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/audit.py::list_audit` | `` | Quelle oder stabiler Dienststand | siehe Quelle | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/catalog.py::list_pages` | `/pages` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/catalog.py::list_widgets` | `/widgets` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/console.py::list_console_hosts` | `/console/hosts` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/dashboard.py::list_layouts` | `/layouts` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/extensions.py::list_extensions` | `` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/files.py::list_dir` | `/files/{source_id}/list` | Reihenfolge der Quelle oder fester Listenstand nach Typ und Name | Seitengröße der Quelle, bei `paged=true` für unpaginierte Quellen und Bots 500 | Quellenrechte bei jedem Abruf | `total`, `next_cursor`; Oberfläche zeigt Restbestand |
| `backend/src/nodvard_deck/api/v1/files.py::list_places` | `/files/places` | Quelle oder stabiler Dienststand | siehe Quelle | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/files.py::list_sources` | `/files/sources` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/files.py::search` | `/files/search` | Reihenfolge der Quellen | 200 Treffer je Quelle, höchstens 100.000 insgesamt | Quellenrechte, Auswahl und Arbeitsgrenzen | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/files.py::list_search` | `/files/search/page` | Quellenkennung, fester Ergebnisstand | 500 Treffer je Seite, höchstens 100.000 je Suche | Quellenrechte bei jedem Abruf, Arbeitsgrenzen beim ersten Abruf | `total`, `next_cursor`, `failed_sources`; Restbestand sichtbar |
| `backend/src/nodvard_deck/api/v1/host_access.py::list_host_requirements` | `/hosts/{host_id}/requirements` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/hosts.py::list_credentials` | `/hosts/{host_id}/credentials` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/hosts.py::list_groups` | `/host-groups` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/hosts.py::list_host_actions` | `/hosts/{host_id}/actions` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/hosts.py::list_host_tools` | `/hosts/{host_id}/tools` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/hosts.py::list_hosts` | `/hosts` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/hosts.py::list_known_host_keys` | `/hosts/{host_id}/known-hosts` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/jobs.py::list_job_runs` | `/jobs/{job_id}/runs` | Quelle oder stabiler Dienststand | siehe Quelle | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/jobs.py::list_jobs` | `/jobs` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/notifications.py::list_notifications` | `/notifications` | `ts`, dann `id` absteigend | API: Standard 100, höchstens 1000; Seite: 200 je Anfrage, weitere per Cursor aus `before_ts` und `before_id`; Offset bleibt unterstützt | Lesestatus, Sichtbarkeit und Cursor vor Begrenzung; Gesamtzähler ohne Cursor | Menüabzeichen, Glocke und Cockpit zählen ungelesene Meldungen; Seite zeigt `X-Total-Count`, nutzt `X-Has-More` und lädt weitere Seiten nach |
| `backend/src/nodvard_deck/api/v1/secrets.py::list_secrets` | `` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/settings.py::list_notification_types` | `/notification-types` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/settings.py::list_settings` | `` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/system.py::list_backups` | `/backups` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/terminal.py::list_terminal_hosts` | `/terminal/hosts` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/users.py::list_roles` | `/roles` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `backend/src/nodvard_deck/api/v1/users.py::list_users` | `/users` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/backups/src/nodvard_deck_ext_backups/__init__.py::job_history` | `/jobs/{job_ref}/history` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/backups/src/nodvard_deck_ext_backups/__init__.py::list_connections` | `/connections` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/backups/src/nodvard_deck_ext_backups/__init__.py::list_jobs` | `/jobs` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/docker/src/nodvard_deck_ext_docker/__init__.py::list_images` | `/hosts/{host_id}/images` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/docker/src/nodvard_deck_ext_docker/__init__.py::list_networks` | `/hosts/{host_id}/networks` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/docker/src/nodvard_deck_ext_docker/__init__.py::list_volumes` | `/hosts/{host_id}/volumes` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/docker/src/nodvard_deck_ext_docker/events.py::list_events` | `/hosts/{host_id}/events` | `timeNano` (sonst `time`) absteigend | höchstens 1000 (`MAX_EVENTS`), kein Nachladen | Typ- und Aktionsfilter vor Kürzung; `oldest` aus allen gültigen Rohereignissen | kein Gesamtzähler; Verhaltenstests in `test_ext_docker_events.py` |
| `extensions/docker/src/nodvard_deck_ext_docker/stack_restore.py::list_backups` | `/hosts/{host_id}/stacks/{project}/backups` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/docker/src/nodvard_deck_ext_docker/stacks.py::list_stacks` | `/hosts/{host_id}/stacks` | Projektname aufsteigend | alle Stacks, kein Nachladen der Liste | `check=false` überspringt die Dateiprüfung. Bei aktivierter Prüfung gilt ein gemeinsames Zeitlimit von 120 Sekunden | kein Gesamtzähler. `running` und `total` zählen Container je Stack |
| `extensions/docker/src/nodvard_deck_ext_docker/stacks.py::stack_checks` | `/hosts/{host_id}/stacks/checks` | Projektname aufsteigend | bis zu 60 Stacks pro Block, zusätzlich nach Skriptgröße begrenzt. Nachladen per `next_after` | Compose-Datei, vorhandene Container und Projektname nach `after` werden vor der Blockbildung geprüft | kein Gesamtzähler. `checks` enthält Ergebnisse je Projekt |
| `extensions/documents/src/nodvard_deck_ext_documents/__init__.py::list_documents` | `/documents` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/documents/src/nodvard_deck_ext_documents/__init__.py::list_tags` | `/tags` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/gameserver/src/nodvard_deck_ext_gameserver/__init__.py::list_profiles` | `/profiles` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/gameserver/src/nodvard_deck_ext_gameserver/__init__.py::list_servers` | `/servers` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/gameserver/src/nodvard_deck_ext_gameserver/bots/__init__.py::list_bots` | `/bots` | Quelle oder stabiler Dienststand | siehe Quelle | keine Begrenzung | kein eigener Zähler |
| `extensions/hello-world/src/nodvard_deck_ext_hello_world/__init__.py::examples` | `/examples` | feste Beispieldaten: `server-1`, dann `server-2` | genau zwei Einträge, kein Nachladen | keine Filter oder Kürzung | kein eigener Zähler; Verhaltenstest für Antwort und Zugriffsrechte: `test_extensions_api.py::test_sdk_example_loads_and_serves_fixed_data_with_required_permission` |
| `extensions/inventory/src/nodvard_deck_ext_inventory/__init__.py::list_categories` | `/categories` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/inventory/src/nodvard_deck_ext_inventory/__init__.py::list_items` | `/items` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/inventory/src/nodvard_deck_ext_inventory/__init__.py::list_locations` | `/locations` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/inventory/src/nodvard_deck_ext_inventory/__init__.py::list_projects` | `/projects` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/inventory/src/nodvard_deck_ext_inventory/__init__.py::list_racks` | `/racks` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/proxmox/src/nodvard_deck_ext_proxmox/__init__.py::guest_snapshots` | `/guests/{host_id}/snapshots` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/proxmox/src/nodvard_deck_ext_proxmox/__init__.py::host_list` | `/hosts` | Reihenfolge von `ctx.hosts.list(tag="proxmox")`, Demo-Server danach | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/proxmox/src/nodvard_deck_ext_proxmox/__init__.py::list_connections` | `/connections` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/proxmox/src/nodvard_deck_ext_proxmox/__init__.py::task_history` | `/tasks` | `starttime` absteigend, über alle Knoten zusammengeführt | Standard 50, höchstens 200; Query akzeptiert bis 1000 | Konsolenfilter vor globaler Sortierung und Kürzung; je Knoten vorab `limit` bzw. `3 * limit` abgefragt | `tasks` und `errors`, kein Gesamtzähler; Verhaltenstest mit 1200 Aufgaben in `test_ext_proxmox.py` |
| `extensions/proxmox/src/nodvard_deck_ext_proxmox/password_connect.py::old_tokens` | `/connections/{name}/old-tokens` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/scripts/src/nodvard_deck_ext_scripts/__init__.py::list_scripts` | `/scripts` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/scripts/src/nodvard_deck_ext_scripts/__init__.py::script_history` | `/scripts/{script_id}/history` | Quelle oder stabiler Dienststand | siehe Quelle | keine Begrenzung | kein eigener Zähler |
| `extensions/scripts/src/nodvard_deck_ext_scripts/__init__.py::script_runs` | `/scripts/{script_id}/runs` | Quelle oder stabiler Dienststand | siehe Quelle | keine Begrenzung | kein eigener Zähler |
| `extensions/shield/src/nodvard_deck_ext_shield/__init__.py::list_incidents` | `/incidents` | Quelle oder stabiler Dienststand | siehe Quelle | keine Begrenzung | kein eigener Zähler |
| `extensions/shield/src/nodvard_deck_ext_shield/defender_api.py::audits` | `/audits` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/shield/src/nodvard_deck_ext_shield/defender_api.py::events` | `/events` | `created_at`, dann `id` absteigend | bis zu 200 Ereignisse pro Abruf. Nachladen per `before` und `before_id` | Bestätigungsstatus, optionaler Serverfilter und Cursor vor Begrenzung. `all=true` schließt bestätigte Ereignisse ein | kein Gesamtzähler in der Listenantwort |
| `extensions/shield/src/nodvard_deck_ext_shield/defender_api.py::findings` | `/defender/findings` unter `/api/v1/ext/shield` und `/api/v1/ext/nexus-soc`; `FindingRecord` | `detected_at` absteigend | ohne Statusfilter höchstens 5000 aktive und 200 erledigte Funde; mit Statusfilter höchstens 200; kein Nachladen | vorhandene Server, optionaler Host- und Statusfilter vor Begrenzung | bestehende Listenantwort ohne Gesamtzähler; Verhaltenstests in `test_ext_shield_deleted_hosts.py` |
| `extensions/shield/src/nodvard_deck_ext_shield/defender_api.py::findings_page` | `/defender/findings/page` unter `/api/v1/ext/shield` und `/api/v1/ext/nexus-soc`; `FindingRecord` | `detected_at`, dann `id` absteigend | Standard und Maximum 1000, Minimum 1; Nachladen per `next_cursor` | vorhandene Server, Host, Status und `active_only` vor Zählung und Begrenzung; Cursor nur vor Begrenzung | `total` zählt alle gefilterten Funde ohne Cursor; Seite lädt weitere Funde nach; Verhaltenstests in `test_ext_shield_deleted_hosts.py` |
| `extensions/shield/src/nodvard_deck_ext_shield/defender_api.py::findings_page_with_offset` | `/defender/findings-page` unter `/api/v1/ext/shield` und `/api/v1/ext/nexus-soc`; `FindingRecord` | `detected_at` absteigend, bei Gleichstand `id` aufsteigend | Standard 200, Minimum 1, Maximum 500; Nachladen per `next_cursor`, ohne Cursor per `offset` | vorhandene Server, optionaler Host und mit `active=true` nur offene Funde und Quarantäne vor Zählung und Begrenzung; Cursor hat Vorrang vor Offset | `total` zählt alle passenden Funde vor Seitenauswahl; `revision` kennzeichnet Änderungen an der gefilterten Liste; Verhaltenstests in `test_ext_shield_deleted_hosts.py` |
| `extensions/shield/src/nodvard_deck_ext_shield/defender_api.py::scans` | `/scans` | Quelle oder stabiler Dienststand | siehe Quelle | keine Begrenzung | kein eigener Zähler |
| `extensions/shield/src/nodvard_deck_ext_shield/reports.py::list_reports` | `/reports` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/synology/src/nodvard_deck_ext_synology/__init__.py::devices` | `/devices` | Quelle oder stabiler Dienststand | keine | keine Begrenzung | kein eigener Zähler |
| `extensions/system/src/nodvard_deck_ext_system/__init__.py::get_alarm_rules` | `/alarm-rules` | feste Reihenfolge aus `alarm.template()`: `cpu`, `load`, `ram`, `swap` | genau vier Regeln aus `alarm.rules_for()`; kein Nachladen | Standardwerte, dann gültige `warn_metric_rules`; keine Filter oder Kürzung; abgeschaltete Regeln bleiben enthalten | kein eigener Zähler; `own` und `enabled` sind Statusfelder |
| `extensions/system/src/nodvard_deck_ext_system/__init__.py::get_host_alarm_rules` | `/hosts/{host_id}/alarm-rules` | feste Reihenfolge aus `alarm.template()`: `cpu`, `load`, `ram`, `swap` | genau vier Regeln aus `alarm.rules_for()`; kein Nachladen | Hostprüfung, dann Standardwerte, gültige `warn_metric_rules` und gültige `warn_metric_by_host[host_id]`; keine Filter oder Kürzung; abgeschaltete Regeln bleiben enthalten | kein eigener Zähler; `own` und `enabled` sind Statusfelder |
| `extensions/system/src/nodvard_deck_ext_system/__init__.py::get_service_watch` | `/hosts/{host_id}/service-watch` | Dienstnamen aufsteigend, ohne Duplikate | höchstens 50 Dienste aus `dienste.selected_units()`; kein Nachladen | Hostprüfung, dann gültige Dienstnamen aus `warn_services_by_host[host_id]` vor Kürzung | kein eigener Zähler; `enabled`, `interval_min` und `excluded` sind Statusfelder |

## Weitere Objektantworten im Wächter

Diese Fundstellen können Listen in einem Objekt zurückgeben. Sie sind zur Erkennung vollständig erfasst, auch wenn einzelne Antworten nur Status oder Details enthalten. Die Aufnahme belegt keine Prüfung ihrer Mengengrenzen; dafür sind eigene Verhaltenstests nötig. Widget-Antworten bleiben bei ihren Zählern.

| Quelle | Route relativ zum Router |
|---|---|
| `backend/src/nodvard_deck/api/v1/auth.py::bootstrap_status` | `/bootstrap` |
| `backend/src/nodvard_deck/api/v1/jobs.py::get_run_output` | `/runs/{run_id}/output` |
| `backend/src/nodvard_deck/api/v1/notifications.py::get_unread_count` | `/unread-count` |
| `backend/src/nodvard_deck/api/v1/public.py::health` | `/health` |
| `backend/src/nodvard_deck/api/v1/system.py::system_info` | `/info` |
| `backend/src/nodvard_deck/api/v1/telemetry.py::get_telemetry` | `(Router-Wurzel)` |
| `extensions/backups/src/nodvard_deck_ext_backups/__init__.py::job_failure` | `/jobs/{job_ref}/failure` |
| `extensions/backups/src/nodvard_deck_ext_backups/__init__.py::unprotected_guests` | `/unprotected` |
| `extensions/backups/src/nodvard_deck_ext_backups/__init__.py::backup_inventory_overview` | `/inventory` |
| `extensions/backups/src/nodvard_deck_ext_backups/__init__.py::job_config` | `/jobs/{job_ref}/config` |
| `extensions/backups/src/nodvard_deck_ext_backups/certificate.py::show_certificate` | `/connections/{name}/certificate` |
| `extensions/backups/src/nodvard_deck_ext_backups/restore.py::restore_backups` | `/restore/backups` |
| `extensions/backups/src/nodvard_deck_ext_backups/restore.py::restore_choices` | `/restore/options` |
| `extensions/docker/src/nodvard_deck_ext_docker/__init__.py::container_stats` | `/stats` |
| `extensions/docker/src/nodvard_deck_ext_docker/__init__.py::docker_hosts` | `/hosts` |
| `extensions/docker/src/nodvard_deck_ext_docker/__init__.py::image_updates` | `/image-updates` |
| `extensions/docker/src/nodvard_deck_ext_docker/__init__.py::image_update_plan` | `/containers/{host_id}/{container}/image-update/plan` |
| `extensions/docker/src/nodvard_deck_ext_docker/__init__.py::container_inspect` | `/containers/{host_id}/{container}/inspect` |
| `extensions/docker/src/nodvard_deck_ext_docker/__init__.py::docker_storage` | `/hosts/{host_id}/docker` |
| `extensions/docker/src/nodvard_deck_ext_docker/adopt.py::adopt_check` | `/hosts/{host_id}/stacks/{project}/adopt` |
| `extensions/docker/src/nodvard_deck_ext_docker/container_to_stack.py::convert_plan` | `/hosts/{host_id}/containers/{container}/to-stack` |
| `extensions/docker/src/nodvard_deck_ext_docker/editor.py::save_proposal` | `/hosts/{host_id}/stacks/{project}/save-proposals/{action_id}` |
| `extensions/docker/src/nodvard_deck_ext_docker/editor.py::history` | `/hosts/{host_id}/stacks/{project}/history` |
| `extensions/docker/src/nodvard_deck_ext_docker/editor.py::history_entry` | `/hosts/{host_id}/stacks/{project}/history/{entry_id}` |
| `extensions/docker/src/nodvard_deck_ext_docker/git_apply.py::applied` | `/hosts/{host_id}/stacks/{project}/git/applied` |
| `extensions/docker/src/nodvard_deck_ext_docker/git_apply.py::volume_plan` | `/hosts/{host_id}/stacks/{project}/git/volume-plan` |
| `extensions/docker/src/nodvard_deck_ext_docker/git_source.py::get_source` | `/hosts/{host_id}/stacks/{project}/git` |
| `extensions/docker/src/nodvard_deck_ext_docker/git_watch.py::get_watch` | `/hosts/{host_id}/stacks/{project}/git/watch` |
| `extensions/docker/src/nodvard_deck_ext_docker/new_stack.py::new_place` | `/hosts/{host_id}/new-stack` |
| `extensions/docker/src/nodvard_deck_ext_docker/own_templates.py::own_templates` | `/own-templates` |
| `extensions/docker/src/nodvard_deck_ext_docker/own_templates.py::own_template` | `/own-templates/{template_id}` |
| `extensions/docker/src/nodvard_deck_ext_docker/portainer_move.py::move_plan` | `/hosts/{host_id}/stacks/{project}/from-portainer` |
| `extensions/docker/src/nodvard_deck_ext_docker/registries.py::registry_state` | `/hosts/{host_id}/registries` |
| `extensions/docker/src/nodvard_deck_ext_docker/stack_delete.py::delete_check` | `/hosts/{host_id}/stacks/{project}/delete` |
| `extensions/docker/src/nodvard_deck_ext_docker/stack_update.py::update_plan` | `/hosts/{host_id}/stacks/{project}/update` |
| `extensions/docker/src/nodvard_deck_ext_docker/stacks.py::stack_usage` | `/hosts/{host_id}/stacks/usage` |
| `extensions/docker/src/nodvard_deck_ext_docker/stacks.py::stack_file` | `/hosts/{host_id}/stacks/{project}/file` |
| `extensions/docker/src/nodvard_deck_ext_docker/templates.py::stack_templates` | `/stack-templates` |
| `extensions/gameserver/src/nodvard_deck_ext_gameserver/__init__.py::server_details` | `/servers/{host_id}` |
| `extensions/gameserver/src/nodvard_deck_ext_gameserver/__init__.py::server_details_full` | `/servers/{host_id}/details` |
| `extensions/gameserver/src/nodvard_deck_ext_gameserver/bots/__init__.py::deletion_details` | `/bots/{bot_id}/deletion` |
| `extensions/hello-world/src/nodvard_deck_ext_hello_world/__init__.py::protected_widget_data` | `/protected-widget` |
| `extensions/npm/src/nodvard_deck_ext_npm/__init__.py::npm_overview` | `/summary` |
| `extensions/npm/src/nodvard_deck_ext_npm/__init__.py::npm_address_check` | `/address-check` |
| `extensions/pihole/src/nodvard_deck_ext_pihole/__init__.py::summary` | `/summary` |
| `extensions/proxmox/src/nodvard_deck_ext_proxmox/__init__.py::guest_details` | `/guests/{host_id}/details` |
| `extensions/proxmox/src/nodvard_deck_ext_proxmox/__init__.py::node_health` | `/nodes/{host_id}/health` |
| `extensions/proxmox/src/nodvard_deck_ext_proxmox/__init__.py::task_log` | `/tasks/{connection}/{node}/log` |
| `extensions/proxmox/src/nodvard_deck_ext_proxmox/__init__.py::updates_overview` | `/updates` |
| `extensions/proxmox/src/nodvard_deck_ext_proxmox/__init__.py::storage_overview` | `/storage` |
| `extensions/proxmox/src/nodvard_deck_ext_proxmox/certificate.py::show_certificate` | `/connections/{name}/certificate` |
| `extensions/shield/src/nodvard_deck_ext_shield/__init__.py::search_history` | `/history` |
| `extensions/shield/src/nodvard_deck_ext_shield/__init__.py::get_ai_models` | `/ai/models` |
| `extensions/shield/src/nodvard_deck_ext_shield/checks.py::overview` | `/checks` |
| `extensions/shield/src/nodvard_deck_ext_shield/defender_api.py::acknowledge_snapshot` | `/events/acknowledge-all/snapshot` |
| `extensions/shield/src/nodvard_deck_ext_shield/defender_api.py::overview` | `/overview` |
| `extensions/shield/src/nodvard_deck_ext_shield/defender_api.py::realtime_readiness` | `/realtime/readiness` |
| `extensions/shield/src/nodvard_deck_ext_shield/defender_api.py::updates_overview` | `/updates` |
| `extensions/shield/src/nodvard_deck_ext_shield/defender_api.py::guests_overview` | `/guests` |
| `extensions/shield/src/nodvard_deck_ext_shield/defender_api.py::guard_overview` | `/guard` |
| `extensions/shield/src/nodvard_deck_ext_shield/defender_api.py::fail2ban_settings` | `/hosts/{host_id}/fail2ban` |
| `extensions/shield/src/nodvard_deck_ext_shield/guest_runs.py::guest_runs` | `/runs` |
| `extensions/shield/src/nodvard_deck_ext_shield/reports.py::get_report` | `/reports/{report_id}` |
| `extensions/shield/src/nodvard_deck_ext_shield/watch_templates.py::watch_templates` | `/defender/watch-templates` |
| `extensions/system/src/nodvard_deck_ext_system/__init__.py::host_live` | `/hosts/{host_id}/live` |
| `extensions/system/src/nodvard_deck_ext_system/__init__.py::host_info` | `/hosts/{host_id}/info` |
| `extensions/system/src/nodvard_deck_ext_system/__init__.py::get_temp_limit` | `/hosts/{host_id}/temp-limit` |
| `extensions/vaultwarden/src/nodvard_deck_ext_vaultwarden/__init__.py::summary` | `/summary` |

## Gezielte Frontend-Fundstellen

Die Suche nach `.limit(`, `[:n]`, `LIMIT`, `page_size`, `max_` und `slice(0,` ergab fachliche Kürzungen unter anderem bei Inventarimporten, Shield-Widgets, Synology-Problemen und Uptime-Kuma-Ausfällen. Sie sind keine eigenständigen Listen-APIs oder haben keinen Zähler. Der Wächter für Meldungen deckt die belegte Zähler-Liste mit 1008 Datensätzen ab.

## Pflichtlauf vor Releases

`backend/tests/grossmengen` läuft nur mit `--grossmengen`. `release.yml` führt diesen eigenen Testlauf und
`frontend/vitest.grossmengen.config.ts` im Job `grossmengen` vor jedem Image-Bau aus.
Server-Antworten werden ersetzt, Netzwerkverbindungen sind gesperrt. Die Routen bleiben echt.

Nach Installation der Testabhängigkeiten im Repo-Root ausführen:

```bash
python -m pytest -c backend/pyproject.toml --grossmengen backend/tests/grossmengen backend/tests/test_grossmengen_guard.py --junitxml=grossmengen.xml -q
cd frontend
npx vitest run -c vitest.grossmengen.config.ts
```

| Route | Bestand und Prüfung | Grenze je Anfrage |
|---|---|---|
| `/api/v1/hosts` | 50 gespeicherte Hosts, exakte Kennungsmenge und Listenlänge | 5 s |
| `/api/v1/ext/proxmox/hosts` und `/api/v1/ext/proxmox/widgets/overview` | 250 VMs und 250 LXC, vollständige Kennungen, Namen und gleiche Listenlängen | 5 s |
| `/api/v1/ext/docker/widgets/matrix` | 50 Hosts mit je 40 Containern, exakte Kennungsmenge; ein Host in der Mitte fällt aus, 1.960 Container und die Fehlermeldung bleiben; neuer Abruf liefert wieder 2.000 Container | 5 s |
| `/api/v1/files/ssh-sftp:{host_id}/list` | 100.000 Dateien in `/daten`; der SFTP-Dateianbieter verarbeitet die nachgebildete Verzeichnisantwort und liefert alle Pfade und Größen | 15 s |
| `/api/v1/files/gross/list` | Vertragstest der Kernroute mit zwei Seiten; die Route übernimmt den Cursor der Quelle, nach dem Abbruch liefert derselbe Cursor die zweite Seite | 5 s |
| `/api/v1/ext/system/hosts/{host_id}/info` | 10.000 Pakete, darunter 1.000 Sicherheitsupdates, exakte Paketnamen | 5 s |
| `/api/v1/ext/shield/defender/findings/page` | 5.000 gespeicherte Funde mit gleichem Zeitstempel auf 50 Hosts; Abbruch bei offener Datenbanktransaktion, Freigabe der Session, alle Cursor-Seiten, Hostfilter und vollständiges `total` | 5 s |
| `/api/v1/ext/backups/jobs/{job_ref}/history` | 10.000 Läufe aus 20 Proxmox-Knoten, jeder zweite mit 750 Läufen; der Connector liest Seiten zu höchstens 500 Läufen und lädt die Folgeseite nach. Die Prüfung erwartet alle Kennungen genau einmal, neueste zuerst, und die gelesenen Seiten je Knoten | 5 s |

`test_sicherung.py` sichert 50 Hosts, 500 Gäste und 5.000 Shield-Funde aus der Datei-Datenbank sowie
100.000 Dateien und drei künstliche JSON-Dateien mit 2.000, 10.000 und 10.000 Einträgen als Archivlast.
Die Quellenauswahl erfolgt wie beim Erstellen einer Sicherung im Produkt. Nach Staging und Vormerkung spielt der
reguläre Start die Sicherung in eine bestehende Testinstallation ein. Die Datenbank steht bereits auf den
aktuellen Revisionen, der Migrationsaufruf wird im Test ersetzt. SQL-Inhalt, Dateinamen und Prüfsummen müssen
vollständig übereinstimmen.

Die Frontend-Prüfung rendert 2.000 Container auf 50 Hosts, danach den Teilfehler eines Hosts, und vergleicht den
Paketzähler mit allen 10.000 Listeneinträgen. Die vorhandenen Ladefehler-Tests für Backups, Proxmox und System
gehören ebenfalls zum Pflichtlauf. Die Zeiten der Backend-Anfragen werden in `grossmengen.xml` protokolliert.

Die übrigen Routen oben bleiben Bestandteil des Inventar-Wächters. Dieser Pflichtlauf ersetzt keine eigenen
Verhaltenstests für Gameserver, Synology oder weitere Listenrouten.

## Pentest-Server

`grossmengen/test_pentest_server.py` und `frontend/grossmengen/pentest-server.release.tsx` gehören durch
die bestehenden Verzeichnisaufrufe zum Pflichtlauf. Die Tests bilden den Kali-Server `kali-test`
mit künstlichen Werkzeugfunden nach. Es werden keine Pentest-Werkzeuge oder echten Server gestartet.

Der Backendtest verarbeitet 1.253 Fundzeilen über den regulären Parser, Scanablauf, SQLite und die Fundrouten.
1.250 Pfade liegen unter `/usr/share/exploitdb-bin-sploits`, drei Kontrollpfade außerhalb, darunter ein ähnlich
benannter Nachbarordner. Der Tiefenscan endet mit der Zeitlimit-Marke statt einer Endmarke. Alle Funde bleiben
offen und nennen den Abbruchgrund. Die selbst auf den Werkzeugordner gekürzte Ausnahme meldet null geschlossene
und 1.250 ungeprüfte Funde. Ein Quarantänefehler wegen fehlenden Speicherplatzes bleibt am Fund sichtbar.
Die Übersicht erkennt Kali und unterscheidet den Server von einem Debian-Kontrollserver. Die Echtzeit-Route
wertet die nachgebildete Eignungsprüfung aus. Der Aktionsausführer erhält den daraus erzeugten Vorschlag.
Beide Tiefenscans starten über die Scanroute. Vor dem Nachscan entfernt der Test die Ausnahme über die
Einstellungsroute und schaltet die automatische Quarantäne aus. Der Nachscan bestätigt dieselben Fundkennungen.
Nach Wiederherstellen der Ausnahme werden nur die Werkzeugfunde geschlossen. Die Kontrollpfade bleiben offen.
Weitere Fälle prüfen, ob Zeitlimit-Hinweise die Einstellung des Tiefenscans, Schnellscans oder die Ordnerwahl nennen.

Das Frontend bedient denselben Ablauf mit 205 Funden auf zwei Seiten. Es prüft Bestätigungen, gekürzten Pfad,
Abbruchhilfe, Ergebnis mit Begründung, freigegebene Wächter-Aktion und erneutes Nachladen aller Fundseiten.
Der Verlauf zeigt den laufenden Nachscan und lädt dessen Ergebnis automatisch nach. Für die zweite Fundseite
muss die Oberfläche die zuvor gelieferte Seitenmarke mitsenden. Das Backend prüft beide Fundrouten, darunter
`/api/v1/ext/shield/defender/findings-page` mit Aktivfilter, Seitenmarke und Revision.
Der Backendablauf ist auf 120 Sekunden begrenzt, der Frontendablauf auf 60 Sekunden. Die Stundenfrist des
Tiefenscans wird durch eine Ausgabe ausgelöst. Die Backenddauer steht als Eigenschaft in `grossmengen.xml`.
Im Release müssen alle Großmengentests zusammen unter fünf Minuten bleiben. Die Zeit läuft direkt vor dem
Backend-Testschritt an und endet direkt nach dem Frontend-Testschritt. Installation und Hochladen des
Berichts liegen außerhalb der Messung. Ab 300 Sekunden scheitert der Job vor dem Bau der Images.

Die [Prüfanleitung](PENTEST-SERVER.md) beschreibt den lokalen Lauf.

## Große Dateibestände und Deck-Sicherungen

Die Oberflächentests durchlaufen 100.000 Dateien und Suchtreffer in Seiten. Die Zielordnerwahl erreicht einen Ordner hinter 100.000 Dateien. Der Dokumenteingang liest 200 Seiten mit je 500 Einträgen. Als wartend zählt er die Dateien, die im Lauf noch nicht versucht wurden. Ein wiederholter Cursor gilt als unvollständiger Abruf.

Das Restore-Profil umfasst 50 Server, 40 Module mit je 100 Dateien pro Server und 1.000 Historien-Dateien pro Server: 250.000 Dateien zuzüglich Datenbank und Manifest. Der verschlüsselte Rundlauf in `test_core_restore.py::test_large_backup_with_50_hosts_40_modules_and_history_roundtrips` verwendet lange Pfade und ein Manifest über 64 MiB. Die Nutzdateien sind klein, damit der Test keine großen Datenträger voraussetzt.

Die bisherigen 200.000 Archiveinträge und 32 MiB Manifest reichen für dieses Profil nicht. Die Obergrenzen von 500.000 Einträgen und 128 MiB Manifest begrenzen Anzahl und Größe der Eingangsdaten. Für 50 GiB Sicherungsdaten und 100 GiB entpackte Daten gelten 64 GiB Upload und 128 GiB Entpackbudget. Die Platzgrenze abzüglich Reserve bleibt zusätzlich wirksam. Ein physischer Rundlauf mit 50 beziehungsweise 100 GiB wurde hier nicht gemessen. Die Manifestgrenze gilt auch beim Export.

Für die Pfade dieses 250.000-Dateien-Profils gemessen mit CPython 3.12 unter Windows und `tracemalloc`: Das Lesen eines 75,0 MiB großen Manifests erreichte rund 201 MiB Python-Speicher. Bei der 67,9 MiB großen Prüfliste sank die Spitze von rund 256 auf 184 MiB. Beim Einspielen vergleicht Deck die Prüfsummen einzeln mit der Vormerkung. Die Messung umfasst das Lesen der JSON-Daten. Entschlüsselung, Entpacken, Dateisystem und der übrige Prozess kommen beim tatsächlichen Lauf dazu. Die Speicherspitze des gesamten Prozesses auf dem Raspberry Pi bleibt damit offen.

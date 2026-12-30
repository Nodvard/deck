# Harden SSH with Shield

Each server card in **Intrusion protection** offers **Harden SSH**. Deck must use an SSH key for that server. Password access disables hardening; **Store key** opens **Servers & credentials**, where the key must be set as the default credential. Without systemd, **Harden SSH** is disabled. **Undo hardening** remains available for existing hardening.

If the public Deck key is missing from the login user's `authorized_keys`, **Install Deck key** adds it as a separate action. Existing keys remain intact. Key installation, hardening and undo all pass through the action gate at high risk and are recorded in the audit log.

This requires the current Shield helper, version 49 or later. If the helper is missing or outdated, run the server setup command again, even if the server account has full sudo. Where Deck logs in as root, it shows the state without the helper and places nothing on the server. The helper is installed with the first approved change (harden SSH, install key, undo, Fail2ban settings); the approval says so and the audit log records it. Hardening changes only `/etc/ssh/sshd_config.d/nodvard-haertung.conf`:

```text
PasswordAuthentication no
PermitRootLogin no
KbdInteractiveAuthentication no
MaxAuthTries 3
```

For a Deck login as `root`, the file uses `PermitRootLogin prohibit-password`. Root access with a key stays enabled. The card and approval explicitly warn about this exception.

If Deck logs in as another user but root already has keys in `authorized_keys`, the file also uses `PermitRootLogin prohibit-password`. Anyone logging in as root with a key is not locked out; only password logins are blocked. The card and approval mention this case. Users who log in with a password today need a key afterwards. Because of `MaxAuthTries 3`, an SSH client with many agent keys should name the right one explicitly (`IdentitiesOnly yes`).

The helper runs `sshd -t` before writing and before reloading or restarting SSH. It also checks the effective values with `sshd -T`. Hardening requires the configuration directory to be included and the four settings to take effect. To enable hardening, Shield must identify the SSH service and verify its standard startup options through systemd. Existing port forwarding from an SSH session is allowed when Shield can trace the listener to the main service. Additional SSH listeners that do not belong to a session of the main service stop hardening. Without an active SSH socket, exactly one SSH service must be active. Shield reloads it and checks that it is still active after one second. With an active socket, Shield restarts the running service. This requires KillMode=process. If the service is idle, the new configuration takes effect at the next start.

Deck then opens a new connection with the same key and verifies the stored server key. Password and keyboard interactive authentication are disabled for this probe. Deck retries connection failures for up to 33 seconds. It stops immediately if the server rejects the login or presents a different host key. If the probe fails, Deck removes its file using the original connection and restores the previous configuration. The action is reported as failed. Without confirmation, the server attempts rollback itself after 60 seconds, even if Deck is unavailable. If rollback fails, the server retries five times at ten-second intervals. If Deck cannot confirm rollback, the result says so explicitly.

**Undo hardening** removes the file, validates the remaining configuration and applies it as described above. If Shield has to restart the service and a different KillMode is configured, KillMode=process applies for the duration of the restart, so open sessions stay connected. Shield checks the saved service, the SSH socket's service and any running `ssh.service` and `sshd.service` units. Shield skips a service if its configuration has stayed unchanged since the service started and has no direct or indirect reference to the hardening file. Shield applies the configuration again if it cannot verify which configuration is loaded. On systems without systemd, the service command can still undo existing hardening. If validation fails while undoing confirmed hardening, Shield restores the hardening file and Deck displays a warning. After a reboot, Shield rolls back unconfirmed hardening before the SSH socket starts. If a reload or restart fails, undo remains available. A separately installed key remains in place. The card shows the checked state or **Unknown state** if it cannot be read. **Check SSH state** refreshes it.

`GET /api/v1/ext/shield/defender/hosts/{host_id}/ssh-hardening` requires `soc.read`. The optional `apply_blocked` field contains a message when the helper reports that systemd is absent. `POST` to the same path requires `soc.manage` and `hosts.execute`, accepts `{"mode":"on"}`, `{"mode":"off"}` or `{"mode":"add-key"}`, and returns an action proposal. Approval requires `actions.approve:high`.

"""Gemeinsame Attrappen für Shield-Tests."""

import shlex
from types import SimpleNamespace
from unittest.mock import AsyncMock


class FakeActions(SimpleNamespace):
    def __init__(self, **kwargs):
        super().__init__(check_permissions=AsyncMock(return_value=None), **kwargs)


def legacy_helper_only(args, version, matches, *, uid_check=False):
    from nodvard_deck_ext_shield import antivirus as av

    helper = shlex.quote(av.HELPER)
    call = " ".join(shlex.quote(arg) for arg in args)
    prefix, root, diagnose = "", '[ "$(id -u)" -eq 0 ]', ""
    if uid_check:
        prefix = (
            "U=$(id -u 2>/dev/null) || U='!failed'; "
            "U=$(printf '%s\\n' \"$U\" | awk 'NF {v=$0} END {"
            'gsub(/^[ \\t]+|[ \\t\\r]+$/, "", v); '
            'if (v == "!failed") print v; else if (v == "") print "!empty"; '
            'else if (v ~ /^[0-9]+$/ && length(v) <= 10) print v; else print "!invalid"}'
            "'); "
        )
        root = '[ "$U" = 0 ]'
        diagnose = 'case "$U" in !empty|!invalid|!failed) echo "@@noroot-uid ${U#!}";; esac; '
    root_diagnose = ('case "$U" in 0|!*) ;; *) echo "@@noroot-uid $U";; esac; '
                     if uid_check and len(args) > 2 and args[0] == "ssh-hardening" and args[2] == "root" else "")
    return (
        f'{prefix}if {root} && {matches}; then {helper} {call}; '
        f'elif {matches} && [ "$(sudo -n {helper} version 2>/dev/null)" -ge {version} ] 2>/dev/null; then '
        f"sudo -n {helper} {call}; "
        f"else {root_diagnose}echo '@@noroot'; if [ -e {helper} ] && ! {{ {matches}; }}; then if [ -r {helper} ]; then "
        f"echo \"@@noroot-helper $(sed -n 's/^HELPER_VERSION=//p' {helper} 2>/dev/null | head -n 1)\"; "
        f"else echo '@@noroot-helper-unreadable'; fi; elif [ ! -e {helper} ]; then echo '@@noroot-helper-missing'; "
        f"fi; {diagnose}exit 126; fi"
    )

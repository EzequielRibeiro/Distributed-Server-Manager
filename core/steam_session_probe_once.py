#!/usr/bin/env python3
"""Opt-in, one-shot unattended SteamCMD session verification; no credentials read.

Default is plan-only. Run as the exact SteamCMD service user, under the same
HOME as the unattended runtime. Never logs subprocess output or Steam username.
"""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from steam_session_audit import compare, snapshot

# Fixed status codes only. Raw SteamCMD messages and account identifiers are
# processed in memory, never printed, persisted or included in exceptions.
_AUTH_FAILURE = re.compile(r'ERROR!.*(?:Login|Password|Authentication)|Login Failure|authentication failed|Invalid Password|Steam Guard.*(required|failed)|two-factor.*(required|failed)|Access Denied|logged in elsewhere|already logged in', re.I)
_CONNECTION_FAILURE = re.compile(r'No connection|Failed to connect|Could not connect|Connection timed out|Network is unreachable|Offline mode', re.I)
_GENERIC_FAILURE = re.compile(r'ERROR!|FAILED!', re.I)
_INTERACTIVE = re.compile(r'Steam Guard|Waiting for confirmation|two-factor|password required|enter (?:your )?password|^\s*Password\s*:', re.I | re.M)
_ANONYMOUS = re.compile(r'^\s*(?:Connecting|Logging in) anonymously\b', re.I | re.M)
_ANSI_CSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
_NAMED = re.compile(r'^Logging in user (.+?) to Steam Public\s*(?:\.\.\.|:)\s*(.*)$', re.I)
_ACK = re.compile(r'(?:Logged in )?OK', re.I)
_CONFIG_ACK = re.compile(r'Waiting for client config\s*\.\.\.\s*OK', re.I)
_INFO_ACK = re.compile(r'Waiting for user info\s*\.\.\.\s*OK', re.I)


def _normalize_login_account(raw: str) -> str:
    # The optional numeric account ID is metadata, not part of the account name.
    value = raw.strip()
    value = re.sub(r'\s+\[U:[0-9]+:[0-9]+\]$', '', value, flags=re.I)
    if len(value) >= 2 and value[0] in ("'", '"') and value[-1] == value[0]:
        value = value[1:-1]
    return value.casefold()


def analyze(output: str, code: int, expected_account: str) -> dict:
    """Classify only the captured invocation; return bounded, redacted evidence.

    Generic OKs, historical logon messages and client configuration acknowledgments
    cannot establish account-bound authentication. An adjacent split login ACK must
    also be followed by the client-config and user-info success phases in order.
    """
    normalized = _ANSI_CSI.sub('', output).replace('\r\n', '\n').replace('\r', '\n')
    lines = [line.strip() for line in normalized.split('\n') if line.strip()]
    observed_headers = sum(line.casefold().startswith('logging in user ') for line in lines)
    headers = [(i, match) for i, line in enumerate(lines)
               if (match := _NAMED.fullmatch(line))]
    matches = [i for i, match in headers
               if _normalize_login_account(match[1]) == expected_account.casefold()]
    anonymous = bool(_ANONYMOUS.search(normalized))
    interactive = bool(_INTERACTIVE.search(normalized))
    auth_rejected = bool(_AUTH_FAILURE.search(normalized))
    connection_failed = bool(_CONNECTION_FAILURE.search(normalized))
    generic_error = bool(_GENERIC_FAILURE.search(normalized))
    login_ack = 'none'
    config_ack = False
    info_ack = False
    if len(headers) == 1 and len(matches) == 1:
        index, match = headers[0]
        tail = match[2]
        if tail.casefold() == 'ok':
            login_ack = 'inline'
        elif not tail and index + 1 < len(lines) and _ACK.fullmatch(lines[index + 1]):
            login_ack = 'adjacent'
        after = index + (2 if login_ack == 'adjacent' else 1)
        for line in lines[after:]:
            if _CONFIG_ACK.fullmatch(line):
                config_ack = True
            elif config_ack and _INFO_ACK.fullmatch(line):
                info_ack = True

    if auth_rejected:
        result = 'authentication_rejected'
    elif connection_failed:
        result = 'connection_failure'
    elif generic_error:
        result = 'steamcmd_reported_error'
    elif interactive:
        result = 'interactive_auth_required'
    elif code != 0:
        result = 'steamcmd_nonzero_exit'
    elif anonymous or expected_account.casefold() == 'anonymous' or len(matches) != len(headers):
        result = 'account_mismatch'
    elif observed_headers > 1:
        result = 'ambiguous_login_attempts'
    elif login_ack == 'inline' or (login_ack == 'adjacent' and config_ack and info_ack):
        result = 'verified'
    else:
        result = 'no_explicit_login_confirmation'

    return {
        'result': result,
        'exit_code': code,
        'named_login_headers': observed_headers,
        'parsed_login_headers': len(headers),
        'matching_login_headers': len(matches),
        'login_ack': login_ack,
        'client_config_ack': config_ack,
        'user_info_ack_after_config': info_ack,
        'anonymous_login': anonymous,
        'interactive_auth_detected': interactive,
        'auth_rejected': auth_rejected,
        'connection_failed': connection_failed,
        'generic_error': generic_error,
    }


def classify(output: str, code: int, expected_account: str) -> str:
    """Return one reason code without retaining or displaying SteamCMD output."""
    return analyze(output, code, expected_account)['result']


def check_once(binary: Path, home: Path, account: str, *, runner=subprocess.run) -> dict:
    before = snapshot(home)
    evidence = {'result': 'not_verified'}
    env = dict(os.environ, HOME=str(home), CAPIVARA_STEAM_HOME=str(home))
    # Existing XDG_DATA_HOME could redirect Steam state to another account.
    env.pop('XDG_DATA_HOME', None)
    try:
        completed = runner([str(binary), '+login', account, '+quit'], env=env,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True, timeout=75, check=False)
        evidence = analyze(completed.stdout or '', completed.returncode, account)
    except subprocess.TimeoutExpired:
        evidence = {'result': 'timeout'}
    finally:
        after = snapshot(home)
    return {'kind': 'steam_reuse_probe_once', 'result': evidence['result'],
            'login_evidence': evidence, 'session_metadata': compare(before, after)['changes']}


def main() -> int:
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--home', type=Path, required=True)
    p.add_argument('--steamcmd', type=Path, required=True)
    p.add_argument('--execute', action='store_true', help='Explicitly run ONE noninteractive +login; never prompts or supplies credentials')
    args=p.parse_args()
    # Print only constant metadata and paths; never print Steam user or output.
    if not args.execute:
        print(json.dumps({'kind':'steam_reuse_probe_plan','will_run':False,'requires':'--execute; DSM_STEAM_USER in environment; exact runtime UID/HOME','reads_credential_file_contents':False},sort_keys=True))
        return 0
    account=os.environ.get('DSM_STEAM_USER','').strip()
    if not re.fullmatch(r'[A-Za-z0-9_.@-]+', account) or account.lower() == 'anonymous':
        print(json.dumps({'kind':'steam_reuse_probe_once','result':'missing_account'}))
        return 2
    home=args.home.absolute()
    if not home.is_dir() or home.is_symlink() or home.stat().st_uid != os.geteuid():
        print(json.dumps({'kind':'steam_reuse_probe_once','result':'unsafe_home'}))
        return 2
    if not args.steamcmd.is_file() or not os.access(args.steamcmd,os.X_OK):
        print(json.dumps({'kind':'steam_reuse_probe_once','result':'missing_steamcmd'}))
        return 2
    try:
        result=check_once(args.steamcmd, home, account)
    except (OSError, ValueError):
        print(json.dumps({'kind':'steam_reuse_probe_once','result':'probe_error'}))
        return 1
    print(json.dumps(result,sort_keys=True))
    return 0 if result['result']=='verified' else 1

if __name__=='__main__':
    sys.exit(main())

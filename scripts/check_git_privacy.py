"""Check committed files/history before publishing; print locations/categories, never values.

This rule-based check supplements review. It is not a guarantee that arbitrary secrets or
personal data are absent. Synthetic Steam fixtures use 7656119800000xxx; data is local-only.
"""
import argparse
import ipaddress
from pathlib import Path
import re
import subprocess
import sys

RULES = {
    'private-key': rb'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----',
    'github-token': rb'(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})',
    'api-key': rb'\bsk-[A-Za-z0-9_-]{24,}',
    'command-api-key': rb'\buser_[A-Za-z0-9]{40,}',
    'aws-key': rb'\bAKIA[A-Z0-9]{16}\b',
}
PRIVATE_VARIABLE = re.compile(r'(?:^|_)(?:PASSWORD|TOKEN|SECRET|KEY|STEAM_?ID)(?:_|$)')
STEAM_BASE = b'76561197960265728'
PRIVATE_ARTWORK = (
    ':(glob,icase)src/cs2_coach/static/*logo*',
    'src/cs2_coach/static/maps/heat/',
    ':(exclude)src/cs2_coach/static/cs2-logo.svg',
    ':(exclude)src/cs2_coach/static/maps/heat/ASSETS.md',
)


def git(*args, input=None):
    return subprocess.check_output(['git', *args], input=input)


def inspect(path, content):
    issues = []
    if (path.startswith(('instance/', '.aws/', '.codex/', '.agents/'))
            or Path(path).name == '.env' or Path(path).name.startswith('.env.') and path != '.env.example'
            or path.endswith(('.pem', '.key', '.dem', '.zip', '.bundle', '.sqlite', '.db'))
            or path.startswith('data/') and not path.endswith(('/README.md', '/.gitkeep'))):
        issues.append('private-file')
    if path == '.env.example':
        for line in content.decode(errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            key, equals, value = line.partition('=')
            if not equals or not re.fullmatch(r'[A-Z][A-Z0-9_]*', key.strip()):
                issues.append('invalid-env-example')
                break
            if PRIVATE_VARIABLE.search(key.strip()) and value.strip() not in ('', "''", '""'):
                issues.append('nonempty-credential-example')
                break
    for rule, pattern in RULES.items():
        if re.search(pattern, content):
            issues.append(rule)
    if b'\0' in content:
        return issues
    for sid in re.findall(rb'\b7656119\d{10}\b', content):
        if sid != STEAM_BASE and not sid.startswith(b'7656119800000'):
            issues.append('non-synthetic-steamid')
    for number in re.findall(rb'(?<!\d)9\d{18}(?!\d)', content):
        if not number.startswith(b'9000000000000000'):
            issues.append('non-synthetic-match-id')
    for raw in re.findall(rb'(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])', content):
        if raw == b'3.5.4.172':  # Perfect World API app-version, not a deployment address.
            continue
        try:
            address = ipaddress.ip_address(raw.decode())
        except ValueError:  # Version strings are not IPs.
            continue
        if not address.is_global:
            continue
        # RFC 5737 documentation networks are allowed independently of Python version.
        if any(address in ipaddress.ip_network(net) for net in ('192.0.2.0/24','198.51.100.0/24','203.0.113.0/24')):
            continue
        issues.append('public-ip-address')
    for email in re.findall(rb'\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b', content):
        if not email.endswith((b'@users.noreply.github.com', b'@example.com', b'@example.org')):
            issues.append('personal-email')
    return sorted(set(issues))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--history', action='store_true', help='check every reachable commit and blob')
    parser.add_argument('--pre-push', action='store_true', help='read outgoing refs from the Git pre-push hook')
    args = parser.parse_args()
    tips = ['HEAD']
    if args.pre_push:
        for line in sys.stdin:
            _, oid, _, _ = line.split()
            if oid.strip('0'):  # A deleted ref sends no history.
                tips.append(oid)
    history = args.history or args.pre_push
    refs = ['--all', *tips] if history else tips
    names = git('rev-list', '--objects', *refs)
    records = git('cat-file', '--batch-check=%(objectname) %(objecttype) %(objectsize) %(rest)', input=names)
    findings, blobs = [], 0
    for record in records.decode().splitlines():
        parts = record.split(' ', 3)
        if len(parts) < 4 or parts[1] != 'blob':
            continue
        oid, _, _, path = parts
        blobs += 1
        for category in inspect(path, git('cat-file', 'blob', oid)):
            findings.append((path, category))
    # Local archives may retain private artwork. Inspect every path in the
    # published history, including renamed/deleted files and reused blobs.
    if history:
        paths = git('log', '--full-history', '-m', '--no-renames', '--format=', '--name-only',
                    *tips, '--', *PRIVATE_ARTWORK)
    else:
        empty_tree = git('hash-object', '-t', 'tree', '--stdin', input=b'').strip()
        paths = git('diff-tree', '-r', '--name-only', empty_tree, 'HEAD', '--', *PRIVATE_ARTWORK)
    if paths.strip():
        findings.append(('[team logo or movement-derived map]', 'private-artwork'))
    identities = git('log', *refs, '--format=%ae%n%ce').decode().splitlines()
    if any(not email.endswith('@users.noreply.github.com') for email in identities):
        findings.append(('[commit metadata]', 'personal-author-email'))
    for path, category in sorted(set(findings)):
        print(f'{category}: {path}')
    print(f'Checked {blobs} blobs; {len(set(findings))} findings. Rule-based scan; manual review is still required.')
    return bool(findings)


if __name__ == '__main__':
    sys.exit(main())

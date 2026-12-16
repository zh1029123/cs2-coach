"""Export committed CS2-Coach sources into a new local ZIP for release review."""

import argparse
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from check_git_privacy import inspect


PARSER = 'vendor/demoparser2'
PARSER_WHEEL = f'{PARSER}/demoparser2-0.42.0+coach.3-cp312-abi3-manylinux_2_34_x86_64.whl'
STATIC = 'src/cs2_coach/static'
REQUIRED = {
    '.dockerignore', '.env.example', '.gitignore', 'README.md', 'pyproject.toml', 'uv.lock',
    'Dockerfile', 'compose.yaml', 'deploy.sh', 'start.sh',
    'deploy/README.md', 'deploy/docker.md', 'docs/public-release.md',
    'scripts/check_git_privacy.py', 'scripts/export_public.py',
    'src/cs2_coach/__init__.py', f'{STATIC}/index.html', PARSER_WHEEL,
    f'{PARSER}/LICENSE', f'{PARSER}/provenance.json', f'{PARSER}/source.patch',
}
FILES = REQUIRED | {
    '.python-version', 'LICENSE', 'NOTICE',
    'deploy/cloud-inbox/app.py', 'docs/career-roles.md',
    f'{PARSER}/README.md',
    f'{STATIC}/ASSETS.md', f'{STATIC}/maps/radar/ASSETS.md',
    f'{STATIC}/maps/radar/crops.json', f'{STATIC}/weapons/ASSETS.md',
    f'{STATIC}/fonts/OFL.txt',
    'tests/conftest.py',
}
SCRIPTS = """
_selected_runs audit_feature_metrics audit_match_metrics audit_report_payloads
backfill_blocks backfill_coordination backfill_crossmatch backfill_engagement_roles
backfill_heatmap backfill_local_rating backfill_slump backfill_sniper backfill_spatial_roles
backfill_splits backfill_suspicious backfill_utility backfill_weapons
build_demoparser build_map_backgrounds evaluate_cs2_rating extract_map_radars
init_native recover_archived_metrics
repair_crossmatch_reports repair_review_data reparse_recovery_demos
""".split()
FILES.update(f'scripts/{name}.py' for name in SCRIPTS)
SOURCE = re.compile(
    rf'(?:src/cs2_coach/[a-z_][a-z0-9_]*\.py|{STATIC}/[a-z][a-z0-9-]*\.(?:css|js)|'
    rf'{STATIC}/fonts/barlow-condensed-(?:500|600|700)\.woff2|'
    r'tests/test_[a-z0-9_]+\.py|tests/[a-z0-9-]+\.test\.cjs|tests/browser/[a-z0-9-]+\.cjs)'
)
GAME_ART = re.compile(
    rf'{STATIC}/(?:cs2-logo\.svg|maps/de_[a-z0-9_]+\.png|'
    r'maps/radar/(?:ar|cs|de)_[a-z0-9_]+\.webp|weapons/[a-z0-9_]+\.webp)'
)
PRIVATE_COMPONENT = re.compile(r'(?:^|[_.-])(?:credentials?|secrets?|tokens?|passwords?)(?:[_.-]|$)')
PRIVATE_VARIABLE = re.compile(r'(?:^|_)(?:PASSWORD|TOKEN|SECRET|KEY|STEAM_?ID)(?:_|$)')
REGULAR = {b'100644': 0o644, b'100755': 0o755}


def git(*args):
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    env['GIT_NO_LAZY_FETCH'] = '1'
    try:
        return subprocess.run(
            ['git', '--no-replace-objects', '-c', 'protocol.allow=never', *args],
            env=env, check=True, capture_output=True,
        ).stdout
    except subprocess.CalledProcessError as exc:
        raise ValueError(f'Git {args[0]} failed. Run from the repository root with a complete HEAD.') from exc


def approved_files(commit, include_game_art):
    approved = []
    for record in git('ls-tree', '-r', '-z', '--full-tree', commit).split(b'\0'):
        if not record:
            continue
        metadata, raw_path = record.split(b'\t', 1)
        path = os.fsdecode(raw_path)
        if not (path in FILES or SOURCE.fullmatch(path) or include_game_art and GAME_ART.fullmatch(path)):
            continue
        mode, kind, oid = metadata.split()
        if kind != b'blob' or mode not in REGULAR:
            raise ValueError(f'Non-regular Git entry in public export: {path}')
        if PRIVATE_COMPONENT.search(Path(path).name):
            raise ValueError(f'Private filename in public export: {path}')
        approved.append((path, oid.decode('ascii'), REGULAR[mode]))
    if missing := REQUIRED.difference(path for path, _, _ in approved):
        raise ValueError(f'Required public source missing from HEAD: {", ".join(sorted(missing))}')
    return sorted(approved)


def privacy_issues(path, content):
    issues = inspect(path, content)
    if content.startswith(b'version https://git-lfs.github.com/spec/v1\n'):
        issues.append('unavailable-lfs-content')
    if path == '.env.example':
        for line in content.decode().splitlines():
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
    return issues


def export(output, *, include_game_art=False):
    if output.suffix != '.zip':
        raise ValueError('Use a new destination ending in .zip.')
    if os.path.lexists(output):
        raise FileExistsError(f'Destination already exists: {output}')
    if git('rev-parse', '--show-prefix').strip():
        raise ValueError('Run from the repository root.')
    commit = git('rev-parse', '--verify', 'HEAD^{commit}').decode('ascii').strip()
    entries = approved_files(commit, include_game_art)
    findings = []
    with tempfile.NamedTemporaryFile(dir=output.parent, prefix='.public-export-', suffix='.part') as temporary:
        with ZipFile(temporary, mode='w') as archive:
            for path, oid, permissions in entries:
                content = git('cat-file', 'blob', oid)
                issues = privacy_issues(path, content)
                if issues:
                    findings.extend(f'{category}: {path}' for category in issues)
                    continue
                member = ZipInfo(path)
                member.create_system = 3
                member.external_attr = (stat.S_IFREG | permissions) << 16
                archive.writestr(member, content, compress_type=ZIP_DEFLATED)
        if findings:
            raise ValueError('Privacy scan blocked public export:\n' + '\n'.join(findings))
        temporary.flush()
        os.link(temporary.name, output)
    return len(entries)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path, help='new .zip path in an existing directory')
    parser.add_argument('--include-game-art', action='store_true', help='include game art cleared for redistribution')
    args = parser.parse_args()
    try:
        count = export(args.output, include_game_art=args.include_game_art)
    except (OSError, ValueError) as exc:
        parser.exit(1, f'{exc}\n')
    print(f'Exported {count} files to {args.output}. Review the archive before publication.')


if __name__ == '__main__':
    main()

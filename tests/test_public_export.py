import os
from pathlib import Path
import stat
import subprocess
import sys
from zipfile import ZipFile

import pytest


EXPORT = Path(__file__).resolve().parents[1] / 'scripts/export_public.py'
WHEEL = 'vendor/demoparser2/demoparser2-0.42.0+coach.3-cp312-abi3-manylinux_2_34_x86_64.whl'
STATIC = 'src/cs2_coach/static'
BASE_FILES = {
    '.dockerignore', '.env.example', '.gitignore', 'README.md', 'pyproject.toml', 'uv.lock',
    'Dockerfile', 'compose.yaml', 'deploy.sh', 'start.sh',
    'deploy/README.md', 'deploy/docker.md', 'docs/public-release.md',
    'scripts/check_git_privacy.py', 'scripts/export_public.py',
    'src/cs2_coach/__init__.py', f'{STATIC}/index.html', WHEEL,
    'vendor/demoparser2/LICENSE', 'vendor/demoparser2/provenance.json', 'vendor/demoparser2/source.patch',
}


def git(repo, *args):
    subprocess.run(['git', *args], cwd=repo, check=True, capture_output=True)


def write(repo, name, content):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def commit(repo):
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', 'Synthetic release fixture')


def run_export(repo, output='public.zip', *args):
    return subprocess.run(
        [sys.executable, str(EXPORT), *args, output], cwd=repo, capture_output=True, text=True,
    )


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, 'init', '-q')
    git(tmp_path, 'config', 'user.email', '2026+fixture@users.noreply.github.com')
    git(tmp_path, 'config', 'user.name', 'Export test fixture')
    git(tmp_path, 'config', 'core.hooksPath', '.unused-hooks')
    for name in BASE_FILES:
        contents = 'COACH_ADMIN_TOKEN=\n' if name == '.env.example' else 'committed fixture\n'
        write(tmp_path, name, contents)
    commit(tmp_path)
    return tmp_path


def test_export_includes_only_allowlisted_head_blobs(repo):
    write(repo, 'README.md', 'old token ' + 'ghp_' + 'x' * 40)
    commit(repo)

    write(repo, 'README.md', 'public documentation\n')
    script = write(repo, 'deploy.sh', '#!/bin/sh\n')
    script.chmod(0o755)
    included = {
        'deploy/cloud-inbox/app.py', 'docs/career-roles.md',
        'scripts/capture_readme.py', 'docs/screenshots/overview.png', 'docs/screenshots/trend.png',
        'docs/screenshots/review.png', 'docs/screenshots/comparison.png', 'docs/screenshots/mirage.png',
        'docs/screenshots/matches-mobile.png', 'docs/screenshots/trend-mobile.png',
        f'{STATIC}/fonts/OFL.txt', f'{STATIC}/fonts/barlow-condensed-600.woff2',
        f'{STATIC}/maps/radar/crops.json', f'{STATIC}/maps/heat/ASSETS.md',
        f'{STATIC}/cs2-logo.svg', f'{STATIC}/maps/de_dust2.png',
        f'{STATIC}/maps/radar/de_dust2.webp', f'{STATIC}/weapons/ak47.webp',
        'src/cs2_coach/team_config.py', 'tests/test_team_config.py',
        'tests/browser/navigation.cjs', 'tests/upload-client.test.cjs',
    }
    excluded = {
        '.env', '.env.local', 'instance/.env', 'data/reports/report.json', 'data/README.md',
        'AGENTS.md', 'docs/PROJECT_STATE.md', 'docs/agent-handoff.md', 'docs/analysis-experiments.md',
        'docs/screenshots/production.png', 'docs/screenshots/raw/overview.png',
        'deploy/developer-machine.service', 'scripts/private_experiment.py',
        f'{STATIC}/custom-team-logo.png', f'{STATIC}/maps/heat/de_dust2.webp',
        'data/reference/team.json', 'data/reference/steamid.csv', 'instance/data/reference/team.json',
        WHEEL.replace('+coach.3', '+coach.2'),
        'src/cs2_coach/.env', 'tests/fixtures/private.csv',
    }
    for name in included | excluded:
        write(repo, name, 'fixture\n')
    commit(repo)
    write(repo, 'README.md', 'staged content')
    git(repo, 'add', 'README.md')
    write(repo, 'README.md', 'working tree content')
    write(repo, 'src/cs2_coach/untracked.py', 'untracked source')

    result = run_export(repo)
    assert result.returncode == 0, result.stderr
    with ZipFile(repo / 'public.zip') as archive:
        names = set(archive.namelist())
        assert names == included | BASE_FILES
        assert archive.testzip() is None
        assert archive.read('README.md') == b'public documentation\n'
        assert stat.S_IMODE(archive.getinfo('deploy.sh').external_attr >> 16) == 0o755

    assert run_export(repo, 'repeat.zip').returncode == 0
    assert (repo / 'public.zip').read_bytes() == (repo / 'repeat.zip').read_bytes()
    result = run_export(repo, 'with-art.zip', '--include-game-art')
    assert result.returncode == 0, result.stderr
    assert (repo / 'public.zip').read_bytes() == (repo / 'with-art.zip').read_bytes()


@pytest.mark.parametrize(('filename', 'contents', 'category'), [
    ('src/cs2_coach/sample.py', 'ghp_' + 'x' * 40, 'github-token'),
    ('.env.example', 'COACH_ADMIN_TOKEN=fixture-password', 'nonempty-credential-example'),
    ('src/cs2_coach/secret.py', 'fixture', 'Private filename'),
])
def test_export_fails_closed_for_sensitive_included_files(repo, filename, contents, category):
    write(repo, filename, contents)
    commit(repo)
    result = run_export(repo)
    assert result.returncode != 0
    assert filename in result.stderr
    assert category in result.stderr
    assert contents not in result.stderr
    assert not (repo / 'public.zip').exists()
    assert not list(repo.glob('.public-export-*'))


def test_export_rejects_a_symlink_in_head(repo):
    (repo / 'src/cs2_coach/link.py').symlink_to('../../.env')
    commit(repo)
    result = run_export(repo)
    assert result.returncode != 0
    assert 'Non-regular Git entry in public export: src/cs2_coach/link.py' in result.stderr
    assert not (repo / 'public.zip').exists()


def test_export_requires_deployment_files_in_head(repo):
    (repo / 'compose.yaml').unlink()
    commit(repo)
    write(repo, 'compose.yaml', 'uncommitted replacement')
    result = run_export(repo)
    assert result.returncode != 0
    assert 'Required public source missing from HEAD: compose.yaml' in result.stderr
    assert not (repo / 'public.zip').exists()


def test_export_never_overwrites_a_destination(repo):
    output = write(repo, 'public.zip', 'existing archive')
    assert run_export(repo).returncode != 0
    assert output.read_text() == 'existing archive'

    output.unlink()
    output.symlink_to('nonexistent.zip')
    assert run_export(repo).returncode != 0
    assert os.readlink(output) == 'nonexistent.zip'
    assert not (repo / 'nonexistent.zip').exists()

import importlib.util
from pathlib import Path
import subprocess
import sys

import pytest

spec = importlib.util.spec_from_file_location('git_privacy', Path(__file__).resolve().parents[1] / 'scripts/check_git_privacy.py')
privacy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(privacy)


def test_privacy_check_rejects_identifiable_fixtures_and_private_files():
    assert privacy.inspect('data/reports/report.json', b'{}') == ['private-file']
    for path in ('.env', 'instance/data/roster.json', 'deploy/.env', 'instance/compose.env', '.aws/config'):
        assert privacy.inspect(path, b'NAME=value') == ['private-file']
    real_looking_id = ('765611986' + '11111111').encode()
    assert 'non-synthetic-steamid' in privacy.inspect('tests/example.py', real_looking_id)
    public_ip = '.'.join(['8', '8', '8', '8']).encode()
    assert 'public-ip-address' in privacy.inspect('deploy/example', public_ip)
    token = ('ghp_' + 'x' * 40).encode()
    assert 'github-token' in privacy.inspect('src/example.py', token)
    assert 'command-api-key' in privacy.inspect('src/example.py', b'user_' + b'x' * 48)


def test_privacy_check_allows_synthetic_ids_documentation_ips_and_version_numbers():
    content = b'76561198000001000 76561197960265728 9000000000000000001 203.0.113.10 127.0.0.1 3.5.4.172'
    assert privacy.inspect('tests/example.py', content) == []
    assert privacy.inspect('data/README.md', b'local-only data') == []
    assert privacy.inspect('data/demos/.gitkeep', b'') == []
    assert privacy.inspect('.env.example', b'COACH_ADMIN_TOKEN=') == []


def test_direct_push_checks_the_same_credential_placeholders_as_the_installer():
    for name in ('COACH_ADMIN_TOKEN', 'OPENAI_API_KEY', 'PERFECTWORLD_STEAM_ID'):
        assert privacy.inspect('.env.example', (name + '=synthetic').encode()) == ['nonempty-credential-example']
    assert privacy.inspect('.env.example', b'COACH_AUTO_ANALYSIS=0\nCOACH_ADMIN_TOKEN=""\n') == []
    assert privacy.inspect('.env.example', b'bad line') == ['invalid-env-example']


@pytest.mark.parametrize('asset', ['team-logo.png', 'maps/heat/de_example.webp'])
def test_push_detects_private_artwork_only_in_outgoing_history(tmp_path, asset):
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=tmp_path, text=True).strip()

    def check(*args, updates=''):
        return subprocess.run([sys.executable, privacy.__file__, *args], cwd=tmp_path,
                              input=updates, capture_output=True, text=True)

    git('init', '-q', '-b', 'main')
    git('config', 'user.name', 'Example')
    git('config', 'user.email', 'example@users.noreply.github.com')
    static = tmp_path / 'src/cs2_coach/static'
    (static / 'maps/heat').mkdir(parents=True)
    (static / 'maps/heat/ASSETS.md').write_text('Local files')
    (static / 'cs2-logo.svg').write_bytes(b'same bytes')
    git('add', '.')
    git('commit', '-qm', 'Public assets')
    git('switch', '-qc', 'archive')
    (static / asset).write_bytes(b'same bytes')
    git('add', '.')
    git('commit', '-qm', 'Local asset')
    assert 'private-artwork' in check().stdout
    (static / asset).unlink()
    git('commit', '-qam', 'Remove asset')
    assert check().returncode == 0
    assert 'private-artwork' in check('--history').stdout
    git('switch', '-q', 'main')
    assert check('--history').returncode == 0
    updates = f"refs/heads/archive {git('rev-parse', 'archive')} refs/heads/main {'0' * 40}\n"
    result = check('--pre-push', updates=updates)
    assert result.returncode == 1 and 'private-artwork' in result.stdout

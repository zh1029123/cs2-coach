import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest


@pytest.fixture
def deploy(tmp_path):
    for tool in ("bash", "flock", "openssl"):
        if not shutil.which(tool):
            pytest.skip(f"deployment requires {tool}")
    repo = tmp_path / "test checkout"
    repo.mkdir()
    source = Path(__file__).resolve().parents[1] / "deploy.sh"
    shutil.copy(source, repo)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "docker-calls"
    docker = bin_dir / "docker"
    docker.write_text(
        '#!/bin/bash\n'
        'printf "%s\\n" "$@" >> "$DOCKER_TEST_CALLS"\n'
        'if [[ " $* " == *" port coach 8000 "* ]]; then\n'
        '    printf "127.0.0.1:8000\\n"\n'
        'elif [[ " $* " == *" exec -T coach python "* ]]; then\n'
        '    if grep -qx "COACH_ADMIN_TOKEN=" "$DOCKER_TEST_APP_ENV"; then\n'
        '        printf "no\\n"\n'
        '    else\n'
        '        printf "yes\\n"\n'
        '    fi\n'
        'fi\n',
        encoding="utf-8",
    )
    docker.chmod(0o700)

    def run(*args, trace=False):
        bash = ["bash", "-x"] if trace else ["bash"]
        return subprocess.run(
            [*bash, repo / "deploy.sh", *args],
            cwd=tmp_path,
            env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "DOCKER_TEST_CALLS": str(calls),
                 "DOCKER_TEST_APP_ENV": str(repo / "instance" / ".env")},
            capture_output=True,
            text=True,
            check=False,
        )

    return repo, calls, run


def test_first_deploy_and_update_keep_instance_separate(deploy):
    repo, calls, run = deploy
    old_env = repo / ".env"
    old_env.write_text("COACH_ADMIN_TOKEN=synthetic-legacy-token\n", encoding="utf-8")
    (repo / "data").mkdir()

    result = run(trace=True)
    assert result.returncode == 0, result.stderr
    assert "http://127.0.0.1:8000/#/settings" in result.stdout
    instance = repo / "instance"
    env_file = instance / ".env"
    env = dict(line.split("=", 1) for line in env_file.read_text().splitlines())
    token = env.pop("COACH_ADMIN_TOKEN")
    assert re.fullmatch("[a-f0-9]{64}", token)
    assert token not in result.stdout + result.stderr
    assert env_file.stat().st_mode & 0o777 == 0o600
    assert env == {"COACH_AUTO_ANALYSIS": "0", "COACH_STEAM_ASSETS": "0", "COACH_ANALYSIS_PROVIDER": "openai", "OPENAI_API_KEY": ""}
    compose_env = instance / "compose.env"
    assert compose_env.read_text() == "COACH_BIND_HOST=127.0.0.1\nCOACH_PORT=8000\n"
    assert calls.read_text().split("--env-file\n")[1].splitlines()[0] == str(compose_env)
    assert "--wait\n" in calls.read_text()

    original = env_file.read_text() + "COACH_OPENAI_MODEL=synthetic-model\n"
    env_file.write_text(original, encoding="utf-8")
    compose_env.write_text("COACH_PORT=18976\n", encoding="utf-8")
    marker = instance / "data" / "synthetic-history"
    marker.write_text("sample\n", encoding="utf-8")
    assert run().returncode == 0
    assert run("stop").returncode == 0
    assert env_file.read_text() == original
    assert compose_env.read_text() == "COACH_PORT=18976\n"
    assert marker.read_text() == "sample\n"
    assert old_env.read_text() == "COACH_ADMIN_TOKEN=synthetic-legacy-token\n"
    assert not list((repo / "data").iterdir())


def test_deploy_leaves_existing_empty_token_disabled(deploy):
    repo, _, run = deploy
    instance = repo / "instance"
    instance.mkdir()
    env_file = instance / ".env"
    env_file.write_text("COACH_ADMIN_TOKEN=\n", encoding="utf-8")

    result = run()

    assert result.returncode == 0, result.stderr
    assert "管理功能已关闭" in result.stdout
    assert env_file.read_text() == "COACH_ADMIN_TOKEN=\n"


def test_deploy_keeps_configuration_created_during_token_generation(deploy):
    repo, calls, run = deploy
    openssl = calls.parent / "bin" / "openssl"
    openssl.write_text(
        '#!/bin/bash\n'
        'printf "COACH_ADMIN_TOKEN=synthetic-concurrent-token\\n" > "$DOCKER_TEST_APP_ENV"\n'
        'printf "%064d\\n" 0\n',
        encoding="utf-8",
    )
    openssl.chmod(0o700)

    result = run()

    assert result.returncode == 0, result.stderr
    assert (repo / "instance" / ".env").read_text() == "COACH_ADMIN_TOKEN=synthetic-concurrent-token\n"
    assert not list((repo / "instance").glob(".env.*"))


def test_deploy_rejects_instance_link_to_existing_data(deploy):
    repo, calls, run = deploy
    (repo / "instance").mkdir()
    (repo / "data").mkdir()
    (repo / "instance" / "data").symlink_to(repo / "data", target_is_directory=True)

    result = run()

    assert result.returncode != 0
    assert "符号链接" in result.stderr
    assert "--project-name" not in calls.read_text()
    assert not list((repo / "data").iterdir())

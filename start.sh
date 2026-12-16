#!/usr/bin/env bash
# Native foreground alternative. Its working directory owns all runtime paths.
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
if [[ "$(uname -s):$(uname -m)" != Linux:x86_64 ]]; then
    printf '%s\n' '原生启动需要 Linux x86_64，请改用 Linux amd64 容器。' >&2
    exit 1
fi
command -v uv >/dev/null || { echo '请先安装 uv，或使用 bash deploy.sh。' >&2; exit 1; }
if [[ -L instance || -L instance/native || -L instance/native/.env || -L instance/native/data ]]; then
    echo '实例目录、数据和配置请使用普通路径。' >&2
    exit 1
fi
export UV_PROJECT_ENVIRONMENT="$PWD/instance/native/.venv"
mkdir -p instance/native
uv sync --locked --no-dev --python 3.12
cd instance/native
.venv/bin/python - <<'PY'
from pathlib import Path
import os
import secrets
import tempfile

env = Path('.env')
if not env.exists():
    with tempfile.NamedTemporaryFile(dir='.', mode='w', encoding='utf-8') as tmp:
        tmp.write('COACH_ADMIN_TOKEN=' + secrets.token_hex(32) + '\n'
                  'COACH_AUTO_ANALYSIS=0\nCOACH_STEAM_ASSETS=0\nCOACH_ANALYSIS_PROVIDER=openai\nOPENAI_API_KEY=\n')
        tmp.flush()
        os.fsync(tmp.fileno())
        try:
            os.link(tmp.name, env)
        except FileExistsError:
            pass
if not env.is_file():
    raise SystemExit('请检查实例的 .env 文件。')
PY
port="${COACH_PORT:-8000}"
host="${COACH_BIND_HOST:-127.0.0.1}"
printf '请在 instance/native/.env 查看管理口令。打开 http://%s:%s/#/settings 设置战队。\n' "$host" "$port"
exec .venv/bin/cs2-coach serve --host "$host" --port "$port"

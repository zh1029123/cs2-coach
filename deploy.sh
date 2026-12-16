#!/usr/bin/env bash
set -euo pipefail
umask 077

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

case "${1:-up}" in
    up|stop|status) action="${1:-up}" ;;
    *) fail '用法为 bash deploy.sh [up|stop|status]' ;;
esac
[[ $# -le 1 ]] || fail '用法为 bash deploy.sh [up|stop|status]'

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
project_dir=$(pwd -P)
docker compose version >/dev/null 2>&1 || fail '请先安装 Docker 和 Docker Compose v2。'
docker info --format '{{.OSType}}/{{.Architecture}}' >/dev/null || fail '请先启动 Docker，并确认当前账号可以访问 Docker。'
command -v flock >/dev/null || fail '请先安装提供 flock 的 util-linux。'

instance_dir="$project_dir/instance"
app_env="$instance_dir/.env"
compose_env="$instance_dir/compose.env"
lock_file="$instance_dir/deploy.lock"
for path in "$instance_dir" "$instance_dir/data" "$app_env" "$compose_env" "$lock_file"; do
    [[ ! -L "$path" ]] || fail "实例路径不得是符号链接：$path"
done
if [[ $action != up && ! -f "$compose_env" ]]; then
    fail '此目录还未部署。请先运行 bash deploy.sh。'
fi
mkdir -p -- "$instance_dir"
exec 9>>"$lock_file"
flock 9

# Avoid projecting root into the container, including when Docker is run from a root shell.
COACH_DEPLOY_UID=$(id -u)
COACH_DEPLOY_GID=$(id -g)
if [[ $COACH_DEPLOY_UID == 0 ]]; then
    COACH_DEPLOY_UID=10001
    COACH_DEPLOY_GID=10001
fi
export COACH_DEPLOY_UID COACH_DEPLOY_GID

# Separate installations even when their checkout names match.
project_hash=$(printf '%s' "$project_dir" | sha256sum)
compose=(docker compose --project-directory "$project_dir" --file "$project_dir/compose.yaml"
    --project-name "cs2-coach-${project_hash:0:16}" --env-file "$compose_env")

if [[ $action == stop ]]; then
    "${compose[@]}" down
    exit
elif [[ $action == status ]]; then
    "${compose[@]}" ps
    exit
fi

if [[ ! -e "$instance_dir/data" ]]; then
    mkdir -- "$instance_dir/data"
    if [[ $(id -u) == 0 ]]; then
        chown -- "$COACH_DEPLOY_UID:$COACH_DEPLOY_GID" "$instance_dir/data"
    fi
fi
[[ -d "$instance_dir/data" ]] || fail "实例数据路径必须是目录：$instance_dir/data"
if [[ ! -e "$app_env" ]]; then
    command -v openssl >/dev/null || fail '请先安装 openssl 以生成管理口令。'
    temporary_env=$(mktemp "$instance_dir/.env.XXXXXX")
    trap 'rm -f -- "$temporary_env"' EXIT
    {
        printf 'COACH_ADMIN_TOKEN='
        openssl rand -hex 32
        printf '%s\n' 'COACH_AUTO_ANALYSIS=0' 'COACH_STEAM_ASSETS=0' 'COACH_ANALYSIS_PROVIDER=openai' 'OPENAI_API_KEY='
    } >"$temporary_env"
    if [[ $(id -u) == 0 ]]; then
        chown -- "$COACH_DEPLOY_UID:$COACH_DEPLOY_GID" "$temporary_env"
    fi
    # Publish the complete file only if another writer has not already created it.
    if ! ln -T -- "$temporary_env" "$app_env" 2>/dev/null; then
        [[ -f "$app_env" && ! -L "$app_env" ]] || fail "无法创建实例应用配置：$app_env"
    fi
    rm -f -- "$temporary_env"
    trap - EXIT
fi
[[ -f "$app_env" && ! -L "$app_env" ]] || fail "实例应用配置必须是普通文件：$app_env"
if [[ ! -e "$compose_env" ]]; then
    printf '%s\n' 'COACH_BIND_HOST=127.0.0.1' 'COACH_PORT=8000' >"$compose_env"
fi
[[ -f "$compose_env" ]] || fail "实例端口配置必须是文件：$compose_env"

# Recreate to pick up editors that atomically replace the mounted .env file.
if ! "${compose[@]}" up --build --force-recreate --wait --wait-timeout 90; then
    fail '容器未就绪。可通过 bash deploy.sh status 查看容器状态。'
fi
address=$("${compose[@]}" port coach 8000)
admin_enabled=$("${compose[@]}" exec -T coach python -c \
    'from cs2_coach.coach import admin_token; print("yes" if admin_token(".") else "no")')
if [[ $admin_enabled == yes ]]; then
    printf 'CS2 Coach 已就绪。请打开 http://%s/#/settings 配置队伍。\n' "$address"
    printf '请在本机私有文件 %s 内查看 COACH_ADMIN_TOKEN。\n' "$app_env"
else
    printf 'CS2 Coach 已就绪。请打开 http://%s/。\n' "$address"
    printf '管理功能已关闭。请在私有文件 %s 设置 COACH_ADMIN_TOKEN 后重新部署。\n' "$app_env"
fi

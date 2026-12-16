# 用 Docker 自托管

准备一台 Linux x86-64 主机，安装并启动 Docker Engine（28 或更新版本）和 Docker Compose v2。部署脚本还需要 Bash、OpenSSL 和 `flock`（通常由 `util-linux` 提供）。解析器随安装附带 Linux x86-64 专用构建。[Docker 端口发布说明](https://docs.docker.com/engine/network/port-publishing/)

在下载或克隆的项目目录运行以下命令。

```bash
bash deploy.sh
```

首次构建会下载基础镜像和锁定的 Python 依赖。容器健康检查通过后，打开 [队伍设置](http://127.0.0.1:8000/#/settings)，在 `instance/.env` 私下查看自动生成的 `COACH_ADMIN_TOKEN`，输入口令并添加你队伍的 SteamID64。之后可从上传页导入 Demo。Docker 内的网站同时运行本地解析 worker。首次安装默认只计算本地统计。

## 配置

| 路径 | 内容 |
| --- | --- |
| `instance/.env` | 管理口令和 AI 配置 |
| `instance/compose.env` | 对宿主机开放的地址和端口 |
| `instance/data/` | 队伍名单、Demo、解析、报告及处理状态 |

默认只监听本机 `127.0.0.1:8000`。端口被占用时，修改 `instance/compose.env` 的 `COACH_PORT`。如需局域网访问，可把 `COACH_BIND_HOST` 改为主机的局域网 IPv4 地址。网站读接口可供能访问该地址的人浏览。修改后再运行 `bash deploy.sh`。

需要 AI 复盘时，在 `instance/.env` 填写自己的 `OPENAI_API_KEY`，设置 `COACH_OPENAI_MODEL` 为该密钥可用的模型，并将 `COACH_AUTO_ANALYSIS` 改为 `1`。重新运行 `bash deploy.sh` 后，新导入的 Demo 会自动排队分析并可能产生 API 费用。

清空 `COACH_ADMIN_TOKEN` 会关闭队伍设置和 Demo 上传等管理功能。恢复管理时，在 `instance/.env` 设置新的随机口令，再运行 `bash deploy.sh`。

## 升级、停止与备份

- 升级前先执行 `bash deploy.sh stop`，然后将 `instance/.env`、`instance/compose.env` 和 `instance/data/` 备份到私有位置。恢复时在部署前将它们放回原路径，并保留属主和权限。
- 在同一项目目录更新源代码后，运行 `bash deploy.sh` 重建和启动。重复部署沿用已有口令、配置和历史。
- `bash deploy.sh status` 查看容器状态。`bash deploy.sh stop` 停止并移除该实例的容器，保留配置和数据。

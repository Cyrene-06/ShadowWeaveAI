# Android 真机与 Web 公网联调

API Base URL 使用 `https://<公网域名>/api/v1`。Swagger 使用 `https://<公网域名>/docs`，拍摄反馈使用 `wss://<公网域名>/ws/projects/{project_id}/shooting`。先从手机浏览器打开 `/api/v1/health`，确认返回 `status: ok`，再在 App 中注册或登录。

## 1. Render 免费固定域名

1. 将含 `Dockerfile` 和 `render.yaml` 的分支推送到 GitHub。在 Render 控制台选择 **New → Blueprint**，连接仓库并选中该分支。
2. 部署成功后从服务页复制 `https://<服务名>.onrender.com`，加 `/api/v1` 发给 Flutter 同事。Render 提供 HTTPS 和 WSS，蓝图启动时会运行数据库迁移和本地素材 Worker，并默认启用 Mock AI、关闭 Phase 1 固定样例回放。
3. 仅使用 Bearer 的客户端可沿用 `WEB_ORIGINS=*`。Vue 公网部署通过前端同源的 `/api` 代理后端，并为 Cookie 刷新显式配置 `WEB_ORIGINS=https://web.example.com`。多个地址以逗号分隔，通配符 `*` 会禁用带凭证的 CORS。

`onrender.com` 域名在服务保留期间固定。免费实例闲置 15 分钟会休眠，首次唤醒通常约 1 分钟。休眠、重启或重新部署会清空本地 SQLite、上传素材与渲染成片。请用短小的测试素材联调。需要保留数据时使用第 3 种方案或持久存储。 [Render 免费实例说明](https://render.com/docs/free) · [Render WebSocket 文档](https://render.com/docs/websocket)

## 2. Windows 一键临时 HTTPS

从仓库根目录运行以下命令。首次使用请先按 [开发指南](development.md) 安装 Python 3.12 和仓库依赖，并确保 FFmpeg 与 ffprobe 可用。端口 `8000` 应空闲。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\start_public_preview.ps1
```

脚本会使用 `artifacts/public-preview/` 下的独立 SQLite 与素材目录，迁移数据库并在 `127.0.0.1:8000` 启动 API。它会复用 PATH 上的 `cloudflared.exe` 或从 Cloudflare 官方 GitHub 下载，在公网健康检查通过后打印 HTTPS API 和 Swagger 地址。依赖就绪后通常几秒到十几秒出址，首次下载和网络状况会影响启动时间。可用 `-WebOrigins https://web.example.com` 限定 Web 来源。

将打印的 `https://*.trycloudflare.com/api/v1` 发给同事。终端保持打开，按 Ctrl+C 停止预览。重新启动会获得新的临时域名。Quick Tunnel 免注册。 [Cloudflare Quick Tunnels](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/)

## 3. 自有云服务器 Docker + Caddy

将 `api.example.com` 的 DNS 指向云服务器，放行入站 TCP `80` 和 `443`。在服务器上的仓库根目录构建镜像。以下命令供 Linux shell 使用，先替换域名和 Web 前端来源。

```bash
docker build -t shadowweave-api .
docker network create shadowweave
docker volume create shadowweave-artifacts
if [ ! -f .env.public ]; then
  (umask 077; printf 'JWT_SECRET=%s\n' "$(openssl rand -hex 32)" > .env.public)
fi
docker run -d --name shadowweave-api --restart unless-stopped --init \
  --network shadowweave --env-file .env.public \
  -e APP_ENV=production -e MOCK_AI=true -e ENABLE_PHASE_ONE_REPLAY=false \
  -e SW_RUN_MEDIA_WORKER=true -e WEB_ORIGINS=https://web.example.com \
  -v shadowweave-artifacts:/app/artifacts shadowweave-api
```

在同一目录保存 `Caddyfile`，替换实际域名。

```caddyfile
api.example.com {
    reverse_proxy shadowweave-api:8000
}
```

```bash
docker run -d --name shadowweave-caddy --restart unless-stopped \
  --network shadowweave -p 80:80 -p 443:443 \
  -v "$PWD/Caddyfile:/etc/caddy/Caddyfile:ro" \
  -v shadowweave-caddy-data:/data -v shadowweave-caddy-config:/config caddy:2
```

Caddy 会申请 TLS 证书并转发 WebSocket。服务端口 `8000` 仅在 Docker 网络内可用。备份 `shadowweave-artifacts` 卷和 `.env.public`，重建 API 容器时复用它们。 [Caddy 自动 HTTPS](https://caddyserver.com/docs/automatic-https) · [Caddy 反向代理](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)

## Flutter 编译与成片播放

把 `api.example.com` 换成以上任一方案的公网域名。

```powershell
cd apps/mobile
flutter pub get
flutter build apk --debug --dart-define=API_BASE_URL=https://api.example.com/api/v1
flutter build web --dart-define=API_BASE_URL=https://api.example.com/api/v1
```

在真机上安装 `build/app/outputs/flutter-apk/app-debug.apk`。Flutter 调用方也可传入 `ShadowApi(catalog: catalog, baseUrl: ...)`，或在运行时设置 `api.baseUrl` 后重新登录。前端读取 `GET /api/v1/health` 的 `replay_enabled`，仅在值为 `true` 时显示 Phase 1 回放入口。公网预览默认关闭回放。

- Android 原生拍摄 WS 握手使用 `Authorization: Bearer <access_token>`。浏览器先带 Bearer 调用 `POST /api/v1/projects/{id}/shooting/ws-token`，再以 `?token=<ws_token>` 连接拍摄 WS。该令牌只对申请时的项目有效，300 秒过期。服务会拒绝 URL 查询参数中的 REST access JWT，前端接入时须更新仍把登录令牌放进 URL 的调用。
- Android 播放器使用 `edlVideoUri(projectId, version)` 获取 `GET /api/v1/projects/{project_id}/edl/{version}/video`，并发送 `Authorization: Bearer <access_token>`。渲染完成后返回 `video/mp4`。发送 `Range: bytes=0-15` 可得到 `206 Partial Content`。
- 浏览器 `<video>` 可直接用 `await api.edlVideoPlaybackUri(projectId, version)` 的返回值作为 `src`。其他 Web 客户端可带 Bearer 调用 `POST /api/v1/projects/{project_id}/edl/{version}/video-token`，将返回的 `token` 作为下载地址的查询参数。凭证仅能播放该项目的指定版本，15 分钟有效，过期后重新申请。成片仍在同一项目的访问控制下。
- Docker 与 CI 使用同一份 `requirements.lock.txt`。Docker 先安装锁定依赖，再以 `--no-deps` 安装本项目。公网套件使用轻量依赖。要测试素材入库，先用无音轨短片。带音轨素材的本地转写需要单独配置 ASR，步骤见 [素材 Worker 说明](../services/worker/README.md)。

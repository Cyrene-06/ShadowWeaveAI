# FastAPI 第一阶段服务

从仓库根目录安装依赖并迁移后运行：

```powershell
$env:ENABLE_PHASE_ONE_REPLAY='true'
.venv/Scripts/python.exe -m alembic upgrade head
.venv/Scripts/python.exe -m uvicorn sw_api.app:app --host 127.0.0.1 --port 8000
```

默认数据库为 SQLite `artifacts/phase-one.sqlite3`，PostgreSQL 通过 `DATABASE_URL` 切换。API 不自动建表，也不自动读取 `.env`。开发 JWT 密钥保存在被 Git 忽略的 `artifacts/jwt-secret.txt`；生产要求环境密钥，且禁止固定输入回放。

已实现健康检查、注册/登录、刷新轮换/退出、项目幂等创建/读取、owner/editor/viewer 授权，以及显式启用的第一阶段固定样例导入、回放、证据校验和真实媒体上传探针。错误格式、路径和请求字段见 [OpenAPI](../../docs/api/openapi.json)。

样例导入在单事务内完成，PostgreSQL 测试覆盖并发导入和失败回滚。样例素材记录明确标记 `fixture://human-annotation/`，不代表已上传原片。媒体探针上传文件处理后清理，不登记为真实 Asset，也不能完成补拍任务。

访问令牌 15 分钟；Web 刷新令牌由 HttpOnly Cookie 承载，cookie 刷新需可信 Origin；Flutter 令牌只在内存保存。开发限流为单进程内存实现。生产级用户管理、分布式限流、对象存储、可靠异步和版本提交尚未启用。

## 第三至五阶段路由

新增路由沿用同一 JWT 鉴权、项目归属校验与 `ErrorEnvelope` 错误外壳（见 `sw_api/creative.py`）：

- 事件与检索：`POST /api/v1/projects/{p}/events/extract`、`GET /api/v1/projects/{p}/events`、`POST /api/v1/projects/{p}/search`。
- 摄影：`POST /api/v1/projects/{p}/shooting-checklist`、`POST /api/v1/projects/{p}/shooting/analyze-frame`、`WS /ws/projects/{p}/shooting?token=<access_token>`。
- 叙事：`POST /api/v1/projects/{p}/intent`、`POST /api/v1/projects/{p}/storyboard/generate`、`GET /api/v1/projects/{p}/storyboard`、`GET /api/v1/projects/{p}/reshoot-tasks`、`PATCH /api/v1/reshoot-tasks/{id}`、`POST /api/v1/reshoot-tasks/{id}/fulfill`。

WebSocket 先下发 `ready`；每帧先回 `fast_track`（本地 CPU 分析），语义建议作为独立 `semantic_advice` 消息晚到，同一项目 4 秒内只允许一次且禁止并发重入。鉴权失败以 4401/4404 关闭连接。补拍完成只接受属于本项目、已发布分段的素材，覆盖率必须真的提升，否则返回 422 且不产生新版本。

`0003_creative_events_reshoot` 新增 `life_events`、`segment_embeddings`、`project_intents`、`storyboards`、`reshoot_tasks`，不改动第一、二阶段的表；CORS 允许 `GET/POST/PATCH/DELETE` 以配合前端。


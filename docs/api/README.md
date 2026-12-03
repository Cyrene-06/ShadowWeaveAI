# 接口与生成契约

当前可执行接口以 [OpenAPI](openapi.json) 为准，由 `scripts/export_contracts.py` 从实际 FastAPI 路由导出。项目级接口全部检查身份和成员关系；固定样例接口只在 `ENABLE_PHASE_ONE_REPLAY=true` 时注册，生产环境禁止该开关。

| 路径前缀 | 当前能力 |
| --- | --- |
| `/api/v1/health` | 检查服务和数据库基础表 |
| `/api/v1/auth/` | 注册、登录、轮换刷新、退出 |
| `/api/v1/projects` | 幂等创建、授权列表和读取 |
| `/api/v1/projects/{id}/phase-one` | 固定样例 seed、读取、replay、validate-evidence、media-probe |
| `/api/v1/projects/{id}/materials` | 受控视频上传、持久分析、检索、授权预览及证据导出 |
| `/api/v1/projects/{id}/events`、`/search`、`/shooting-checklist`、`/shooting/analyze-frame`、`/intent`、`/storyboard`、`/reshoot-tasks` | 第三至五阶段：生活事件、语义检索、双轨摄影指导、意图与故事板 |
| `/api/v1/reshoot-tasks/{id}` | 补拍任务状态更新与素材回流完成 |

通用错误包含 `error.code/message/retryable/details` 和 `request_id`；响应带 `X-Request-ID`、`Cache-Control: no-store`。请求校验错误不回显密码或令牌。鉴权细节和本地启动见[API 说明](../../services/api/README.md)。

详细设计中的分块/对象存储上传、故事规划、编辑草案发布、工作流恢复等接口仍是后续目标；当前未通过路由暴露，不能由 OpenAPI 的存在推断已经实现全部设计。

## 第二阶段路由

以下相对于 `/api/v1/projects/{project_id}/materials`。读取需要项目访问权，上传、重新分析、打标签和证据导出需要写入权限。

| 方法与路径 | 参数与返回 |
| --- | --- |
| `POST /assets` | 查询 `name/source/rights_confirmed`，请求体为 `application/octet-stream`；返回 201、登记资产及最新状态。相同项目相同字节返回已有条目，`duplicate=true`，不重复排队或覆盖来源登记。 |
| `GET /assets` | 资产列表、当前活动分析及最新尝试；二者在新版本失败时可能不同。 |
| `GET /assets/{asset_id}/analyses` | 最近 50 代的阶段、尝试次数、错误、耗时和摘要。 |
| `POST /assets/{asset_id}/analyses` | 必须传 `Idempotency-Key`，成功 202；有分析进行中返回 409（同幂等键重放返回原结果）。 |
| `GET /search` | `q/asset_id/from_ms/to_ms/limit`，先过滤活动分析与源区间相交，再按转写、人工标签关键词排序；默认 20，最多 50。空查询可浏览；无命中返回空数组。 |
| `GET /segments/{segment_id}` | 读取指定已发布片段（含历史）；带原片哈希、分析版本及摘要、帧时间和上传者登记的来源。 |
| `POST /segments/{segment_id}/tags` | `{"label":"..."}`；仅向活动片段加入人工标签，不修改转写。 |
| `GET /segments/{segment_id}/frame` | 授权 JPEG 代表帧。 |
| `GET /analyses/{analysis_run_id}/preview` | 授权 MP4 代理，支持 `Range`（206）；不是原片下载或剪辑成片。 |
| `POST /evidence` | 提交明确复核过的 `bindings` 并返回共享 `EvidenceManifest`。拒绝越界、跨项目、错误版本和同资产跨版本混用；允许按同一成功历史版本复现。 |

目前限制为每项目 50 个视频，每段 20 个人工标签。`source` 是用户声明，不是服务验证的许可；不要提交带令牌/签名的 URL。搜索不自动判定语义或可用性；`semantic_support=unknown` 是候选默认。`queue_ms` 是首次领取减排队，`wall_ms` 含等待与处理；阶段处理耗时位于 `result.timing_ms`。Web 携带授权头下载受限代理至 Blob 后定位，尚未做流式预览客户端优化。

## 第三至五阶段路由

读取需要项目访问权；提取、清单、分析与生成需要写入权限。返回结构与 Pydantic 契约一致（`sw_contracts.creative`）。

| 方法与路径 | 参数与返回 |
| --- | --- |
| `POST /api/v1/projects/{p}/events/extract` | `{"force":false,"window_hours":2}`；按内容哈希复用 `segment_embeddings`，返回片段数、分组数、事件数、调用次数与 provider。`force=true` 强制重跑 VLM 与向量。 |
| `GET /api/v1/projects/{p}/events` | `event_type`/`mood` 过滤；按高光分排序，含 `segment_ids`。 |
| `POST /api/v1/projects/{p}/search` | `{"query":"...","target":"all|segments|events","top_k":10}`；返回片段与事件命中，含原始余弦 `similarity_score` 与融合 `fusion_score`。 |
| `POST /api/v1/projects/{p}/shooting-checklist` | `{"user_intent":"...","item_count":6}`；5~8 条清单，覆盖开场/发展/转折/高潮/收尾，`task_id` 唯一。 |
| `POST /api/v1/projects/{p}/shooting/analyze-frame` | `frame_base64`（可带 `data:` 前缀）；返回 `fast_track`（曝光、逆光、清晰度、抖动、三分法、耗时）与可选 `semantic_advice`。 |
| `POST /api/v1/projects/{p}/shooting/ws-token` | 使用 Bearer 访问令牌和项目读权限换取 `{token, expires_in}`，令牌仅供该项目的拍摄 WS 使用，有效期 300 秒。 |
| `WS /ws/projects/{p}/shooting` | 先 `ready`；每帧先回 `fast_track`，语义建议作为独立 `semantic_advice` 晚到；同项目 4 秒一次且禁止并发重入；鉴权失败以 4401/4404 关闭。 |
| `POST /api/v1/projects/{p}/intent` | `{"prompt_text":"...","target_duration_sec":180}`；返回解析后的 `CreativeIntent` 与递增 `revision`。 |
| `POST /api/v1/projects/{p}/storyboard/generate` | `{"coverage_threshold":0.6,"prompt_override":null}`；生成 4~6 节点图、覆盖自评与补拍任务，`version` 递增。 |
| `GET /api/v1/projects/{p}/storyboard` | 最新故事板、节点、边、覆盖报告与该版本的补拍任务。 |
| `GET /api/v1/projects/{p}/reshoot-tasks` | 项目内全部补拍任务，按优先级与创建时间排序。 |
| `PATCH /api/v1/reshoot-tasks/{id}` | `{"status":"pending|completed|skipped"}`；人工决定不会被重新生成覆盖。 |
| `POST /api/v1/reshoot-tasks/{id}/fulfill` | `{"new_asset_id":"..."}`；素材必须属于本项目且已有发布分段；素材必须匹配目标节点且该节点达到覆盖阈值，否则返回 422。成功后返回前后覆盖率、已完成任务与新故事板。 |

已知边界：语义相似度目前由词表哈希向量计算（`MOCK_AI` 离线、可复现），换成真实 embedding 服务需重新标定覆盖阈值；`semantic_advice` 的云端调用尚未接入重试与配额；补拍素材的拍摄时间和真实性仍需业务侧确认。

## 前端交接

- Android 原生 WS 握手发送 `Authorization: Bearer <access_token>`。浏览器先带 Bearer 调用 `POST /api/v1/projects/{id}/shooting/ws-token`，再连接 `wss://<域名>/ws/projects/{id}/shooting?token=<ws_token>`。查询参数拒绝 REST access JWT。处理每帧前会复核令牌有效期和项目读权限，失效时以 `4401` 关闭。
- 界面读取 `GET /api/v1/health` 的 `replay_enabled`。仅在值为 `true` 时显示 Phase 1 固定样例入口。
- Vue 公网部署将同源 `/api` 代理至后端，Cookie 刷新所需的 `WEB_ORIGINS` 显式列出前端 Origin（例如 `https://web.example.com`）。通配符 `*` 会禁用带凭证的 CORS。
- Docker 和 CI 安装相同的 `requirements.lock.txt`，Docker 随后使用 `--no-deps` 安装本项目。
- EDL 渲染默认同步执行。同版本已有同步渲染时返回 `409 VERSION_CONFLICT`。`sync=false` 保留 `200` 和 `method="deferred"`，响应会提示未创建后台任务。

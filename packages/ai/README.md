# ShadowWeaveAI `packages/ai` (`sw_ai`)

`sw_ai` 是 ShadowWeaveAI 的纯 Python AI 核心算法与编排治理包，覆盖成员 C 的第 1–8 阶段能力以及主线 PR #1 已合入的事件/摄影/叙事/剪辑引擎模块，不依赖 SQLAlchemy 或外部数据库驱动。

## 已有核心引擎（主线同步）

| 模块 | 职责 |
| --- | --- |
| `coverage.py` | 同项目证据解析、四态覆盖合成（`covered / insufficient / uncertain / missing`）、按素材合并重叠区间计时、上传与补拍验证分离。 |
| `events.py` | 片段语义增强（VLM 描述 + 1024 维 L2 归一化向量）、生活事件聚类、余弦语义检索。 |
| `shooting.py` | 双轨摄影指导：OpenCV 快速轨（亮度、逆光、清晰度、防抖、三分法）+ 节流 VLM 语义轨及拍前清单。 |
| `narrative.py` | 中文意图解析、4–5 节点叙事约束图、跨节点复用惩罚与补拍任务回流。 |
| `edl_engine.py` | 初始 EDL 生成、局部重规划求解与版本 diff。 |
| `director_graph.py` | LangGraph 多角色导演编排图骨架。 |
| `providers.py` / `lexicon.py` | 确定性中文场景词表与离线 mock / 云端 provider 抽象。 |

## 成员 C 第 1–8 阶段新增模块

| 阶段 | 模块 | 核心能力 | 对应测试 |
| --- | --- | --- | --- |
| Phase 1 | `governance.py` | 七角色 × 工具族权限矩阵（`TOOL_PERMISSION_MATRIX`）、禁用工具硬拒绝、提示注入检测与不可信文本引用隔离、受限单次 Schema 修复（禁止修复伪造证据或副作用键）。 | `tests/test_member_c_phase1_governance.py` |
| Phase 2 | `evidence_resolver.py` | 强制同项目隔离、单素材单 `analysis_run_id`、`[in_ms, out_ms)` 区间核验、关键词/语义混合检索、无答案查询余弦下限、禁止自动化 `model_observation` 自证为 `supported`。 | `tests/test_member_c_phase2_evidence.py` |
| Phase 3 | `storyboard.py`, `reshoot.py` | 全局故事板 DAG 顺序校验、跨节点复用与严格 `R0` 原始/调整后覆盖率双分母；四类缺口分类、先于排序的可行性门控（已结束活动禁止推荐摆拍重演）、字典序确定性补拍排序。 | `tests/test_member_c_phase3_coverage_reshoot.py` |
| Phase 4 | `local_replan.py` | 依赖图环检测、模糊全局指令识别、求解前锁定与范围冻结、求解后独立全片规范化比对（锁定保护率 100%、范围外变化率 0）、带 CAS 与 `payload_hash` 的草案确认门控。 | `tests/test_member_c_phase4_local_replan.py` |
| Phase 5 | `orchestration_guard.py` | 线程安全原子预算预扣/结算账本（默认完整创作 30 次、局部修改 6 次）、`operation_key`/`approval_id` 幂等检查点、`lease_token`/`graph_version`/取消围栏、有界重试。 | `tests/test_member_c_phase5_orchestration.py` |
| Phase 6 | `shooting_session.py` | 现场摄影会话控制器：按提示类型冷却防刷屏、用户静音类别、量化场景签名 VLM 缓存、云端失败优雅降级且本地快轨与云端 P95 指标拆分、任务清单推进。 | `tests/test_member_c_phase6_shooting.py` |
| Phase 7 | `reviewer.py`, `scenarios.py` | 确定性多轨审片（`hard_error`/`warning` 分离、空音轨/字幕标 `not_applicable`、BGM 掩蔽旁白与字幕超长/越界检测、跨版本不可变问题跟踪）及五类标准场景夹具。 | `tests/test_member_c_phase7_review_scenarios.py` |
| Phase 8 | `evaluation_harness.py` | 严格零分母 `None`（`N/A`）、`U_gap` 留在保守召回分母、`R0` 原始分母与硬失败指标统计；五场景离线确定性 `B/C/D1/D1b/D2/D3` 消融与 10 次故障注入套件。 | `tests/test_member_c_phase8_evaluation.py` |

## 离线评测运行

```bash
.venv/Scripts/python.exe scripts/run_member_c_evaluation.py
```

> 说明：离线评测默认 `provenance="synthetic_offline_benchmark"`、`model_called=false`、`human_blind_review=null`，仅验证算法机制与安全不变量，不构成真实商业模型效果或人工盲评结论。详见 [成员 C 第 1–8 阶段交付报告](../../docs/reports/member-c-phases-1-to-8.md)。

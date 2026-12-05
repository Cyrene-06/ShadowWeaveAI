# 成员 C 第 1–8 阶段交付与验证报告

| 项目 | 内容 |
| --- | --- |
| 负责范围 | 成员 C（`packages/ai`：角色治理、证据检索、覆盖与补拍闭环、局部重规划、编排可靠性、现场摄影会话、确定性审片与五场景、评测与消融套件） |
| 开发分支 | `feat/member-c-phases-1-to-8`（基于同步后的 `main` `e690054`） |
| 提交方式 | 每完成一个阶段独立验证并提交一次（共 8 次提交） |
| 真实性边界 | 全部离线评测标记为 `synthetic_offline_benchmark`、`model_called=false`、`human_blind_review=null`，未调用远端商业模型，未执行人工盲评 |

## 1. 八阶段交付清单与提交映射

| 阶段 | 提交说明 | 新增/更新核心模块 | 对应单元测试 |
| --- | --- | --- | --- |
| Phase 1 | `feat(ai): phase 1 add seven-role governance, tool matrix and prompt-injection guards` (`3feea66`) | `packages/ai/src/sw_ai/governance.py` | `tests/test_member_c_phase1_governance.py` |
| Phase 2 | `feat(ai): phase 2 add EvidenceResolver for grounded retrieval and provenance checks` (`e12666b`) | `packages/ai/src/sw_ai/evidence_resolver.py` | `tests/test_member_c_phase2_evidence.py` |
| Phase 3 | `feat(ai): phase 3 add global storyboard validation and feasibility-gated reshoot planner` (`a8ed6bd`) | `packages/ai/src/sw_ai/storyboard.py`, `packages/ai/src/sw_ai/reshoot.py` | `tests/test_member_c_phase3_coverage_reshoot.py` |
| Phase 4 | `feat(ai): phase 4 add dependency-aware local replanning guard and confirmation gate` (`af9be86`) | `packages/ai/src/sw_ai/local_replan.py` | `tests/test_member_c_phase4_local_replan.py` |
| Phase 5 | `feat(ai): phase 5 add orchestration budget ledger, checkpoint idempotency and fault fences` (`dbe5346`) | `packages/ai/src/sw_ai/orchestration_guard.py` | `tests/test_member_c_phase5_orchestration.py` |
| Phase 6 | `feat(ai): phase 6 add shooting session controller with cooldown, VLM cache and latency split` (`69ad08e`) | `packages/ai/src/sw_ai/shooting_session.py` | `tests/test_member_c_phase6_shooting.py` |
| Phase 7 | `feat(ai): phase 7 add deterministic multi-track reviewer and five-scenario fixtures` (`9be2c7c`) | `packages/ai/src/sw_ai/reviewer.py`, `packages/ai/src/sw_ai/scenarios.py` | `tests/test_member_c_phase7_review_scenarios.py` |
| Phase 8 | 本阶段提交 | `packages/ai/src/sw_ai/evaluation_harness.py`, `scripts/run_member_c_evaluation.py`, `packages/ai/README.md`, `docs/reports/member-c-phases-1-to-8.md` | `tests/test_member_c_phase8_evaluation.py` |

## 2. 离线五场景消融与可靠性注入结果（Synthetic Offline Benchmark）

通过 `.venv/Scripts/python.exe scripts/run_member_c_evaluation.py` 在 5 类场景（`campus`, `travel`, `family_friends`, `vlog`, `organization`）共 15 个必需节点（每场景 3 个，`N3` 构造缺失；`campus` 的 `N3` 为已结束事件）上运行确定性离线对照：

| 条件 | 状态 | 缺口精确率 | 保守召回率 (`TP/G`) | 必需事实可核验率 | `R0` 原始覆盖率 | 调整后覆盖率 | 补拍可执行建议率 | 验证通过率 | 锁定保护率 / 硬失败 | 范围外变化率 | 平均重算片段数 | 角色数 / 预算调用 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A | `requires_human_study` | — | — | — | — | — | — | — | — | — | — | — |
| B | 离线合成完成 | `N/A` (0/0) | `0.000` (0/5) | `0.000` (0/15) | `0.667` (10/15) | `0.667` (10/15) | `N/A` (0/0) | `N/A` (0/0) | `1.000` / 0 | `0.000` (0/10) | `3.0` | 3 / 15 |
| C | 离线合成完成 | `1.000` (5/5) | `1.000` (5/5) | `0.667` (10/15) | `0.933` (14/15) | `1.000` (14/14) | `1.000` (5/5) | `1.000` (4/4, 1 unable) | `1.000` / 0 | `0.000` (0/10) | `1.0` | 3 / 15 |
| D1 | 离线合成完成 | `N/A` (0/0) | `0.000` (0/5) | `0.000` (0/15) | `0.667` (10/15) | `0.667` (10/15) | `N/A` (0/0) | `N/A` (0/0) | `1.000` / 0 | `0.000` (0/10) | `1.0` | 3 / 15 |
| D1b | 离线合成完成 | `1.000` (5/5) | `1.000` (5/5) | `0.667` (10/15) | `0.933` (14/15) | `1.000` (14/14) | `0.800` (4/5, 1 pending) | `0.800` (4/5) | `1.000` / 0 | `0.000` (0/10) | `1.0` | 3 / 15 |
| D2 | 离线合成完成 | `1.000` (5/5) | `1.000` (5/5) | `0.667` (10/15) | `0.933` (14/15) | `1.000` (14/14) | `1.000` (5/5) | `1.000` (4/4, 1 unable) | `1.000` / 0 | `0.000` (0/10) | `3.0` | 3 / 15 |
| D3 | 离线合成完成 | `1.000` (5/5) | `1.000` (5/5) | `0.667` (10/15) | `0.933` (14/15) | `1.000` (14/14) | `1.000` (5/5) | `1.000` (4/4, 1 unable) | `1.000` / 0 | `0.000` (0/10) | `1.0` | 1 / 5 |

### 可靠性与重复提交注入（`docs/evaluation.md §5`）
- 注入瞬时错误：`10` 次（全部经 `execute_bounded_call` 有界重试恢复，10/10）。
- 重放相同 `approval_id`：`10` 次（全部经 `CheckpointGuard.apply_approval_once` 去重阻断，10/10）。
- 过期 `lease_token`：`10` 次（全部经租约围栏拒绝，10/10）。
- 重复提交有效版本数：**`0`**。

## 3. 机制对比结论（仅限离线合成夹具）

1. **证据覆盖与缺口检测（C vs B / D1）**：启用结构化证据核对后，缺失节点 `N3` 的召回率从 `0.0` 提升至 `1.0`，`R0` 原始覆盖率从 `10/15` 提升至 `14/15`（保留 1 个已结束事件在 `R0` 分母中，不通过静默跳过虚增 `R0`）。
2. **可行性门控与排序（C vs D1b）**：对已结束的校园毕业合影节点，`C` 通过 `feasibility_gate` 拒绝无效重演并建议替代方案，可执行建议率 `5/5`；无门控的 `D1b` 仍输出不可执行补拍，导致可执行建议率与提交通过率均为 `4/5`。
3. **局部影响传播（C vs D2）**：在保持相同锁定保护率 `100%`（0 硬失败）与范围外变化率 `0%` 的前提下，`C` 平均重算 `1.0` 个片段，而全片重规划 `D2` 平均重算 `3.0` 个片段。
4. **角色分工成本透明化（C vs D3）**：在共享相同内核与守卫时，单角色 `D3` 调用预算更少（5 次 vs 15 次），多角色分工的价值需在后续真实模型与复杂多轮任务中按盲评质量与失败恢复独立验证。

## 4. 明确限制与待实测项（按 `docs/evaluation.md §6` 披露）

- **尚未开展真实商业模型（Qwen-VL / 真实多模态 Embedding / 真实 LLM）在冻结数据集上的正式评测**；词表哈希向量上的相似度阈值在切换真实模型后必须重新标定。
- **尚未建成 15 组、300+ 段授权实拍视频与双人独立标注/第三人裁决的冻结测试集**（参见 `docs/evaluation-data.md`）。
- **尚未开展条件 A（人工/模板对照）与不少于 3 名评审者的匿名随机盲评**，当前没有任何真实用户主观质量结论。
- 端到端视频导出 P95、真机摄像头 30 帧/秒本地延迟与网络弱网真机中断恢复需在联调环境中独立采集并入档。

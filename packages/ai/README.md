# 覆盖与角色约束内核

`src/sw_ai/coverage.py` 实现：同项目证据解析入口、四态覆盖合成、按素材合并重叠区间计时、上传与补拍验证分离，以及七角色信封的证据/副作用约束。

覆盖状态为 `covered / insufficient / uncertain / missing`。检索未完成不能判为 missing。语义支持和质量可用标记来自显式人工固定输入，本包尚未接入真实素材理解模型。

补拍验证绑定任务修订、故事修订、分析引用和重新计算的覆盖报告。调用方提供的成功分析集合必须由未来业务服务从可信持久化事实取得；当前用于离线规则回放，不提供客户端自证完成接口。

共享引用校验实际位于 `sw_contracts.validation`，媒体包无须依赖 AI 包。七角色尚无 LangGraph 运行图、模型预算或恢复执行器；接口边界及后续工作见 [Agent 设计](../../docs/design/agent-design.md)。

## 第三至五阶段：事件、摄影与叙事

新增四个模块，全部纯 CPU，没有 `torch`/`librosa`，唯一重依赖是 `opencv-python-headless`：

| 模块 | 内容 |
| --- | --- |
| `events.py` | 片段语义增强（VLM 描述 + 1024 维 L2 归一化向量）、按素材/场景/时间窗聚类生活事件、自然语言余弦语义检索。`SegmentRecord` 直接对接 `media_catalog`/`segments`/`media_observations`，算法不依赖 SQLAlchemy。 |
| `shooting.py` | 双轨摄影指导：OpenCV 快速轨（暗光、过曝、逆光、清晰度、防抖、三分法，预算 80 ms）+ 4 秒节流且防并发重入的 VLM 语义轨，以及 5~8 条拍摄前清单。 |
| `narrative.py` | 中文意图解析、4~5 节点叙事约束图、覆盖率自评与跨节点复用惩罚、缺失检测与可执行补拍任务、补拍回流重算覆盖率。 |
| `lexicon.py` / `providers.py` | 确定性中文场景词表与 mock/云端 provider。`MOCK_AI=true` 时全程离线、同输入同输出。 |

二次提取按 `segment_embeddings.source_hash` 命中缓存，不再调用 VLM 与 embedding；只有显式 `force` 才重算。节点相似度窗口（0.10~0.30 映射为 0~1 覆盖）是在词表哈希向量上标定的，换成真实 embedding 服务后必须重新标定阈值，不能沿用当前数值。


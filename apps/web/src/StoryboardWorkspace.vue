<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import AppIcon from "./AppIcon.vue";

const props = defineProps<{ projectId: string; token: string }>();

type LifeEvent = {
  id: string;
  event_type: string;
  title: string;
  summary: string;
  mood: string | null;
  tags: string[];
  highlight_score: number;
  segment_ids: string[];
};

type SemanticSegmentHit = {
  segment_id: string;
  asset_id: string;
  name: string;
  in_ms: number;
  out_ms: number;
  caption: string;
  transcript: string;
  tags: string[];
  quality_score: number;
  similarity_score: number;
  fusion_score: number;
};

type SemanticEventHit = {
  event_id: string;
  event_type: string;
  title: string;
  summary: string;
  mood: string | null;
  highlight_score: number;
  segment_ids: string[];
  similarity_score: number;
  fusion_score: number;
};

type SemanticSearchResult = {
  query: string;
  target: string;
  dialect: string;
  segments: SemanticSegmentHit[];
  events: SemanticEventHit[];
  took_ms: number;
};

type ShootingChecklistItem = {
  task_id: string;
  stage: string;
  title: string;
  shot_type: string;
  camera_movement: string;
  composition_tip: string;
  suggested_duration_sec: number;
  target_mood: string;
  priority: number;
};

type ShootingChecklist = {
  theme: string;
  total: number;
  items: ShootingChecklistItem[];
  provider: string;
  model: string;
  latency_ms: number;
};

type IntentParseResult = {
  project_id: string;
  revision: number;
  intent: {
    theme: string;
    target_duration_sec: number;
    narrative_stages: string[];
    mood_arc: string[];
    visual_style: string;
    pacing: string;
    must_include: string[];
    user_constraints: string[];
  };
  provider: string;
  model: string;
  is_mock: boolean;
  latency_ms: number;
};

type NarrativeNode = {
  node_id: string;
  order_index: number;
  stage: string;
  title: string;
  goal: string;
  target_mood: string;
  duration_budget_sec: number;
  required_visuals: string[];
  shot_type: string;
  camera_movement: string;
  matched_segment_ids: string[];
  coverage_score: number;
  is_missing: boolean;
  missing_reason: string | null;
};

type NarrativeEdge = {
  from_node_id: string;
  to_node_id: string;
  transition_note: string;
};

type ReshootTask = {
  id: string;
  project_id: string;
  storyboard_id: string;
  node_id: string;
  node_stage: string;
  missing_reason: string;
  guidance_text: string;
  shot_type: string;
  camera_movement: string;
  target_mood: string;
  suggested_duration_sec: number;
  priority: "high" | "medium" | "low";
  status: "pending" | "completed" | "skipped";
  fulfilled_asset_id: string | null;
};

type StoryboardView = {
  id: string;
  project_id: string;
  version: number;
  outline_text: string;
  narrative_graph: {
    nodes: NarrativeNode[];
    edges: NarrativeEdge[];
    total_duration_budget_sec: number;
  };
  coverage_report: {
    overall_coverage: number;
    total_nodes: number;
    covered_nodes: number;
    missing_nodes: number;
    duplicate_penalty_applied: boolean;
    node_scores: Record<string, number>;
  };
  overall_coverage: number;
  missing_node_count: number;
  reshoot_tasks: ReshootTask[];
};

type MaterialAssetOption = {
  asset_id: string;
  name: string;
  active_analysis_id: string | null;
};

const lifecycle = new AbortController();
const busy = ref(false);
const error = ref("");
const notice = ref("");

const events = ref<LifeEvent[]>([]);
const searchQuery = ref("");
const searchTarget = ref<"all" | "segments" | "events">("all");
const searchResult = ref<SemanticSearchResult | null>(null);

const checklistIntent = ref("");
const checklistCount = ref(6);
const checklist = ref<ShootingChecklist | null>(null);

const promptText = ref("围绕已授权素材剪辑一段结构完整、节奏清晰的纪实短片。");
const targetDurationSec = ref(60);
const mood = ref<
  "" | "warm" | "nostalgic" | "upbeat" | "cinematic" | "calm" | "emotional"
>("");
const coverageThreshold = ref(0.6);

const parsedIntent = ref<IntentParseResult | null>(null);
const storyboard = ref<StoryboardView | null>(null);
const reshootTasks = ref<ReshootTask[]>([]);
const assets = ref<MaterialAssetOption[]>([]);
const fulfillAssetByTask = ref<Record<string, string>>({});

const readyAssets = computed(() =>
  assets.value.filter((a) => Boolean(a.active_analysis_id)),
);

const priorityLabels: Record<string, string> = {
  high: "高优",
  medium: "中优",
  low: "低优",
};

const statusLabels: Record<string, string> = {
  pending: "待补拍",
  completed: "已完成",
  skipped: "已略过",
};

const pct = (value: number) => `${Math.round(value * 100)}%`;

async function request(path: string, options: RequestInit = {}) {
  const headers = new Headers(options.headers);
  headers.set("Authorization", `Bearer ${props.token}`);
  if (options.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const res = await fetch(path, {
    ...options,
    headers,
    signal: lifecycle.signal,
  });
  if (!res.ok) {
    const data = await res.json().catch(() => ({}));
    throw new Error(data.error?.message || `请求失败（${res.status}）`);
  }
  return res.json();
}

async function run(work: () => Promise<void>) {
  if (busy.value) return;
  busy.value = true;
  error.value = "";
  notice.value = "";
  try {
    await work();
  } catch (e) {
    if (!(e instanceof DOMException && e.name === "AbortError")) {
      error.value = e instanceof Error ? e.message : "请求失败";
    }
  } finally {
    busy.value = false;
  }
}

async function refreshWorkspace() {
  const base = `/api/v1/projects/${props.projectId}`;
  const [evList, taskList, assetList] = await Promise.all([
    request(`${base}/events`),
    request(`${base}/reshoot-tasks`),
    request(`${base}/materials/assets`),
  ]);
  events.value = evList.items ?? [];
  reshootTasks.value = taskList ?? [];
  assets.value = assetList ?? [];

  const sbRes = await fetch(`${base}/storyboard`, {
    headers: { Authorization: `Bearer ${props.token}` },
    signal: lifecycle.signal,
  });
  if (sbRes.ok) {
    storyboard.value = await sbRes.json();
  } else if (sbRes.status === 404) {
    storyboard.value = null;
  } else {
    const data = await sbRes.json().catch(() => ({}));
    throw new Error(data.error?.message || `读取故事板失败（${sbRes.status}）`);
  }
}

onMounted(() => {
  void run(refreshWorkspace);
});

onBeforeUnmount(() => lifecycle.abort());

async function extractEvents(force = false) {
  await run(async () => {
    const res = await request(
      `/api/v1/projects/${props.projectId}/events/extract`,
      {
        method: "POST",
        body: JSON.stringify({ force, window_hours: 2.0 }),
      },
    );
    await refreshWorkspace();
    notice.value = `已聚合 ${res.events} 个生活事件（片段 ${res.segments}，新增强 ${res.enriched_segments}，缓存复用 ${res.skipped_segments}，provider: ${res.provider}）。`;
  });
}

async function runSemanticSearch() {
  if (!searchQuery.value.trim()) return;
  await run(async () => {
    searchResult.value = await request(
      `/api/v1/projects/${props.projectId}/search`,
      {
        method: "POST",
        body: JSON.stringify({
          query: searchQuery.value.trim(),
          target: searchTarget.value,
          top_k: 10,
        }),
      },
    );
  });
}

async function buildChecklist() {
  await run(async () => {
    checklist.value = await request(
      `/api/v1/projects/${props.projectId}/shooting-checklist`,
      {
        method: "POST",
        body: JSON.stringify({
          user_intent: checklistIntent.value.trim() || null,
          item_count: checklistCount.value,
        }),
      },
    );
    notice.value = `已生成 ${checklist.value?.total ?? 0} 条拍摄清单（主题：${checklist.value?.theme ?? ""}）。`;
  });
}

async function parseIntent() {
  await run(async () => {
    parsedIntent.value = await request(
      `/api/v1/projects/${props.projectId}/intent`,
      {
        method: "POST",
        body: JSON.stringify({
          prompt_text: promptText.value.trim(),
          target_duration_sec: targetDurationSec.value,
          mood: mood.value || null,
        }),
      },
    );
    notice.value = `意图已解析（Rev.${parsedIntent.value?.revision}，主题：${parsedIntent.value?.intent.theme}，${parsedIntent.value?.is_mock ? "离线规则/Mock" : parsedIntent.value?.provider}）。`;
  });
}

async function generateStoryboard() {
  await run(async () => {
    storyboard.value = await request(
      `/api/v1/projects/${props.projectId}/storyboard/generate`,
      {
        method: "POST",
        body: JSON.stringify({
          coverage_threshold: coverageThreshold.value,
          prompt_override: parsedIntent.value ? null : promptText.value.trim(),
        }),
      },
    );
    await refreshWorkspace();
    notice.value = `已生成故事板 v${storyboard.value?.version}，总覆盖率 ${pct(storyboard.value?.overall_coverage ?? 0)}，缺失节点 ${storyboard.value?.missing_node_count ?? 0} 个。`;
  });
}

async function updateTaskStatus(
  task: ReshootTask,
  status: "pending" | "completed" | "skipped",
) {
  await run(async () => {
    await request(`/api/v1/reshoot-tasks/${task.id}`, {
      method: "PATCH",
      body: JSON.stringify({ status }),
    });
    await refreshWorkspace();
    notice.value = `补拍任务「${task.node_stage}」已更新为 ${statusLabels[status]}（重新生成不会覆盖人工决定）。`;
  });
}

async function fulfillTask(task: ReshootTask) {
  const assetId = (fulfillAssetByTask.value[task.id] || "").trim();
  if (!assetId) return;
  await run(async () => {
    const res = await request(`/api/v1/reshoot-tasks/${task.id}/fulfill`, {
      method: "POST",
      body: JSON.stringify({ new_asset_id: assetId }),
    });
    storyboard.value = res.storyboard;
    fulfillAssetByTask.value[task.id] = "";
    await refreshWorkspace();
    notice.value = `补拍回流验证通过！总覆盖率从 ${pct(res.previous_coverage)} 提升至 ${pct(res.new_coverage)}，生成故事板 v${res.storyboard.version}。`;
  });
}
</script>

<template>
  <section
    id="storyboard-workspace"
    class="panel result-panel"
    aria-labelledby="storyboard-workspace-title"
  >
    <div class="section-title">
      <span class="section-icon"><AppIcon name="camera" /></span>
      <div>
        <p class="eyebrow">PHASE 3–5 · EVENTS, STORYBOARD &amp; RESHOOT LOOP</p>
        <h2 id="storyboard-workspace-title">语义事件、故事板覆盖与补拍闭环</h2>
      </div>
    </div>
    <p class="section-copy">
      基于已分析发布的真实片段聚合生活事件与语义检索，解析创作意图并生成故事板覆盖报告，驱动补拍任务与新素材回流验证。
    </p>

    <div class="material-buttons">
      <button
        type="button"
        class="button button-subtle small"
        :disabled="busy"
        @click="run(refreshWorkspace)"
      >
        <AppIcon name="refresh" :size="15" />刷新状态
      </button>
      <button
        type="button"
        class="button button-subtle small"
        :disabled="busy"
        @click="extractEvents(false)"
      >
        提取生活事件（复用缓存）
      </button>
      <button
        type="button"
        class="button button-subtle small"
        :disabled="busy"
        @click="extractEvents(true)"
      >
        强制重提取事件
      </button>
    </div>

    <p v-if="error" class="notice error" role="alert">{{ error }}</p>
    <p v-if="notice" class="notice" role="status">{{ notice }}</p>

    <!-- 1. Semantic Search & Events -->
    <article class="material-inspect">
      <div class="material-heading">
        <h3>1. 语义事件（{{ events.length }}）与融合检索</h3>
      </div>
      <form class="material-form" @submit.prevent="runSemanticSearch">
        <label>
          语义查询
          <input
            v-model="searchQuery"
            placeholder="例如 登月瞬间、校园毕业、海边日落"
            maxlength="400"
          />
        </label>
        <label>
          检索范围
          <select v-model="searchTarget">
            <option value="all">片段与事件</option>
            <option value="segments">仅片段</option>
            <option value="events">仅事件</option>
          </select>
        </label>
        <button
          class="button button-primary"
          :disabled="busy || !searchQuery.trim()"
        >
          语义检索
        </button>
      </form>

      <ul v-if="events.length" class="material-list">
        <li v-for="ev in events" :key="ev.id" class="material-item">
          <div>
            <strong>{{ ev.title }}</strong> · {{ ev.event_type }}
            <span class="pill">高光 {{ ev.highlight_score.toFixed(1) }}</span>
            <span v-if="ev.mood" class="pill">{{ ev.mood }}</span>
            <p class="muted">
              {{ ev.summary }} · 关联片段 {{ ev.segment_ids.length }} 个
              <template v-if="ev.tags.length">
                · 标签：{{ ev.tags.join("、") }}
              </template>
            </p>
          </div>
        </li>
      </ul>
      <p v-else class="muted">
        暂无生活事件。请先在上方「素材证据链」上传并分析视频，再点击「提取生活事件」。
      </p>

      <details v-if="searchResult" open>
        <summary>
          检索结果（{{ searchResult.segments.length }} 片段 /
          {{ searchResult.events.length }} 事件 ·
          {{ searchResult.took_ms.toFixed(1) }} ms）
        </summary>
        <ul v-if="searchResult.segments.length" class="material-list">
          <li
            v-for="hit in searchResult.segments"
            :key="hit.segment_id"
            class="material-item"
          >
            <div>
              <strong>{{ hit.name }}</strong> ·
              {{ (hit.in_ms / 1000).toFixed(1) }}–{{
                (hit.out_ms / 1000).toFixed(1)
              }}s
              <span class="pill">融合 {{ hit.fusion_score.toFixed(2) }}</span>
              <span class="pill"
                >余弦 {{ hit.similarity_score.toFixed(2) }}</span
              >
              <p class="muted">
                {{ hit.caption || hit.transcript || "无摘要" }}
              </p>
            </div>
          </li>
        </ul>
      </details>
    </article>

    <!-- 2. Intent & Storyboard Generation -->
    <article class="material-inspect">
      <div class="material-heading">
        <h3>2. 创作意图解析与智能故事板生成</h3>
      </div>
      <form class="material-form" @submit.prevent="parseIntent">
        <label>
          创作目标描述
          <input v-model="promptText" required maxlength="2000" />
        </label>
        <label>
          目标时长（秒）
          <input
            v-model.number="targetDurationSec"
            type="number"
            min="5"
            max="3600"
          />
        </label>
        <label>
          情绪基调
          <select v-model="mood">
            <option value="">自动推断</option>
            <option value="warm">warm</option>
            <option value="nostalgic">nostalgic</option>
            <option value="upbeat">upbeat</option>
            <option value="cinematic">cinematic</option>
            <option value="calm">calm</option>
            <option value="emotional">emotional</option>
          </select>
        </label>
        <label>
          覆盖阈值
          <input
            v-model.number="coverageThreshold"
            type="number"
            min="0.1"
            max="1"
            step="0.05"
          />
        </label>
        <button class="button button-subtle" :disabled="busy">解析意图</button>
        <button
          type="button"
          class="button button-primary"
          :disabled="busy"
          @click="generateStoryboard"
        >
          生成故事板与覆盖评估
        </button>
      </form>

      <div v-if="parsedIntent" class="notice">
        <strong>意图 Rev.{{ parsedIntent.revision }}：</strong>
        主题「{{ parsedIntent.intent.theme }}」· 时长
        {{ parsedIntent.intent.target_duration_sec }}s · 节奏
        {{ parsedIntent.intent.pacing }} · 阶段：{{
          parsedIntent.intent.narrative_stages.join(" → ")
        }}
        <span class="pill">{{
          parsedIntent.is_mock ? "MOCK/规则" : parsedIntent.provider
        }}</span>
      </div>

      <template v-if="storyboard">
        <div class="notice">
          <strong>故事板 v{{ storyboard.version }}：</strong>
          总覆盖率 {{ pct(storyboard.overall_coverage) }}（已覆盖
          {{ storyboard.coverage_report.covered_nodes }} /
          {{ storyboard.coverage_report.total_nodes }}，缺失
          {{ storyboard.missing_node_count }}）· 总预算
          {{ storyboard.narrative_graph.total_duration_budget_sec.toFixed(1) }}s
          <span
            v-if="storyboard.coverage_report.duplicate_penalty_applied"
            class="pill"
            >已应用跨节点重复惩罚</span
          >
        </div>
        <p class="muted">{{ storyboard.outline_text }}</p>
        <ul class="material-list">
          <li
            v-for="node in storyboard.narrative_graph.nodes"
            :key="node.node_id"
            class="material-item"
          >
            <div>
              <strong>
                {{ node.order_index + 1 }}. [{{ node.stage }}] {{ node.title }}
              </strong>
              <span class="pill">
                {{ node.is_missing ? "缺失" : "已覆盖" }} ·
                {{ pct(node.coverage_score) }}
              </span>
              <span class="pill"
                >{{ node.shot_type }} / {{ node.camera_movement }} ·
                {{ node.duration_budget_sec.toFixed(1) }}s</span
              >
              <p class="muted">
                目标：{{ node.goal }} · 匹配片段
                {{ node.matched_segment_ids.length }} 个
                <template v-if="node.missing_reason">
                  · 缺口原因：{{ node.missing_reason }}
                </template>
              </p>
            </div>
          </li>
        </ul>
      </template>
      <p v-else class="muted">
        尚未生成故事板，点击「生成故事板与覆盖评估」开始。
      </p>
    </article>

    <!-- 3. Reshoot Tasks & Fulfill Loop -->
    <article class="material-inspect">
      <div class="material-heading">
        <h3>3. 补拍任务与素材回流验证（{{ reshootTasks.length }}）</h3>
      </div>
      <p v-if="!reshootTasks.length" class="muted">
        当前项目没有补拍任务；当故事板节点低于覆盖阈值时会自动生成。
      </p>
      <ul v-else class="material-list">
        <li v-for="task in reshootTasks" :key="task.id" class="material-item">
          <div>
            <strong>[{{ task.node_stage }}] {{ task.node_id }}</strong>
            <span class="pill">{{
              priorityLabels[task.priority] ?? task.priority
            }}</span>
            <span class="pill">{{
              statusLabels[task.status] ?? task.status
            }}</span>
            <span class="pill"
              >{{ task.shot_type }} / {{ task.camera_movement }} /
              {{ task.suggested_duration_sec }}s</span
            >
            <p>{{ task.guidance_text }}</p>
            <p class="muted">
              缺口原因：{{ task.missing_reason }}
              <template v-if="task.fulfilled_asset_id">
                · 回流素材：{{ task.fulfilled_asset_id }}
              </template>
            </p>
            <div class="material-buttons">
              <template v-if="task.status === 'pending'">
                <select
                  v-model="fulfillAssetByTask[task.id]"
                  aria-label="选择回流素材"
                >
                  <option value="">选择已分析素材回流验证…</option>
                  <option
                    v-for="asset in readyAssets"
                    :key="asset.asset_id"
                    :value="asset.asset_id"
                  >
                    {{ asset.name }}（{{ asset.asset_id.slice(0, 8) }}…）
                  </option>
                </select>
                <button
                  type="button"
                  class="button button-primary small"
                  :disabled="busy || !fulfillAssetByTask[task.id]"
                  @click="fulfillTask(task)"
                >
                  回流并重算覆盖
                </button>
                <button
                  type="button"
                  class="button button-subtle small"
                  :disabled="busy"
                  @click="updateTaskStatus(task, 'skipped')"
                >
                  标记略过
                </button>
              </template>
              <button
                v-else-if="task.status === 'skipped'"
                type="button"
                class="button button-subtle small"
                :disabled="busy"
                @click="updateTaskStatus(task, 'pending')"
              >
                恢复待补拍
              </button>
            </div>
          </div>
        </li>
      </ul>
    </article>

    <!-- 4. Shooting Checklist -->
    <details>
      <summary>4. 拍摄指导清单生成（Phase 4）</summary>
      <form class="material-form" @submit.prevent="buildChecklist">
        <label>
          拍摄意图补充
          <input
            v-model="checklistIntent"
            placeholder="例如 校园毕业季告别短片"
            maxlength="400"
          />
        </label>
        <label>
          清单条数（5–8）
          <input
            v-model.number="checklistCount"
            type="number"
            min="5"
            max="8"
          />
        </label>
        <button class="button button-subtle" :disabled="busy">
          生成拍摄清单
        </button>
      </form>
      <ul v-if="checklist" class="material-list">
        <li
          v-for="item in checklist.items"
          :key="item.task_id"
          class="material-item"
        >
          <div>
            <strong
              >#{{ item.priority }} [{{ item.stage }}] {{ item.title }}</strong
            >
            <span class="pill"
              >{{ item.shot_type }} / {{ item.camera_movement }} /
              {{ item.suggested_duration_sec }}s</span
            >
            <p class="muted">{{ item.composition_tip }}</p>
          </div>
        </li>
      </ul>
    </details>
  </section>
</template>

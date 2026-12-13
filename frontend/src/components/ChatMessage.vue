<script setup>
import { computed, defineAsyncComponent, ref } from 'vue'
import { marked } from 'marked'
import DOMPurify from 'dompurify'

const ChartBlock = defineAsyncComponent(() => import('./ChartBlock.vue'))

const props = defineProps({
  role: {
    type: String,
    required: true,
    validator: (value) => ['user', 'agent', 'error'].includes(value)
  },
  content: {
    type: String,
    required: true
  },
  createdAt: {
    type: String,
    default: ''
  },
  charts: {
    type: Array,
    default: () => []
  },
  csvExports: {
    type: Array,
    default: () => []
  },
  nextActions: {
    type: Array,
    default: () => []
  },
  intentConfirm: {
    type: Object,
    default: null
  },
  reportPick: {
    type: Object,
    default: null
  },
  isLatestAgent: {
    type: Boolean,
    default: false
  }
})

const emit = defineEmits([
  'select-action',
  'confirm-intent',
  'confirm-report',
  'preview-csv',
  'download-csv'
])

const selectedChartIds = ref([])
const reportConfirmed = ref(false)
const intentConfirmed = ref(false)

const toggleReportChart = (chartId) => {
  if (reportConfirmed.value) return
  const idx = selectedChartIds.value.indexOf(chartId)
  if (idx >= 0) {
    selectedChartIds.value.splice(idx, 1)
  } else {
    selectedChartIds.value.push(chartId)
  }
}

const submitReportPick = () => {
  if (reportConfirmed.value) return
  const ids =
    selectedChartIds.value.length > 0
      ? [...selectedChartIds.value]
      : (props.reportPick?.charts || []).map((c) => c.chart_id)
  reportConfirmed.value = true
  emit('confirm-report', ids)
}

const chooseIntentOption = (opt) => {
  if (intentConfirmed.value) return
  intentConfirmed.value = true
  emit('confirm-intent', opt)
}

const formattedTime = computed(() => {
  if (!props.createdAt) return ''
  const date = new Date(props.createdAt)
  if (Number.isNaN(date.getTime())) return ''
  const now = new Date()
  const isToday =
    date.getFullYear() === now.getFullYear() &&
    date.getMonth() === now.getMonth() &&
    date.getDate() === now.getDate()
  const pad = (n) => String(n).padStart(2, '0')
  const timePart = `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
  if (isToday) return timePart
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
})

const isThinkingExpanded = ref(false)

const toggleThinking = () => {
  isThinkingExpanded.value = !isThinkingExpanded.value
}

const parsedMessage = computed(() => {
  const rawContent = props.content || ''
  const thoughts = []

  const closedRegex = /<(plan|plan_update|thought)>([\s\S]*?)<\/\1>/g
  let match
  while ((match = closedRegex.exec(rawContent)) !== null) {
    thoughts.push({
      type: match[1],
      content: match[2].trim(),
      isComplete: true
    })
  }

  let mainContent = rawContent.replace(closedRegex, '')

  const unclosedRegex = /<(plan|plan_update|thought)>([\s\S]*)$/
  const unclosedMatch = mainContent.match(unclosedRegex)

  if (unclosedMatch) {
    const contentInside = unclosedMatch[2].trim()
    if (contentInside || unclosedMatch[0].length > 10) {
      thoughts.push({
        type: unclosedMatch[1],
        content: contentInside,
        isComplete: false
      })
    }
    mainContent = mainContent.replace(unclosedRegex, '')
  }

  const rawHtml = DOMPurify.sanitize(marked.parse(mainContent.trim() || ''))
  const wrappedHtml = rawHtml
    .replace(/<table>/g, '<div class="md-table-wrap"><table>')
    .replace(/<\/table>/g, '</table></div>')

  return {
    thoughts,
    hasThoughts: thoughts.length > 0,
    isStillThinking: thoughts.some((t) => !t.isComplete),
    mainHtml: wrappedHtml
  }
})

const getThoughtLabel = (type) => {
  switch (type) {
    case 'plan':
      return '分析计划'
    case 'plan_update':
      return '调整计划'
    case 'thought':
      return '推理过程'
    default:
      return '思考中'
  }
}
</script>

<template>
  <div :class="['msg', role === 'user' ? 'msg-user' : 'msg-assistant', { 'msg-error': role === 'error' }]">
    <span v-if="role !== 'user'" class="msg-mark" aria-hidden="true">
      <svg class="od-icon"><use href="#codex-icon-terminal-light-16" /></svg>
    </span>

    <div v-if="role === 'user'" class="msg-user-wrap">
      <div class="msg-bubble">{{ content }}</div>
      <div v-if="formattedTime" class="msg-time">{{ formattedTime }}</div>
    </div>

    <div v-else class="msg-body">
      <div v-if="role === 'agent' && parsedMessage.hasThoughts" class="thought-wrap">
        <button
          type="button"
          class="thought-toggle"
          :class="{ 'is-active': isThinkingExpanded }"
          @click="toggleThinking"
        >
          <svg class="od-icon chevron" aria-hidden="true">
            <use href="#codex-icon-chevron-down-lg-light-16" />
          </svg>
          <span>推理与工具过程 ({{ parsedMessage.thoughts.length }})</span>
          <span v-if="parsedMessage.isStillThinking" class="pulsing-dot"></span>
        </button>

        <div v-if="isThinkingExpanded" class="thought-box">
          <div v-for="(thought, idx) in parsedMessage.thoughts" :key="idx" class="thought-step">
            <div class="step-header">
              <span class="step-dot" :class="{ thinking: !thought.isComplete }"></span>
              <span>{{ getThoughtLabel(thought.type) }}</span>
            </div>
            <pre class="step-body">{{ thought.content }}<span v-if="!thought.isComplete" class="cursor">_</span></pre>
          </div>
        </div>
      </div>

      <div v-if="role === 'error'" class="error-banner">{{ content }}</div>

      <template v-else>
        <div v-if="charts && charts.length > 0" class="charts-wrap">
          <ChartBlock v-for="c in charts" :key="c.chart_id" :chart="c" />
        </div>

        <div
          v-if="parsedMessage.mainHtml"
          class="markdown-body"
          v-html="parsedMessage.mainHtml"
        ></div>
        <div v-else-if="!charts || charts.length === 0" class="typing" aria-label="正在生成回复">
          <span></span>
          <span></span>
          <span></span>
        </div>

        <div
          v-if="csvExports && csvExports.length > 0 && (parsedMessage.mainHtml || createdAt)"
          class="export-bar"
        >
          <div v-for="exp in csvExports" :key="exp.file_id" class="export-item">
            <span class="export-meta">
              完整明细共 {{ exp.row_count }} 条（页面默认展示前 20 条）
            </span>
            <div class="export-btns">
              <button type="button" class="chip-btn" @click="emit('preview-csv', exp)">
                在线查看更多
              </button>
              <button type="button" class="chip-btn primary" @click="emit('download-csv', exp)">
                下载 CSV
              </button>
            </div>
          </div>
        </div>

        <div v-if="intentConfirm && intentConfirm.options?.length" class="card-panel">
          <div class="card-panel-title">请确认分析口径：</div>
          <div class="card-options">
            <button
              v-for="opt in intentConfirm.options"
              :key="opt"
              type="button"
              class="chip-btn"
              :disabled="intentConfirmed"
              @click="chooseIntentOption(opt)"
            >
              {{ opt }}
            </button>
          </div>
        </div>

        <div v-if="reportPick && reportPick.charts?.length" class="card-panel">
          <div class="card-panel-title">
            选择要纳入报告的图表（未勾选则默认全部纳入）：
          </div>
          <div class="report-pick-list">
            <label
              v-for="ch in reportPick.charts"
              :key="ch.chart_id"
              class="report-pick-item"
              :class="{ checked: selectedChartIds.includes(ch.chart_id) }"
            >
              <input
                type="checkbox"
                :disabled="reportConfirmed"
                :checked="selectedChartIds.includes(ch.chart_id)"
                @change="toggleReportChart(ch.chart_id)"
              />
              <span class="pick-title">{{ ch.title }}</span>
              <span class="pick-meta">{{ ch.chart_type }} · {{ ch.data_points }} 项</span>
            </label>
          </div>
          <div class="report-pick-footer">
            <button
              type="button"
              class="chip-btn primary"
              :disabled="reportConfirmed"
              @click="submitReportPick"
            >
              {{ reportConfirmed ? '已提交生成' : '确认生成报告' }}
            </button>
          </div>
        </div>

        <div
          v-if="isLatestAgent && nextActions && nextActions.length > 0"
          class="next-actions-bar"
        >
          <span class="next-label">下一步分析：</span>
          <button
            v-for="act in nextActions"
            :key="act.id"
            type="button"
            class="chip-btn"
            @click="emit('select-action', act)"
          >
            {{ act.label }}
          </button>
        </div>
      </template>

      <div v-if="formattedTime" class="msg-time">{{ formattedTime }}</div>
    </div>
  </div>
</template>

<style scoped>
.msg {
  display: flex;
  gap: var(--space-3);
  width: 100%;
}

.msg-user {
  justify-content: flex-end;
}

.msg-user-wrap {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  max-width: 82%;
}

.msg-bubble {
  padding: 10px 18px;
  background: var(--app-elev);
  color: var(--app-fg);
  border-radius: var(--radius-composer);
  font-size: var(--text-base);
  line-height: 1.55;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.export-bar,
.card-panel,
.next-actions-bar {
  margin-top: 10px;
  padding: 10px 12px;
  border: 1px solid #e5e7eb;
  border-radius: 10px;
  background: #f9fafb;
}

.export-item {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.export-meta,
.next-label {
  font-size: 12px;
  color: #6b7280;
}

.export-btns,
.card-options,
.next-actions-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.card-panel-title {
  font-size: 13px;
  font-weight: 600;
  margin-bottom: 8px;
  color: #374151;
}

.report-pick-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.report-pick-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 10px;
  background: #fff;
  border: 1px solid #e5e7eb;
  border-radius: 8px;
  cursor: pointer;
  font-size: 13px;
}

.report-pick-item.checked {
  border-color: #1a73e8;
  background: #eff6ff;
}

.pick-title {
  flex: 1;
  font-weight: 500;
}

.pick-meta {
  font-size: 12px;
  color: #6b7280;
}

.report-pick-footer {
  margin-top: 10px;
  display: flex;
  justify-content: flex-end;
}

.chip-btn {
  padding: 5px 12px;
  border-radius: 999px;
  border: 1px solid #d1d5db;
  background: #fff;
  color: #1f2937;
  font-size: 12px;
  cursor: pointer;
  transition: all 0.15s ease;
}

.chip-btn:hover:not(:disabled) {
  border-color: #1a73e8;
  color: #1a73e8;
}

.chip-btn.primary {
  background: #1a73e8;
  border-color: #1a73e8;
  color: #fff;
}

.chip-btn:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.msg-assistant {
  align-items: flex-start;
}

.msg-mark {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  flex: none;
  margin-top: 2px;
  border-radius: 8px;
  background: var(--app-elev);
  color: var(--app-fg-muted);
}
.msg-mark .od-icon {
  --od-icon-size: 14px;
}

.msg-body {
  display: grid;
  gap: var(--space-2);
  min-width: 0;
  width: 100%;
}

.msg-time {
  font-size: 11.5px;
  color: var(--app-fg-tertiary);
  margin-top: 2px;
  user-select: none;
}

.error-banner {
  padding: 10px 14px;
  border-radius: var(--radius-sm);
  background: var(--danger-soft);
  color: var(--danger);
  border: 1px solid color-mix(in oklab, var(--danger) 28%, transparent);
  font-size: 14px;
}

/* 思维链折叠 */
.thought-wrap {
  width: 100%;
}

.thought-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 28px;
  padding: 0 10px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--app-line);
  background: var(--app-side);
  color: var(--app-fg-muted);
  font-size: 12.5px;
  font-weight: 500;
  transition: background-color var(--motion-fast) var(--ease-standard),
              color var(--motion-fast) var(--ease-standard),
              border-color var(--motion-fast) var(--ease-standard);
}
.thought-toggle:hover {
  background: var(--app-hover);
  color: var(--app-fg);
}
.thought-toggle.is-active {
  border-color: var(--app-accent);
  background: var(--app-accent-soft);
  color: var(--app-accent-text);
}
.thought-toggle .chevron {
  --od-icon-size: 12px;
  transition: transform var(--motion-fast) var(--ease-standard);
  transform: rotate(-90deg);
}
.thought-toggle.is-active .chevron {
  transform: rotate(0deg);
}

.pulsing-dot {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--app-accent);
  animation: pulse 1.4s infinite;
}

.thought-box {
  margin-top: 6px;
  padding: 10px 12px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--app-line-soft);
  background: var(--app-side);
  max-height: 360px;
  overflow-y: auto;
  display: grid;
  gap: 10px;
}

.thought-step {
  display: grid;
  gap: 4px;
}

.step-header {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--app-fg-tertiary);
}

.step-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--app-line);
}
.step-dot.thinking {
  background: var(--app-accent);
  animation: pulse 1.4s infinite;
}

.step-body {
  margin: 0;
  padding: 8px 10px;
  border-radius: 6px;
  border: 1px solid var(--app-line-soft);
  background: var(--app-panel);
  color: var(--app-fg-soft);
  font-size: 12.5px;
  line-height: 1.55;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.cursor {
  animation: blink 1s step-end infinite;
}

/* 加载动画 */
.typing {
  display: inline-flex;
  gap: 4px;
  align-items: center;
  height: 24px;
}
.typing span {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--app-fg-tertiary);
  animation: typing-bounce 1.2s infinite var(--ease-standard);
}
.typing span:nth-child(2) { animation-delay: 120ms; }
.typing span:nth-child(3) { animation-delay: 240ms; }

@keyframes typing-bounce {
  0%, 60%, 100% { transform: translateY(0); opacity: 0.45; }
  30% { transform: translateY(-4px); opacity: 1; }
}
@keyframes pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.4; }
}
@keyframes blink {
  0%, 100% { opacity: 1; }
  50% { opacity: 0; }
}

/* Markdown 正文 */
.markdown-body {
  width: 100%;
  color: var(--app-fg);
  font-size: var(--text-base);
  line-height: 1.65;
  overflow-wrap: anywhere;
}
.markdown-body :deep(p) {
  margin: 0 0 0.75em;
}
.markdown-body :deep(p:last-child) {
  margin-bottom: 0;
}
.markdown-body :deep(ul),
.markdown-body :deep(ol) {
  margin: 0.4em 0 0.75em;
  padding-left: 1.4em;
}
.markdown-body :deep(code) {
  padding: 2px 5px;
  border-radius: 4px;
  background: var(--app-elev);
  font-size: 0.88em;
}
.markdown-body :deep(pre) {
  margin: 0.8em 0;
  padding: 12px 14px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--app-line-soft);
  background: var(--app-elev);
  overflow-x: auto;
  font-size: 13px;
  line-height: 1.6;
}
.markdown-body :deep(pre code) {
  padding: 0;
  background: transparent;
}
.markdown-body :deep(.md-table-wrap) {
  width: 100%;
  overflow-x: auto;
  margin: 0.8em 0;
  border: 1px solid var(--app-line);
  border-radius: var(--radius-sm);
}
.markdown-body :deep(table) {
  display: table;
  width: 100%;
  border-collapse: collapse;
  margin: 0;
  font-size: 13px;
}
.markdown-body :deep(th),
.markdown-body :deep(td) {
  padding: 8px 12px;
  border-bottom: 1px solid var(--app-line-soft);
  border-right: 1px solid var(--app-line-soft);
  text-align: start;
  white-space: nowrap;
}
.markdown-body :deep(th:last-child),
.markdown-body :deep(td:last-child) {
  border-right: 0;
}
.markdown-body :deep(tbody tr:last-child td) {
  border-bottom: 0;
}
.markdown-body :deep(th) {
  background: var(--app-elev);
  color: var(--app-fg-muted);
  font-size: 12px;
  font-weight: 600;
}
.markdown-body :deep(tbody tr:hover td) {
  background: var(--app-hover);
}
</style>

<script setup>
import { ref, computed, nextTick, onMounted, onBeforeUnmount } from 'vue'
import ChatMessage from './ChatMessage.vue'
import CsvPreviewModal from './CsvPreviewModal.vue'

const OUTPUT_LEVELS = [
  { id: 'text', label: '文字', desc: '简洁结论与数据表格', icon: '#od-icon-level-text-16' },
  { id: 'chart', label: '图表', desc: '侧重可视化图表呈现', icon: '#od-icon-level-chart-16' },
  { id: 'report', label: '报告', desc: '结构化深度分析报告', icon: '#od-icon-level-report-16' }
]

const props = defineProps({
  commonQueries: { type: Array, default: () => [] }
})

const emit = defineEmits(['message-sent'])

const messages = ref([])
const inputMessage = ref('')
const isLoading = ref(false)
const isStopping = ref(false)
const canResume = ref(false)
const abortController = ref(null)
const chatContainer = ref(null)
const composerInput = ref(null)
const sessionId = ref(null)
const csvPreviewVisible = ref(false)
const csvPreviewTarget = ref(null)

const savedLevel = localStorage.getItem('outputLevel')
const outputLevel = ref(
  OUTPUT_LEVELS.some((l) => l.id === savedLevel) ? savedLevel : 'text'
)
const isLevelMenuOpen = ref(false)
const levelWrapRef = ref(null)

const currentLevel = computed(
  () => OUTPUT_LEVELS.find((l) => l.id === outputLevel.value) || OUTPUT_LEVELS[0]
)

const selectOutputLevel = (levelId) => {
  outputLevel.value = levelId
  localStorage.setItem('outputLevel', levelId)
  isLevelMenuOpen.value = false
}

const handleDocumentClick = (e) => {
  if (isLevelMenuOpen.value && levelWrapRef.value && !levelWrapRef.value.contains(e.target)) {
    isLevelMenuOpen.value = false
  }
}

onMounted(() => {
  document.addEventListener('click', handleDocumentClick)
})

onBeforeUnmount(() => {
  document.removeEventListener('click', handleDocumentClick)
})

const isHomeView = computed(() => messages.value.length === 0)

const scrollToBottom = async () => {
  await nextTick()
  if (chatContainer.value) {
    chatContainer.value.scrollTop = chatContainer.value.scrollHeight
  }
}

const autosize = async () => {
  await nextTick()
  const el = composerInput.value
  if (!el) return
  el.style.height = 'auto'
  el.style.height = Math.min(el.scrollHeight, 200) + 'px'
}

const fillPrompt = async (text) => {
  inputMessage.value = text
  await autosize()
  composerInput.value?.focus()
}

const startNewChat = () => {
  sessionId.value = null
  canResume.value = false
  messages.value = []
  inputMessage.value = ''
  autosize()
}

const loadSession = async (sid) => {
  sessionId.value = sid
  canResume.value = false
  isLoading.value = true
  const token = localStorage.getItem('token')
  try {
    const response = await fetch(`http://localhost:8000/api/v1/sessions/${sid}`, {
      headers: { Authorization: `Bearer ${token}` }
    })
    if (response.ok) {
      const data = await response.json()
      const mergedMessages = []
      let lastAgentMsg = null

      data.messages.forEach((m) => {
        if (m.role === 'system') return

        if (m.role === 'user') {
          mergedMessages.push({
            role: 'user',
            content: m.content,
            createdAt: m.created_at || ''
          })
          lastAgentMsg = null
        } else {
          if (m.role === 'assistant' && Array.isArray(m.tool_calls) && m.tool_calls.length > 0) {
            return
          }
          let content = m.content || ''
          if (m.role === 'tool') {
            content = `\n<thought>🔧 工具执行结果: ${content}</thought>\n`
          }

          if (lastAgentMsg) {
            lastAgentMsg.content += content
            if (m.created_at) lastAgentMsg.createdAt = m.created_at
            if (Array.isArray(m.charts) && m.charts.length) {
              lastAgentMsg.charts.push(...m.charts)
            }
            if (Array.isArray(m.csv_exports) && m.csv_exports.length) {
              lastAgentMsg.csvExports.push(...m.csv_exports)
            }
            if (Array.isArray(m.next_actions) && m.next_actions.length) {
              lastAgentMsg.nextActions = m.next_actions
            }
          } else {
            lastAgentMsg = {
              role: 'agent',
              content,
              createdAt: m.created_at || '',
              charts: Array.isArray(m.charts) ? [...m.charts] : [],
              csvExports: Array.isArray(m.csv_exports) ? [...m.csv_exports] : [],
              nextActions: Array.isArray(m.next_actions) ? [...m.next_actions] : []
            }
            mergedMessages.push(lastAgentMsg)
          }
        }
      })
      messages.value = mergedMessages
      scrollToBottom()
    }
  } catch (err) {
    console.error('Failed to load session:', err)
  } finally {
    isLoading.value = false
  }
}

defineExpose({ startNewChat, loadSession, fillPrompt })

const stopGeneration = async () => {
  if (!isLoading.value || isStopping.value) return
  isStopping.value = true
  const sid = sessionId.value
  if (sid) {
    try {
      await fetch(`http://localhost:8000/api/chat/${sid}/cancel`, {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${localStorage.getItem('token')}`
        }
      })
    } catch (e) {
      console.warn('Cancel request warning:', e)
    }
  }
  if (abortController.value) {
    abortController.value.abort()
  }
}

const sendMessage = async () => {
  const content = inputMessage.value.trim()
  if (!content || isLoading.value) return
  inputMessage.value = ''
  await autosize()
  await streamChatRequest(content, false)
}

const handleKeydown = (e) => {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault()
    sendMessage()
  }
}

const resumeGeneration = async () => {
  if (!canResume.value || isLoading.value) return
  await streamChatRequest('继续执行', true)
}

const streamChatRequest = async (content, isResume = false, options = {}) => {
  messages.value.push({
    role: 'user',
    content,
    createdAt: new Date().toISOString()
  })
  canResume.value = false
  isLoading.value = true
  isStopping.value = false
  const controller = new AbortController()
  abortController.value = controller
  scrollToBottom()

  const agentMessage = {
    role: 'agent',
    content: '',
    createdAt: '',
    charts: [],
    csvExports: [],
    nextActions: [],
    intentConfirm: null,
    reportPick: null
  }
  messages.value.push(agentMessage)

  try {
    const requestBody = {
      message: content,
      resume: isResume,
      output_level: options.overrideOutputLevel || outputLevel.value,
      action_type: options.actionType || 'default',
      action_payload: options.actionPayload || null
    }
    if (sessionId.value) {
      requestBody.session_id = sessionId.value
    }

    const response = await fetch('http://localhost:8000/api/chat', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${localStorage.getItem('token')}`
      },
      body: JSON.stringify(requestBody),
      signal: controller.signal
    })

    if (!response.ok) {
      throw new Error(`HTTP error! status: ${response.status}`)
    }

    const reader = response.body.getReader()
    const decoder = new TextDecoder('utf-8')
    let buffer = ''
    let committedContent = ''

    while (true) {
      const { done, value } = await reader.read()
      if (done) break

      buffer += decoder.decode(value, { stream: true })
      const parts = buffer.split('\n\n')
      buffer = parts.pop() || ''

      for (const part of parts) {
        if (part.trim().startsWith('data:')) {
          const jsonStr = part.replace(/^data:\s*/, '').trim()
          if (!jsonStr) continue

          try {
            const dataObj = JSON.parse(jsonStr)
            const lastIdx = messages.value.length - 1

            if (dataObj.event === 'session') {
              sessionId.value = dataObj.data
            } else if (dataObj.event === 'content') {
              messages.value[lastIdx].content += dataObj.data
              scrollToBottom()
            } else if (dataObj.event === 'chart' && dataObj.data) {
              messages.value[lastIdx].charts.push(dataObj.data)
              scrollToBottom()
            } else if (dataObj.event === 'csv_export' && dataObj.data) {
              messages.value[lastIdx].csvExports.push(dataObj.data)
              scrollToBottom()
            } else if (dataObj.event === 'next_actions' && Array.isArray(dataObj.data)) {
              messages.value[lastIdx].nextActions = dataObj.data
              scrollToBottom()
            } else if (dataObj.event === 'intent_confirm' && dataObj.data) {
              messages.value[lastIdx].intentConfirm = dataObj.data
              scrollToBottom()
            } else if (dataObj.event === 'report_pick' && dataObj.data) {
              messages.value[lastIdx].reportPick = dataObj.data
              scrollToBottom()
            } else if (dataObj.event === 'discard_turn_content') {
              messages.value[lastIdx].content = committedContent
            } else if (dataObj.event === 'tool') {
              messages.value[lastIdx].content += `\n<thought>🔧 ${dataObj.data}...</thought>\n`
              committedContent = messages.value[lastIdx].content
              scrollToBottom()
            } else if (dataObj.event === 'error') {
              messages.value[lastIdx].content += `\n**[Error]** ${dataObj.data}`
              scrollToBottom()
            } else if (dataObj.event === 'cancelled') {
              if (!messages.value[lastIdx].content) {
                messages.value[lastIdx].content = '已停止生成。'
              } else {
                messages.value[lastIdx].content += '\n\n*[已停止生成]*'
              }
              if (dataObj.resumable !== false) {
                canResume.value = true
              }
              scrollToBottom()
            } else if (dataObj.event === 'done') {
              messages.value[lastIdx].createdAt = dataObj.ts || new Date().toISOString()
              if (dataObj.resumable) {
                canResume.value = true
              }
              break
            }
          } catch (e) {
            console.error('JSON Parse error for chunk: ', jsonStr, e)
          }
        }
      }
    }
  } catch (error) {
    const lastIdx = messages.value.length - 1
    const targetMsg = lastIdx >= 0 ? messages.value[lastIdx] : agentMessage
    if (error.name === 'AbortError') {
      if (!targetMsg.content) {
        targetMsg.content = '已停止生成。'
      } else if (!targetMsg.content.includes('[已停止生成]')) {
        targetMsg.content += '\n\n*[已停止生成]*'
      }
      canResume.value = true
    } else if (targetMsg.content === '') {
      targetMsg.role = 'error'
      targetMsg.content = `请求失败: ${error.message}`
    } else {
      targetMsg.content += `\n\n*(网络连接中断: ${error.message})*`
    }
    if (!targetMsg.createdAt) {
      targetMsg.createdAt = new Date().toISOString()
    }
  } finally {
    const lastIdx = messages.value.length - 1
    if (lastIdx >= 0 && messages.value[lastIdx].role === 'agent' && !messages.value[lastIdx].createdAt) {
      messages.value[lastIdx].createdAt = new Date().toISOString()
    }
    abortController.value = null
    isStopping.value = false
    isLoading.value = false
    scrollToBottom()
    emit('message-sent')
  }
}

const buildSwitchedActions = (currentType) => {
  const all = [
    ['line', '切换为折线图'],
    ['bar', '切换为柱状图'],
    ['pie', '切换为饼图']
  ]
  const actions = all
    .filter(([t]) => t !== currentType)
    .slice(0, 2)
    .map(([t, label]) => ({
      id: `switch_${t}`,
      label,
      action_type: 'change_chart',
      output_level: 'chart',
      action_payload: { chart_type: t },
      prompt: `把刚才的结果换用${label.replace('切换为', '')}展示`
    }))
  actions.push({
    id: 'gen_report',
    label: '生成完整报告',
    action_type: 'default',
    output_level: 'report',
    action_payload: {},
    prompt: '基于当前分析生成完整报告'
  })
  return actions
}

const handleSelectAction = async (act) => {
  if (isLoading.value || !act) return
  if (act.output_level && ['text', 'chart', 'report'].includes(act.output_level)) {
    selectOutputLevel(act.output_level)
  }

  // 图形之间变换（柱状 ↔ 折线 ↔ 饼图）：0 次 LLM、0 次 SQL，前端 1ms 直接基于已有数据重绘并独立追加
  if (act.action_type === 'change_chart' && act.action_payload?.chart_type) {
    const targetType = act.action_payload.chart_type
    const sourceMsg = [...messages.value].reverse().find(
      (m) => m.role === 'agent' && Array.isArray(m.charts) && m.charts.length > 0
    )
    if (sourceMsg) {
      const nowIso = new Date().toISOString()
      const clonedCharts = sourceMsg.charts.map((c, idx) => ({
        ...c,
        chart_id: `${c.chart_id || 'ch'}_${targetType}_${Date.now()}_${idx}`,
        chart_type: targetType
      }))
      messages.value.push({
        role: 'user',
        content: act.prompt || act.label,
        createdAt: nowIso
      })
      messages.value.push({
        role: 'agent',
        content: `已将图表切换为 **${targetType}** 展示（直接复用当前数据集，无需重新查库）。`,
        createdAt: nowIso,
        charts: clonedCharts,
        csvExports: [],
        nextActions: buildSwitchedActions(targetType),
        intentConfirm: null,
        reportPick: null
      })
      scrollToBottom()
      return
    }
  }

  await streamChatRequest(act.prompt || act.label, false, {
    overrideOutputLevel: act.output_level || outputLevel.value,
    actionType: act.action_type || 'default',
    actionPayload: act.action_payload || null
  })
}

const handleConfirmIntent = async (optionText) => {
  if (isLoading.value || !optionText) return
  await streamChatRequest(optionText, false)
}

const handleConfirmReport = async (chartIds) => {
  if (isLoading.value) return
  selectOutputLevel('report')
  await streamChatRequest('请基于我勾选的图表整合生成完整分析报告', false, {
    overrideOutputLevel: 'report',
    actionType: 'report_confirm',
    actionPayload: { chart_ids: chartIds || [] }
  })
}

const handlePreviewCsv = (exp) => {
  csvPreviewTarget.value = exp
  csvPreviewVisible.value = true
}

const handleDownloadCsv = async (exp) => {
  if (!sessionId.value || !exp?.file_id) return
  try {
    const resp = await fetch(
      `http://localhost:8000/api/v1/sessions/${sessionId.value}/exports/${exp.file_id}/download`,
      {
        headers: { Authorization: `Bearer ${localStorage.getItem('token')}` }
      }
    )
    if (!resp.ok) throw new Error(`下载失败 (${resp.status})`)
    const blob = await resp.blob()
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `query_export_${exp.file_id}.csv`
    document.body.appendChild(a)
    a.click()
    a.remove()
    URL.revokeObjectURL(url)
  } catch (err) {
    console.error('CSV download failed:', err)
  }
}
</script>

<template>
  <div class="stage" :data-view="isHomeView ? 'home' : 'thread'">
    <div v-show="!isHomeView" class="thread-scroll" ref="chatContainer">
      <div class="thread" role="log" aria-live="polite" aria-label="查询过程">
        <ChatMessage
          v-for="(msg, index) in messages"
          :key="index"
          :role="msg.role"
          :content="msg.content"
          :created-at="msg.createdAt || ''"
          :charts="msg.charts || []"
          :csv-exports="msg.csvExports || []"
          :next-actions="msg.nextActions || []"
          :intent-confirm="msg.intentConfirm || null"
          :report-pick="msg.reportPick || null"
          :is-latest-agent="index === messages.length - 1 && msg.role === 'agent' && !isLoading"
          @select-action="handleSelectAction"
          @confirm-intent="handleConfirmIntent"
          @confirm-report="handleConfirmReport"
          @preview-csv="handlePreviewCsv"
          @download-csv="handleDownloadCsv"
        />

        <CsvPreviewModal
          :visible="csvPreviewVisible"
          :session-id="sessionId || ''"
          :export-meta="csvPreviewTarget"
          @close="csvPreviewVisible = false"
        />

        <div v-if="canResume && !isLoading" class="resume-bar">
          <button type="button" class="resume-btn" @click="resumeGeneration">
            ↻ 继续执行
          </button>
        </div>
      </div>
    </div>

    <div class="composer-dock">
      <div class="dock-inner">
        <template v-if="isHomeView">
          <h1 class="greeting">今天想查什么？</h1>
          <p class="greeting-sub">用一句话描述业务问题，Agent 会检索表结构并执行 SQL 返回结果。</p>
        </template>

        <form class="composer" @submit.prevent="sendMessage" autocomplete="off">
          <div class="composer-row">
            <label class="visually-hidden" for="composer-input">描述你想查询的业务问题</label>
            <textarea
              id="composer-input"
              ref="composerInput"
              v-model="inputMessage"
              class="composer-input"
              rows="1"
              placeholder="描述你想查的问题，例如：统计每种流派的歌曲数量"
              :disabled="isLoading"
              @input="autosize"
              @keydown="handleKeydown"
            ></textarea>

            <div class="composer-actions">
              <div class="level-wrap" ref="levelWrapRef">
                <button
                  type="button"
                  class="level-chip"
                  :class="{ 'is-open': isLevelMenuOpen }"
                  :disabled="isLoading"
                  @click.stop="isLevelMenuOpen = !isLevelMenuOpen"
                  aria-haspopup="menu"
                  :aria-expanded="String(isLevelMenuOpen)"
                  title="选择输出等级"
                >
                  <svg class="od-icon" aria-hidden="true"><use :href="currentLevel.icon" /></svg>
                  <span>{{ currentLevel.label }}</span>
                  <svg class="od-icon level-caret" aria-hidden="true">
                    <use href="#codex-icon-chevron-down-lg-light-16" />
                  </svg>
                </button>

                <div v-if="isLevelMenuOpen" class="level-menu" role="menu">
                  <button
                    v-for="item in OUTPUT_LEVELS"
                    :key="item.id"
                    type="button"
                    role="menuitemradio"
                    class="level-item"
                    :aria-checked="String(outputLevel === item.id)"
                    @click="selectOutputLevel(item.id)"
                  >
                    <svg class="od-icon level-item-icon" aria-hidden="true">
                      <use :href="item.icon" />
                    </svg>
                    <span class="level-item-text">
                      <span class="level-item-title">{{ item.label }}</span>
                      <span class="level-item-desc">{{ item.desc }}</span>
                    </span>
                    <svg
                      v-if="outputLevel === item.id"
                      class="od-icon level-item-check"
                      aria-hidden="true"
                    >
                      <use href="#codex-icon-checkmark-md-light-16" />
                    </svg>
                  </button>
                </div>
              </div>

              <button
                v-if="isLoading"
                type="button"
                class="composer-primary composer-stop"
                @click="stopGeneration"
                :disabled="isStopping"
                title="停止生成"
                aria-label="停止生成"
              >
                <svg class="od-icon" aria-hidden="true"><use href="#od-icon-stop-16" /></svg>
              </button>
              <button
                v-else
                type="submit"
                class="composer-primary"
                :disabled="!inputMessage.trim()"
                title="发送查询"
                aria-label="发送查询"
              >
                <svg class="od-icon" aria-hidden="true"><use href="#od-icon-arrow-up-20" /></svg>
              </button>
            </div>
          </div>
        </form>

        <div v-if="isHomeView && commonQueries.length" class="quick-chips">
          <button
            v-for="item in commonQueries"
            :key="item.title"
            type="button"
            class="quick-chip"
            @click="fillPrompt(item.prompt)"
          >
            {{ item.title }}
          </button>
        </div>

        <p class="stage-note">Agent 可能会犯错，请核对重要数据口径与结果。</p>
      </div>
    </div>
  </div>
</template>

<style scoped>
.stage {
  display: grid;
  grid-template-rows: minmax(0, 1fr);
  min-height: 0;
  min-width: 0;
  height: 100%;
  overflow: hidden;
}
.stage[data-view="thread"] {
  grid-template-rows: minmax(0, 1fr) auto;
}

.thread-scroll {
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  padding: var(--gutter) var(--gutter) 0;
  scroll-behavior: smooth;
}

.thread {
  width: 100%;
  max-width: var(--composer-w);
  margin-inline: auto;
  display: flex;
  flex-direction: column;
  gap: var(--space-5);
  padding-block: var(--space-2) var(--space-6);
}

.composer-dock {
  align-self: center;
  padding: var(--gutter) var(--gutter) var(--space-4);
}
.stage[data-view="thread"] .composer-dock {
  align-self: end;
  padding-top: var(--space-2);
}

.dock-inner {
  width: 100%;
  max-width: var(--composer-w);
  margin-inline: auto;
}

.greeting {
  margin: 0 0 var(--space-2);
  font-size: 26px;
  font-weight: 500;
  line-height: 1.35;
  text-align: center;
  color: var(--app-fg);
}
.greeting-sub {
  margin: 0 0 var(--space-5);
  font-size: var(--text-sm);
  color: var(--app-fg-tertiary);
  text-align: center;
}

.composer {
  background: var(--app-panel);
  border-radius: var(--radius-composer);
  box-shadow: var(--app-shadow-composer);
  padding: 10px 10px 10px 18px;
  display: grid;
  transition: box-shadow var(--motion-base) var(--ease-standard);
}
.composer:focus-within {
  box-shadow: var(--app-shadow-composer), 0 0 0 1px var(--app-line);
}

.composer-row {
  display: flex;
  align-items: flex-end;
  gap: 8px;
}

.composer-input {
  flex: 1 1 200px;
  min-width: 0;
  min-height: 24px;
  max-height: 200px;
  padding: 6px 0;
  margin: 0;
  border: 0;
  outline: 0;
  resize: none;
  background: transparent;
  color: var(--app-fg);
  font-size: var(--text-base);
  line-height: 24px;
  overflow-y: auto;
}
.composer-input::placeholder {
  color: var(--app-fg-tertiary);
}

.composer-primary {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 36px;
  height: 36px;
  flex: none;
  background: var(--app-accent);
  color: var(--app-on-accent);
  border-radius: var(--radius-pill);
  transition: background-color var(--motion-fast) var(--ease-standard),
              opacity var(--motion-fast) var(--ease-standard);
}
.composer-primary:hover:not(:disabled) {
  background: var(--app-accent-text);
}
.composer-primary:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}
.composer-primary .od-icon {
  --od-icon-size: 19px;
}

.composer-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: none;
}

.level-wrap {
  position: relative;
}

.level-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 32px;
  padding: 0 10px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--app-line);
  background: var(--app-side);
  color: var(--app-fg-muted);
  font-size: 13px;
  font-weight: 500;
  transition: background-color var(--motion-fast) var(--ease-standard),
              color var(--motion-fast) var(--ease-standard),
              border-color var(--motion-fast) var(--ease-standard);
}
.level-chip:hover:not(:disabled),
.level-chip.is-open {
  background: var(--app-hover);
  color: var(--app-fg);
  border-color: var(--app-fg-tertiary);
}
.level-chip:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
.level-chip .od-icon {
  --od-icon-size: 14px;
}
.level-chip .level-caret {
  --od-icon-size: 12px;
  color: var(--app-fg-tertiary);
}

.level-menu {
  position: absolute;
  right: 0;
  bottom: calc(100% + 8px);
  z-index: 60;
  min-width: 210px;
  padding: 6px;
  border-radius: var(--radius-md);
  background: var(--app-panel);
  box-shadow: var(--app-shadow-menu);
  display: grid;
  gap: 2px;
  transform-origin: bottom right;
  animation: level-menu-in var(--motion-fast) var(--ease-standard);
}

@keyframes level-menu-in {
  from { opacity: 0; transform: translateY(4px) scale(0.98); }
  to { opacity: 1; transform: none; }
}

.level-item {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  min-height: 40px;
  padding: 7px 10px;
  border-radius: var(--radius-row);
  text-align: start;
  color: var(--app-fg);
  transition: background-color var(--motion-fast) var(--ease-standard);
}
.level-item:hover,
.level-item[aria-checked="true"] {
  background: var(--app-hover);
}
.level-item-icon {
  --od-icon-size: 15px;
  color: var(--app-fg-tertiary);
}
.level-item[aria-checked="true"] .level-item-icon {
  color: var(--app-accent-text);
}
.level-item-text {
  display: grid;
  gap: 1px;
  min-width: 0;
}
.level-item-title {
  font-size: 13.5px;
  font-weight: 500;
}
.level-item-desc {
  font-size: 11.5px;
  color: var(--app-fg-tertiary);
}
.level-item-check {
  margin-inline-start: auto;
  --od-icon-size: 15px;
  color: var(--app-accent-text);
}

.composer-stop {
  background: var(--danger);
  color: #ffffff;
}
.composer-stop:hover:not(:disabled) {
  background: color-mix(in oklab, var(--danger), black 12%);
}
.composer-stop .od-icon {
  --od-icon-size: 15px;
}

.quick-chips {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 8px;
  margin-top: var(--space-4);
}
.quick-chip {
  height: 30px;
  padding: 0 12px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--app-line);
  background: var(--app-panel);
  color: var(--app-fg-muted);
  font-size: 12.5px;
  transition: background-color var(--motion-fast) var(--ease-standard),
              color var(--motion-fast) var(--ease-standard),
              border-color var(--motion-fast) var(--ease-standard);
}
.quick-chip:hover {
  background: var(--app-hover);
  color: var(--app-fg);
  border-color: var(--app-fg-tertiary);
}

.stage-note {
  margin: var(--space-3) 0 0;
  font-size: var(--text-xs);
  line-height: 1.4;
  color: var(--app-fg-tertiary);
  text-align: center;
}

.resume-bar {
  display: flex;
  justify-content: flex-start;
  padding-inline-start: 36px;
}
.resume-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 32px;
  padding: 0 14px;
  border-radius: var(--radius-pill);
  font-size: 13px;
  font-weight: 500;
  color: var(--app-accent-text);
  background: var(--app-accent-soft);
  border: 1px solid color-mix(in oklab, var(--app-accent) 35%, transparent);
  transition: background-color var(--motion-fast) var(--ease-standard);
}
.resume-btn:hover {
  background: color-mix(in oklab, var(--app-accent) 20%, transparent);
}

.visually-hidden {
  position: absolute;
  width: 1px;
  height: 1px;
  margin: -1px;
  padding: 0;
  overflow: hidden;
  clip: rect(0 0 0 0);
  clip-path: inset(50%);
  white-space: nowrap;
  border: 0;
}
</style>

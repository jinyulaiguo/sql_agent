<script setup>
import { ref, computed, watch, nextTick } from 'vue'

const props = defineProps({
  activeDialog: { type: String, default: null }, // 'search' | 'history' | 'common' | 'settings' | null
  sessions: { type: Array, default: () => [] },
  username: { type: String, default: '' },
  theme: { type: String, default: 'light' },
  commonQueries: { type: Array, default: () => [] }
})

const emit = defineEmits([
  'close',
  'select-session',
  'use-prompt',
  'toggle-theme',
  'logout'
])

const searchQuery = ref('')
const searchInputRef = ref(null)

const filteredSessions = computed(() => {
  const kw = searchQuery.value.trim().toLowerCase()
  if (!kw) return props.sessions
  return props.sessions.filter((s) => (s.title || '').toLowerCase().includes(kw))
})

watch(
  () => props.activeDialog,
  async (val) => {
    if (val === 'search') {
      searchQuery.value = ''
      await nextTick()
      searchInputRef.value?.focus()
    }
  }
)

const handleSelectSession = (session) => {
  emit('select-session', session)
  emit('close')
}

const handleUsePrompt = (promptText) => {
  emit('use-prompt', promptText)
  emit('close')
}

const handleLogout = () => {
  emit('close')
  emit('logout')
}
</script>

<template>
  <div
    v-if="activeDialog"
    class="dialog-backdrop"
    role="presentation"
    @click.self="emit('close')"
    @keydown.esc="emit('close')"
  >
    <div
      class="dialog-card"
      role="dialog"
      aria-modal="true"
      :aria-labelledby="'dialog-title-' + activeDialog"
    >
      <!-- 搜索对话 -->
      <template v-if="activeDialog === 'search'">
        <div class="dialog-head">
          <h2 class="dialog-title" id="dialog-title-search">搜索查询</h2>
          <button type="button" class="icon-btn" @click="emit('close')" aria-label="关闭搜索">
            <svg class="od-icon" aria-hidden="true"><use href="#codex-icon-circle-xmark-light-16" /></svg>
          </button>
        </div>
        <div class="field">
          <label for="search-session-input">按历史会话标题搜索</label>
          <input
            id="search-session-input"
            ref="searchInputRef"
            v-model="searchQuery"
            type="search"
            placeholder="输入关键词筛选历史查询..."
            autocomplete="off"
          />
        </div>
        <div class="result-list">
          <div v-if="filteredSessions.length === 0" class="result-empty">没有匹配的历史查询</div>
          <button
            v-for="s in filteredSessions"
            :key="s.id"
            type="button"
            class="result-item"
            @click="handleSelectSession(s)"
          >
            <svg class="od-icon" aria-hidden="true"><use href="#codex-icon-terminal-light-16" /></svg>
            <span class="result-text">
              <span class="result-title">{{ s.title }}</span>
            </span>
          </button>
        </div>
      </template>

      <!-- 查询历史 -->
      <template v-else-if="activeDialog === 'history'">
        <div class="dialog-head">
          <h2 class="dialog-title" id="dialog-title-history">查询历史</h2>
          <button type="button" class="icon-btn" @click="emit('close')" aria-label="关闭">
            <svg class="od-icon" aria-hidden="true"><use href="#codex-icon-circle-xmark-light-16" /></svg>
          </button>
        </div>
        <p class="dialog-note">服务端保存的最近查询会话，点击即可恢复完整对话记录。</p>
        <div class="result-list">
          <div v-if="sessions.length === 0" class="result-empty">暂无历史查询记录</div>
          <button
            v-for="s in sessions"
            :key="s.id"
            type="button"
            class="result-item"
            @click="handleSelectSession(s)"
          >
            <svg class="od-icon" aria-hidden="true"><use href="#codex-icon-list-bullet-light-20" /></svg>
            <span class="result-text">
              <span class="result-title">{{ s.title }}</span>
            </span>
            <span class="result-tail">打开</span>
          </button>
        </div>
        <div class="dialog-actions">
          <button type="button" class="btn btn-secondary" @click="emit('close')">关闭</button>
        </div>
      </template>

      <!-- 常用查询 -->
      <template v-else-if="activeDialog === 'common'">
        <div class="dialog-head">
          <h2 class="dialog-title" id="dialog-title-common">常用查询</h2>
          <button type="button" class="icon-btn" @click="emit('close')" aria-label="关闭">
            <svg class="od-icon" aria-hidden="true"><use href="#codex-icon-circle-xmark-light-16" /></svg>
          </button>
        </div>
        <p class="dialog-note">选择常用分析模板，将自动填入输入框便于直接提问或微调。</p>
        <div class="result-list">
          <button
            v-for="item in commonQueries"
            :key="item.title"
            type="button"
            class="result-item"
            @click="handleUsePrompt(item.prompt)"
          >
            <svg class="od-icon" aria-hidden="true"><use href="#codex-icon-star-fill-light-16" /></svg>
            <span class="result-text">
              <span class="result-title">{{ item.title }}</span>
              <span class="result-sub">{{ item.desc }}</span>
            </span>
            <span class="result-tail">填入</span>
          </button>
        </div>
        <div class="dialog-actions">
          <button type="button" class="btn btn-secondary" @click="emit('close')">关闭</button>
        </div>
      </template>

      <!-- 设置与账户 -->
      <template v-else-if="activeDialog === 'settings'">
        <div class="dialog-head">
          <h2 class="dialog-title" id="dialog-title-settings">设置与账户</h2>
          <button type="button" class="icon-btn" @click="emit('close')" aria-label="关闭">
            <svg class="od-icon" aria-hidden="true"><use href="#codex-icon-circle-xmark-light-16" /></svg>
          </button>
        </div>

        <div class="kv-list">
          <div class="kv-row">
            <span class="kv-key">当前用户</span>
            <span class="kv-val">{{ username || '未知用户' }}</span>
          </div>
          <div class="kv-row">
            <span class="kv-key">服务地址</span>
            <span class="kv-val mono">http://localhost:8000</span>
          </div>
          <div class="kv-row">
            <span class="kv-key">连接状态</span>
            <span class="kv-val">已认证 · 在线</span>
          </div>
        </div>

        <div class="switch-row">
          <div class="switch-text">
            <span class="switch-label">
              <svg class="od-icon" aria-hidden="true"><use href="#codex-icon-moon-sun-light-20" /></svg>
              <span>暗色外观</span>
            </span>
            <span class="switch-help">切换工作台亮色 / 暗色主题，自动保存至本地</span>
          </div>
          <button
            type="button"
            class="switch"
            role="switch"
            :aria-checked="String(theme === 'dark')"
            aria-label="切换暗色外观"
            @click="emit('toggle-theme')"
          ></button>
        </div>

        <div class="dialog-actions dialog-actions--split">
          <button type="button" class="btn btn-danger" @click="handleLogout">退出登录</button>
          <button type="button" class="btn btn-secondary" @click="emit('close')">关闭</button>
        </div>
      </template>
    </div>
  </div>
</template>

<style scoped>
.dialog-backdrop {
  position: fixed;
  inset: 0;
  z-index: 80;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 16px;
  background: rgba(0, 0, 0, 0.36);
  backdrop-filter: blur(2px);
}

.dialog-card {
  width: min(560px, 100%);
  max-height: min(82dvh, 680px);
  padding: var(--space-6);
  border-radius: var(--radius-md);
  background: var(--app-panel);
  color: var(--app-fg);
  box-shadow: var(--app-shadow-menu);
  display: grid;
  gap: var(--space-4);
  overflow: hidden;
  animation: dialog-in var(--motion-base) var(--ease-standard);
}

@keyframes dialog-in {
  from { opacity: 0; transform: translateY(6px) scale(0.985); }
  to { opacity: 1; transform: none; }
}

.dialog-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
}
.dialog-title {
  margin: 0;
  font-size: var(--text-xl);
  font-weight: 600;
}
.dialog-note {
  margin: 0;
  font-size: var(--text-sm);
  color: var(--app-fg-muted);
  line-height: 1.55;
}

.field {
  display: grid;
  gap: var(--space-2);
}
.field label {
  font-size: var(--text-sm);
  font-weight: 500;
}
.field input {
  width: 100%;
  height: 40px;
  padding: 0 12px;
  border: 1px solid var(--app-line);
  border-radius: var(--radius-sm);
  background: var(--app-panel);
  color: var(--app-fg);
  outline: 0;
  transition: border-color var(--motion-fast) var(--ease-standard),
              box-shadow var(--motion-fast) var(--ease-standard);
}
.field input::placeholder {
  color: var(--app-fg-tertiary);
}
.field input:focus {
  border-color: var(--app-accent);
  box-shadow: var(--focus-ring);
}

.result-list {
  display: grid;
  gap: 2px;
  max-height: 340px;
  overflow-y: auto;
}
.result-item {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  min-height: 40px;
  padding: 8px 10px;
  border-radius: var(--radius-row);
  text-align: start;
  color: var(--app-fg);
  font-size: 14px;
  transition: background-color var(--motion-fast) var(--ease-standard);
}
.result-item:hover {
  background: var(--app-hover);
}
.result-item .od-icon {
  --od-icon-size: 16px;
  color: var(--app-fg-tertiary);
}
.result-text {
  display: grid;
  gap: 2px;
  min-width: 0;
}
.result-title {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.result-sub {
  font-size: 12px;
  color: var(--app-fg-tertiary);
}
.result-tail {
  margin-inline-start: auto;
  font-size: 12px;
  color: var(--app-fg-tertiary);
  flex: none;
}
.result-empty {
  padding: var(--space-6) 0;
  text-align: center;
  color: var(--app-fg-muted);
  font-size: 14px;
}

.kv-list {
  display: grid;
  gap: 1px;
}
.kv-row {
  display: grid;
  grid-template-columns: 92px minmax(0, 1fr);
  gap: var(--space-3);
  align-items: baseline;
  padding: 8px 0;
  border-bottom: 1px solid var(--app-line-soft);
  font-size: 13.5px;
}
.kv-row:last-child {
  border-bottom: 0;
}
.kv-key {
  color: var(--app-fg-tertiary);
}
.kv-val {
  color: var(--app-fg);
  overflow-wrap: anywhere;
}
.kv-val.mono {
  font-family: var(--font-mono);
  font-size: 12.5px;
}

.switch-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-4);
  padding: 6px 0;
}
.switch-text {
  display: grid;
  gap: 2px;
}
.switch-label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 14px;
  font-weight: 500;
}
.switch-label .od-icon {
  --od-icon-size: 16px;
  color: var(--app-fg-tertiary);
}
.switch-help {
  font-size: 12.5px;
  color: var(--app-fg-muted);
}

.switch {
  position: relative;
  width: 42px;
  height: 24px;
  flex: none;
  border-radius: var(--radius-pill);
  background: var(--app-elev);
  transition: background-color var(--motion-fast) var(--ease-standard);
}
.switch::after {
  content: "";
  position: absolute;
  top: 3px;
  left: 3px;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  background: var(--app-panel);
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.2);
  transition: transform var(--motion-base) var(--ease-standard);
}
.switch[aria-checked="true"] {
  background: var(--app-accent);
}
.switch[aria-checked="true"]::after {
  transform: translateX(18px);
}

.dialog-actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--space-2);
}
.dialog-actions--split {
  justify-content: space-between;
}
</style>

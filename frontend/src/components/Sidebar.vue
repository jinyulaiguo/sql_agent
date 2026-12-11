<script setup>
import { ref, computed, onMounted } from 'vue'

const props = defineProps({
  username: { type: String, default: '' },
  isCollapsed: { type: Boolean, default: false }
})

const emit = defineEmits([
  'select-session',
  'new-chat',
  'open-panel',
  'sessions-loaded',
  'close-drawer'
])

const sessions = ref([])
const isLoading = ref(false)
const activeSessionId = ref(null)
const showAllRecent = ref(false)

const visibleSessions = computed(() => {
  if (showAllRecent.value) return sessions.value
  return sessions.value.slice(0, 6)
})

const fetchSessions = async () => {
  isLoading.value = true
  const token = localStorage.getItem('token')
  try {
    const response = await fetch('http://localhost:8000/api/v1/sessions', {
      headers: { Authorization: `Bearer ${token}` }
    })
    if (response.ok) {
      const data = await response.json()
      sessions.value = Array.isArray(data) ? data : []
      emit('sessions-loaded', sessions.value)
    }
  } catch (err) {
    console.error('Failed to fetch sessions:', err)
  } finally {
    isLoading.value = false
  }
}

const handleSelect = (session) => {
  activeSessionId.value = session.id
  emit('select-session', session)
  emit('close-drawer')
}

const handleNewChat = () => {
  activeSessionId.value = null
  emit('new-chat')
  emit('close-drawer')
}

const openPanel = (panel) => {
  emit('open-panel', panel)
  emit('close-drawer')
}

const setActiveSession = (sid) => {
  activeSessionId.value = sid
}

defineExpose({ fetchSessions, setActiveSession, sessions })

onMounted(fetchSessions)
</script>

<template>
  <aside class="sidebar" id="sidebar" aria-label="数据工作台侧边栏">
    <div class="sidebar-scroll">
      <button type="button" class="new-query-btn" @click="handleNewChat" title="新建查询">
        <svg class="od-icon" aria-hidden="true"><use href="#od-icon-compose-16" /></svg>
        <span>新建查询</span>
      </button>

      <nav class="nav-list" aria-label="功能导航">
        <button type="button" class="nav-item" @click="openPanel('history')" title="查询历史">
          <svg class="od-icon" aria-hidden="true"><use href="#codex-icon-list-bullet-light-20" /></svg>
          <span>查询历史</span>
        </button>
        <button type="button" class="nav-item" @click="openPanel('common')" title="常用查询">
          <svg class="od-icon" aria-hidden="true"><use href="#codex-icon-star-fill-light-16" /></svg>
          <span>常用查询</span>
        </button>
        <button type="button" class="nav-item" @click="openPanel('settings')" title="偏好与账户">
          <svg class="od-icon" aria-hidden="true"><use href="#codex-icon-gear-light-16" /></svg>
          <span>设置与账户</span>
        </button>
      </nav>

      <section class="sb-section" aria-labelledby="sb-recent-title">
        <div class="sb-section-head">
          <h2 class="sb-section-title" id="sb-recent-title">最近查询</h2>
          <button
            v-if="sessions.length > 6"
            type="button"
            class="sb-section-action"
            @click="showAllRecent = !showAllRecent"
            :aria-expanded="String(showAllRecent)"
          >
            {{ showAllRecent ? '收起' : '展开显示' }}
          </button>
        </div>

        <div v-if="isLoading && sessions.length === 0" class="sb-empty">加载中...</div>
        <div v-else-if="sessions.length === 0" class="sb-empty">暂无历史查询</div>
        <ul v-else class="chat-list">
          <li v-for="session in visibleSessions" :key="session.id">
            <button
              type="button"
              :class="['chat-item', { 'is-active': activeSessionId === session.id }]"
              @click="handleSelect(session)"
              :title="session.title"
            >
              <span class="chat-name">{{ session.title }}</span>
            </button>
          </li>
        </ul>
      </section>
    </div>

    <div class="sidebar-foot">
      <button type="button" class="conn-btn" @click="openPanel('settings')" title="账户与偏好设置">
        <span class="conn-dot" aria-hidden="true"></span>
        <span class="conn-meta">
          <span class="conn-name">{{ username || '已登录用户' }}</span>
          <span class="conn-sub">工作台在线 · 设置 / 退出</span>
        </span>
      </button>
    </div>
  </aside>
</template>

<style scoped>
.sidebar {
  display: grid;
  grid-template-rows: minmax(0, 1fr) auto;
  min-height: 0;
  background: var(--app-side);
  border-inline-end: 1px solid var(--app-line);
  overflow: hidden;
}

.sidebar-scroll {
  overflow-y: auto;
  overscroll-behavior: contain;
  min-height: 0;
  padding: var(--space-2) 6px var(--space-4);
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.new-query-btn {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  height: 36px;
  padding: 6px 10px;
  border-radius: var(--radius-row);
  color: var(--app-fg);
  font-size: 14px;
  font-weight: 500;
  text-align: start;
  transition: background-color var(--motion-fast) var(--ease-standard);
}
.new-query-btn:hover {
  background: var(--app-hover);
}
.new-query-btn .od-icon {
  --od-icon-size: 16px;
}

.nav-list {
  display: flex;
  flex-direction: column;
  gap: 2px;
  margin-top: 2px;
}

.nav-item {
  display: inline-flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  height: 35px;
  padding: 6px 10px;
  border-radius: var(--radius-row);
  color: var(--app-fg-soft);
  font-size: 14px;
  text-align: start;
  transition: background-color var(--motion-fast) var(--ease-standard),
              color var(--motion-fast) var(--ease-standard);
}
.nav-item:hover {
  background: var(--app-hover);
  color: var(--app-fg);
}
.nav-item .od-icon {
  --od-icon-size: 17px;
  color: var(--app-fg-tertiary);
}

.sb-section {
  margin-top: var(--space-4);
}
.sb-section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  padding: 2px 6px 4px 10px;
  min-height: 26px;
}
.sb-section-title {
  margin: 0;
  font-size: 13px;
  font-weight: 500;
  color: var(--app-fg-tertiary);
}
.sb-section-action {
  font-size: 12px;
  color: var(--app-fg-tertiary);
  padding: 2px 6px;
  border-radius: 6px;
  white-space: nowrap;
  transition: color var(--motion-fast) var(--ease-standard),
              background-color var(--motion-fast) var(--ease-standard);
}
.sb-section-action:hover {
  color: var(--app-fg-muted);
  background: var(--app-hover);
}

.sb-empty {
  padding: 8px 10px;
  font-size: 13px;
  color: var(--app-fg-tertiary);
}

.chat-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}
.chat-item {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  min-height: 34px;
  padding: 6px 10px;
  border-radius: var(--radius-row);
  color: var(--app-fg-soft);
  font-size: 13.5px;
  text-align: start;
  transition: background-color var(--motion-fast) var(--ease-standard),
              color var(--motion-fast) var(--ease-standard);
}
.chat-item:hover {
  background: var(--app-hover);
  color: var(--app-fg);
}
.chat-item.is-active {
  background: var(--app-active);
  color: var(--app-fg);
  font-weight: 500;
}
.chat-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.sidebar-foot {
  padding: 6px;
  border-top: 1px solid var(--app-line);
}
.conn-btn {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  min-height: 44px;
  padding: 6px 8px;
  border-radius: var(--radius-row);
  text-align: start;
  transition: background-color var(--motion-fast) var(--ease-standard);
}
.conn-btn:hover {
  background: var(--app-hover);
}
.conn-dot {
  width: 8px;
  height: 8px;
  flex: none;
  border-radius: 50%;
  background: var(--app-accent);
  box-shadow: 0 0 0 3px var(--app-accent-soft);
}
.conn-meta {
  display: grid;
  gap: 1px;
  min-width: 0;
}
.conn-name {
  font-size: 13.5px;
  font-weight: 500;
  color: var(--app-fg);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.conn-sub {
  font-size: 11.5px;
  color: var(--app-fg-tertiary);
}
</style>

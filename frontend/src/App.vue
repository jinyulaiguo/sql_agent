<script setup>
import { ref, onMounted, onBeforeUnmount } from 'vue'
import SvgIcons from './components/SvgIcons.vue'
import ChatInterface from './components/ChatInterface.vue'
import AuthView from './components/AuthView.vue'
import Sidebar from './components/Sidebar.vue'
import WorkbenchDialogs from './components/WorkbenchDialogs.vue'

const isLoggedIn = ref(false)
const username = ref('')
const sidebarRef = ref(null)
const chatInterfaceRef = ref(null)

const isSidebarCollapsed = ref(localStorage.getItem('sidebarCollapsed') === 'true')
const isDrawerOpen = ref(false)
const activeDialog = ref(null)
const sessions = ref([])
const theme = ref(localStorage.getItem('theme') === 'dark' ? 'dark' : 'light')
const toastMessage = ref('')
let toastTimer = null

const COMMON_QUERIES = [
  {
    title: '统计每种流派的歌曲数量',
    desc: '按流派分组统计曲目数量并排序',
    prompt: '统计每种流派的歌曲数量'
  },
  {
    title: '消费金额最高的 5 位客户',
    desc: '按客户累计订单金额降序取 Top 5',
    prompt: '查询消费金额最高的 5 位客户及其总金额'
  },
  {
    title: '各国家/地区的销售额分布',
    desc: '按发票国家统计总销售额与订单数',
    prompt: '统计各国家或地区的总销售额和订单数量'
  }
]

const showToast = (msg) => {
  toastMessage.value = msg
  if (toastTimer) window.clearTimeout(toastTimer)
  toastTimer = window.setTimeout(() => {
    toastMessage.value = ''
  }, 2400)
}

const applyTheme = (nextTheme) => {
  theme.value = nextTheme
  document.documentElement.setAttribute('data-theme', nextTheme)
  localStorage.setItem('theme', nextTheme)
}

const toggleTheme = () => {
  const next = theme.value === 'dark' ? 'light' : 'dark'
  applyTheme(next)
  showToast(next === 'dark' ? '已切换为暗色外观' : '已切换为亮色外观')
}

const isNarrowScreen = () => window.matchMedia('(max-width: 1023px)').matches

const toggleSidebar = () => {
  if (isNarrowScreen()) {
    isDrawerOpen.value = !isDrawerOpen.value
  } else {
    isSidebarCollapsed.value = !isSidebarCollapsed.value
    localStorage.setItem('sidebarCollapsed', String(isSidebarCollapsed.value))
  }
}

const checkLoginStatus = () => {
  const token = localStorage.getItem('token')
  const storedUser = localStorage.getItem('username')
  if (token && storedUser) {
    isLoggedIn.value = true
    username.value = storedUser
  }
}

const handleLoginSuccess = (user) => {
  isLoggedIn.value = true
  username.value = user.username
}

const handleLogout = () => {
  localStorage.removeItem('token')
  localStorage.removeItem('username')
  isLoggedIn.value = false
  username.value = ''
  sessions.value = []
}

const handleSelectSession = (session) => {
  sidebarRef.value?.setActiveSession(session.id)
  chatInterfaceRef.value?.loadSession(session.id)
}

const handleNewChat = () => {
  sidebarRef.value?.setActiveSession(null)
  chatInterfaceRef.value?.startNewChat()
}

const handleRefreshSessions = async () => {
  if (!sidebarRef.value) return
  await sidebarRef.value.fetchSessions()
  showToast('会话列表已刷新')
}

const handleUsePrompt = (promptText) => {
  chatInterfaceRef.value?.fillPrompt(promptText)
}

const onMessageSent = () => {
  sidebarRef.value?.fetchSessions()
}

const handleKeydown = (e) => {
  if (!isLoggedIn.value) return
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault()
    activeDialog.value = 'search'
  } else if (e.key === 'Escape' && activeDialog.value) {
    activeDialog.value = null
  }
}

onMounted(() => {
  applyTheme(theme.value)
  checkLoginStatus()
  window.addEventListener('keydown', handleKeydown)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleKeydown)
})
</script>

<template>
  <SvgIcons />

  <div
    v-if="isLoggedIn"
    :class="[
      'app',
      {
        'is-collapsed': isSidebarCollapsed,
        'is-drawer-open': isDrawerOpen
      }
    ]"
  >
    <header class="topbar">
      <div class="topbar-left">
        <button
          type="button"
          class="icon-btn"
          @click="toggleSidebar"
          aria-label="切换侧边栏"
          :aria-expanded="String(!isSidebarCollapsed)"
        >
          <svg class="od-icon" aria-hidden="true">
            <use :href="isSidebarCollapsed ? '#codex-icon-sidebar-hidden-light-16' : '#codex-icon-sidebar-light-16'" />
          </svg>
        </button>
        <span class="brand">
          <span class="brand-name">Text to SQL</span>
          <span class="brand-tag">取数工作台</span>
        </span>
      </div>

      <div class="topbar-right">
        <button
          type="button"
          class="icon-btn"
          @click="toggleTheme"
          :title="theme === 'dark' ? '切换为亮色外观' : '切换为暗色外观'"
          aria-label="切换主题"
        >
          <svg class="od-icon" aria-hidden="true"><use href="#codex-icon-moon-sun-light-20" /></svg>
        </button>
        <button
          type="button"
          class="icon-btn"
          @click="handleRefreshSessions"
          title="刷新会话列表"
          aria-label="刷新会话列表"
        >
          <svg class="od-icon" aria-hidden="true"><use href="#codex-icon-arrow-rotate-clockwise-light-16" /></svg>
        </button>
        <button
          type="button"
          class="icon-btn"
          @click="activeDialog = 'search'"
          title="搜索历史查询 (⌘K / Ctrl+K)"
          aria-label="搜索查询"
        >
          <svg class="od-icon" aria-hidden="true"><use href="#od-icon-search-20" /></svg>
        </button>
      </div>
    </header>

    <div class="shell">
      <Sidebar
        ref="sidebarRef"
        :username="username"
        :is-collapsed="isSidebarCollapsed"
        @select-session="handleSelectSession"
        @new-chat="handleNewChat"
        @open-panel="(p) => (activeDialog = p)"
        @sessions-loaded="(list) => (sessions = list)"
        @close-drawer="isDrawerOpen = false"
      />

      <main class="main-stage">
        <ChatInterface
          ref="chatInterfaceRef"
          :common-queries="COMMON_QUERIES"
          @message-sent="onMessageSent"
        />
      </main>
    </div>

    <div
      v-if="isDrawerOpen"
      class="scrim"
      @click="isDrawerOpen = false"
    ></div>

    <WorkbenchDialogs
      :active-dialog="activeDialog"
      :sessions="sessions"
      :username="username"
      :theme="theme"
      :common-queries="COMMON_QUERIES"
      @close="activeDialog = null"
      @select-session="handleSelectSession"
      @use-prompt="handleUsePrompt"
      @toggle-theme="toggleTheme"
      @logout="handleLogout"
    />
  </div>

  <AuthView v-else @login-success="handleLoginSuccess" />

  <div v-if="toastMessage" class="toast-region" role="status" aria-live="polite">
    <div class="toast">{{ toastMessage }}</div>
  </div>
</template>

<style scoped>
.app {
  display: grid;
  grid-template-rows: var(--topbar-h) minmax(0, 1fr);
  height: 100dvh;
  background: var(--app-bg);
}

.topbar {
  display: grid;
  grid-template-columns: var(--sidebar-w) minmax(0, 1fr);
  align-items: center;
  gap: var(--space-2);
  height: var(--topbar-h);
  padding-inline-end: 12px;
  background: var(--app-bg);
  border-bottom: 1px solid var(--app-line);
  z-index: 40;
}

.topbar-left {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  min-width: 0;
  height: 100%;
  padding-inline-start: 10px;
}

.brand {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  color: var(--app-fg);
  font-size: 15px;
  font-weight: 600;
  letter-spacing: -0.01em;
}
.brand-name {
  white-space: nowrap;
}
.brand-tag {
  padding: 2px 8px;
  border-radius: var(--radius-pill);
  background: var(--app-elev);
  color: var(--app-fg-muted);
  font-size: var(--text-xs);
  font-weight: 500;
  white-space: nowrap;
}

.topbar-right {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 4px;
  min-width: 0;
}

.shell {
  display: grid;
  grid-template-columns: var(--sidebar-w) minmax(0, 1fr);
  min-height: 0;
}

.main-stage {
  min-height: 0;
  min-width: 0;
  overflow: hidden;
  display: flex;
  flex-direction: column;
}

/* 桌面端侧边栏折叠为图标轨道 */
.app.is-collapsed .shell,
.app.is-collapsed .topbar {
  grid-template-columns: var(--sidebar-rail-w) minmax(0, 1fr);
}
.app.is-collapsed .brand {
  display: none;
}

.app.is-collapsed :deep(.sidebar-scroll) {
  padding-inline: 6px;
  align-items: center;
}
.app.is-collapsed :deep(.new-query-btn),
.app.is-collapsed :deep(.nav-item) {
  justify-content: center;
  padding-inline: 0;
  width: 44px;
}
.app.is-collapsed :deep(.new-query-btn span),
.app.is-collapsed :deep(.nav-item span),
.app.is-collapsed :deep(.sb-section),
.app.is-collapsed :deep(.conn-meta) {
  display: none;
}
.app.is-collapsed :deep(.conn-btn) {
  justify-content: center;
  padding-inline: 0;
}

/* 窄屏抽屉 */
@media (max-width: 1023px) {
  .app .topbar,
  .app.is-collapsed .topbar {
    grid-template-columns: auto minmax(0, 1fr);
  }
  .app.is-collapsed .brand {
    display: inline-flex;
  }
  .shell {
    grid-template-columns: minmax(0, 1fr);
  }
  :deep(.sidebar) {
    position: fixed;
    top: var(--topbar-h);
    left: 0;
    bottom: 0;
    width: var(--sidebar-w);
    z-index: 70;
    background: var(--app-panel);
    box-shadow: var(--app-shadow-menu);
    transform: translateX(-100%);
    transition: transform var(--motion-base) var(--ease-standard);
  }
  .app.is-drawer-open :deep(.sidebar) {
    transform: none;
  }
  .app.is-collapsed :deep(.sidebar-scroll) {
    align-items: stretch;
  }
  .app.is-collapsed :deep(.new-query-btn),
  .app.is-collapsed :deep(.nav-item) {
    justify-content: flex-start;
    padding-inline: 10px;
    width: 100%;
  }
  .app.is-collapsed :deep(.new-query-btn span),
  .app.is-collapsed :deep(.nav-item span),
  .app.is-collapsed :deep(.sb-section) {
    display: block;
  }
  .app.is-collapsed :deep(.conn-meta) {
    display: grid;
  }
  .app.is-collapsed :deep(.conn-btn) {
    justify-content: flex-start;
    padding-inline: 8px;
  }
  .scrim {
    position: fixed;
    inset: var(--topbar-h) 0 0 0;
    z-index: 65;
    background: rgba(0, 0, 0, 0.32);
  }
}

@media (max-width: 767px) {
  .brand-tag {
    display: none;
  }
}
</style>

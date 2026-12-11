<script setup>
import { ref } from 'vue'

const emit = defineEmits(['login-success'])

const isLogin = ref(true)
const username = ref('')
const password = ref('')
const errorMsg = ref('')
const isLoading = ref(false)

const toggleMode = () => {
  isLogin.value = !isLogin.value
  errorMsg.value = ''
}

const handleSubmit = async () => {
  if (!username.value || !password.value) {
    errorMsg.value = '请填写用户名和密码'
    return
  }

  isLoading.value = true
  errorMsg.value = ''

  const endpoint = isLogin.value ? '/api/v1/auth/login' : '/api/v1/auth/register'

  try {
    const response = await fetch(`http://localhost:8000${endpoint}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        username: username.value,
        password: password.value
      })
    })

    const data = await response.json()

    if (!response.ok) {
      console.error('API Error Details:', data)
      throw new Error(data.detail || '请求失败')
    }

    if (isLogin.value) {
      localStorage.setItem('token', data.access_token)
      localStorage.setItem('username', username.value)
      emit('login-success', { username: username.value })
    } else {
      errorMsg.value = '注册成功，请登录'
      isLogin.value = true
      password.value = ''
    }
  } catch (err) {
    errorMsg.value = err.message
  } finally {
    isLoading.value = false
  }
}
</script>

<template>
  <div class="auth-container">
    <div class="auth-card">
      <div class="auth-brand">
        <span class="brand-name">Text to SQL</span>
        <span class="brand-tag">取数工作台</span>
      </div>
      <h2>{{ isLogin ? '欢迎登录' : '创建账号' }}</h2>
      <p class="subtitle">登录以保存并恢复您的历史取数对话</p>

      <div class="form-group">
        <label for="auth-username">用户名</label>
        <input
          id="auth-username"
          v-model="username"
          type="text"
          placeholder="输入用户名"
          @keyup.enter="handleSubmit"
        />
      </div>

      <div class="form-group">
        <label for="auth-password">密码</label>
        <input
          id="auth-password"
          v-model="password"
          type="password"
          placeholder="输入密码"
          @keyup.enter="handleSubmit"
        />
      </div>

      <div v-if="errorMsg" class="error-msg">{{ errorMsg }}</div>

      <button class="submit-btn" @click="handleSubmit" :disabled="isLoading">
        {{ isLoading ? '处理中...' : (isLogin ? '登录' : '注册') }}
      </button>

      <div class="toggle-mode">
        {{ isLogin ? '没有账号？' : '已有账号？' }}
        <a href="#" @click.prevent="toggleMode">{{ isLogin ? '立即注册' : '立即登录' }}</a>
      </div>
    </div>
  </div>
</template>

<style scoped>
.auth-container {
  display: flex;
  justify-content: center;
  align-items: center;
  min-height: 100dvh;
  padding: 20px;
  background: var(--app-side);
}

.auth-card {
  background: var(--app-panel);
  border: 1px solid var(--app-line);
  padding: 36px 32px;
  border-radius: var(--radius-md);
  box-shadow: var(--app-shadow-menu);
  width: 100%;
  max-width: 400px;
}

.auth-brand {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  margin-bottom: 16px;
}

.brand-name {
  font-size: 16px;
  font-weight: 600;
  color: var(--app-fg);
}

.brand-tag {
  padding: 2px 8px;
  border-radius: var(--radius-pill);
  background: var(--app-elev);
  color: var(--app-fg-muted);
  font-size: var(--text-xs);
  font-weight: 500;
}

h2 {
  margin: 0 0 6px;
  text-align: center;
  font-size: 20px;
  font-weight: 600;
  color: var(--app-fg);
}

.subtitle {
  text-align: center;
  color: var(--app-fg-muted);
  font-size: 13px;
  margin: 0 0 26px;
}

.form-group {
  margin-bottom: 18px;
}

label {
  display: block;
  margin-bottom: 6px;
  font-size: 13px;
  font-weight: 500;
  color: var(--app-fg-soft);
}

input {
  width: 100%;
  height: 40px;
  padding: 0 12px;
  border: 1px solid var(--app-line);
  border-radius: var(--radius-sm);
  background: var(--app-panel);
  color: var(--app-fg);
  font-size: 14px;
  transition: border-color var(--motion-fast) var(--ease-standard),
              box-shadow var(--motion-fast) var(--ease-standard);
}

input:focus {
  outline: none;
  border-color: var(--app-accent);
  box-shadow: var(--focus-ring);
}

.error-msg {
  color: var(--danger);
  background: var(--danger-soft);
  padding: 8px 12px;
  border-radius: var(--radius-row);
  font-size: 13px;
  margin-bottom: 16px;
  text-align: center;
}

.submit-btn {
  width: 100%;
  height: 40px;
  background: var(--app-accent);
  color: var(--app-on-accent);
  border-radius: var(--radius-sm);
  font-size: 14px;
  font-weight: 500;
  transition: background-color var(--motion-fast) var(--ease-standard),
              opacity var(--motion-fast) var(--ease-standard);
}

.submit-btn:hover:not(:disabled) {
  background: var(--app-accent-text);
}

.submit-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.toggle-mode {
  margin-top: 18px;
  text-align: center;
  font-size: 13px;
  color: var(--app-fg-muted);
}

.toggle-mode a {
  color: var(--app-accent-text);
  font-weight: 500;
}
</style>

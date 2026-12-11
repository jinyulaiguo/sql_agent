<script setup>
import { ref, watch } from 'vue'

const props = defineProps({
  visible: { type: Boolean, default: false },
  sessionId: { type: String, default: '' },
  exportMeta: { type: Object, default: null }
})

const emit = defineEmits(['close'])

const loading = ref(false)
const errorMsg = ref('')
const page = ref(1)
const pageSize = 20
const totalPages = ref(1)
const totalRows = ref(0)
const columns = ref([])
const rows = ref([])

const loadPage = async (targetPage) => {
  if (!props.sessionId || !props.exportMeta?.file_id) return
  loading.value = true
  errorMsg.value = ''
  try {
    const resp = await fetch(
      `http://localhost:8000/api/v1/sessions/${props.sessionId}/exports/${props.exportMeta.file_id}/preview?page=${targetPage}&page_size=${pageSize}`,
      {
        headers: {
          Authorization: `Bearer ${localStorage.getItem('token')}`
        }
      }
    )
    if (!resp.ok) {
      throw new Error(`加载失败 (${resp.status})`)
    }
    const data = await resp.json()
    columns.value = data.columns || []
    rows.value = data.rows || []
    page.value = data.page || 1
    totalPages.value = data.total_pages || 1
    totalRows.value = data.total_rows || 0
  } catch (err) {
    errorMsg.value = err.message || '无法加载导出预览'
  } finally {
    loading.value = false
  }
}

const downloadCsv = async () => {
  if (!props.sessionId || !props.exportMeta?.file_id) return
  try {
    const resp = await fetch(
      `http://localhost:8000/api/v1/sessions/${props.sessionId}/exports/${props.exportMeta.file_id}/download`,
      {
        headers: {
          Authorization: `Bearer ${localStorage.getItem('token')}`
        }
      }
    )
    if (!resp.ok) throw new Error(`下载失败 (${resp.status})`)
    const blob = await resp.blob()
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `query_export_${props.exportMeta.file_id}.csv`
    document.body.appendChild(link)
    link.click()
    link.remove()
    URL.revokeObjectURL(url)
  } catch (err) {
    errorMsg.value = err.message || 'CSV 下载失败'
  }
}

watch(
  () => [props.visible, props.exportMeta?.file_id],
  ([vis]) => {
    if (vis) {
      loadPage(1)
    }
  }
)
</script>

<template>
  <div v-if="visible" class="csv-modal-backdrop" @click.self="emit('close')">
    <div class="csv-modal">
      <div class="csv-modal-header">
        <div>
          <h3>完整查询明细预览</h3>
          <span class="csv-sub">共 {{ totalRows }} 条脱敏数据（第 {{ page }} / {{ totalPages }} 页）</span>
        </div>
        <div class="csv-actions">
          <button type="button" class="btn-download" @click="downloadCsv">下载 CSV</button>
          <button type="button" class="btn-close" @click="emit('close')">关闭</button>
        </div>
      </div>

      <div v-if="errorMsg" class="csv-error">{{ errorMsg }}</div>
      <div v-else-if="loading" class="csv-loading">正在加载数据...</div>
      <div v-else class="csv-table-wrap">
        <table class="csv-table">
          <thead>
            <tr>
              <th v-for="col in columns" :key="col">{{ col }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(r, idx) in rows" :key="idx">
              <td v-for="col in columns" :key="col">{{ r[col] ?? '-' }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div class="csv-pagination">
        <button type="button" :disabled="page <= 1 || loading" @click="loadPage(page - 1)">上一页</button>
        <span>{{ page }} / {{ totalPages }}</span>
        <button type="button" :disabled="page >= totalPages || loading" @click="loadPage(page + 1)">下一页</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.csv-modal-backdrop {
  position: fixed;
  inset: 0;
  background: rgba(15, 23, 42, 0.45);
  display: flex;
  align-items: center;
  justify-content: center;
  z-index: 1000;
  padding: 20px;
}

.csv-modal {
  background: #ffffff;
  border-radius: 14px;
  width: min(920px, 95vw);
  max-height: 82vh;
  display: flex;
  flex-direction: column;
  padding: 18px 20px;
  box-shadow: 0 20px 50px rgba(0, 0, 0, 0.2);
}

.csv-modal-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 12px;
}

.csv-modal-header h3 {
  margin: 0;
  font-size: 16px;
}

.csv-sub {
  font-size: 12px;
  color: #6b7280;
}

.csv-actions {
  display: flex;
  gap: 8px;
}

.btn-download,
.btn-close,
.csv-pagination button {
  padding: 6px 12px;
  border-radius: 8px;
  border: 1px solid #d1d5db;
  background: #fff;
  cursor: pointer;
  font-size: 13px;
}

.btn-download {
  background: #1a73e8;
  color: #fff;
  border-color: #1a73e8;
}

.csv-table-wrap {
  flex: 1;
  overflow: auto;
  border: 1px solid #e5e7eb;
  border-radius: 8px;
}

.csv-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}

.csv-table th,
.csv-table td {
  padding: 8px 10px;
  border-bottom: 1px solid #f3f4f6;
  text-align: left;
  white-space: nowrap;
}

.csv-table th {
  background: #f9fafb;
  position: sticky;
  top: 0;
}

.csv-loading,
.csv-error {
  padding: 36px;
  text-align: center;
  font-size: 14px;
  color: #6b7280;
}

.csv-error {
  color: #dc2626;
}

.csv-pagination {
  margin-top: 12px;
  display: flex;
  justify-content: flex-end;
  align-items: center;
  gap: 12px;
  font-size: 13px;
}

.csv-pagination button:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
</style>

<script setup>
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { getChartAdapter } from '../charts/adapters'

const props = defineProps({
  chart: {
    type: Object,
    required: true
  },
  adapterName: {
    type: String,
    default: 'echarts'
  }
})

const containerRef = ref(null)
const isReady = ref(false)
const renderError = ref('')

let chartInstance = null
let resizeObserver = null
const adapter = getChartAdapter(props.adapterName)

const renderChart = async () => {
  await nextTick()
  if (!containerRef.value) return
  if (!props.chart || !Array.isArray(props.chart.data) || props.chart.data.length === 0) {
    renderError.value = '暂无可视化数据'
    isReady.value = true
    return
  }

  try {
    renderError.value = ''
    if (!chartInstance) {
      chartInstance = adapter.mount(containerRef.value, props.chart)
    } else {
      adapter.update(chartInstance, props.chart)
    }
    isReady.value = true
  } catch (err) {
    console.error('图表渲染失败:', err)
    renderError.value = '图表渲染失败'
    isReady.value = true
  }
}

onMounted(() => {
  renderChart()
  if (typeof ResizeObserver !== 'undefined' && containerRef.value) {
    resizeObserver = new ResizeObserver(() => {
      adapter.resize(chartInstance)
    })
    resizeObserver.observe(containerRef.value)
  }
})

watch(
  () => props.chart,
  () => {
    renderChart()
  },
  { deep: true }
)

onBeforeUnmount(() => {
  if (resizeObserver) {
    resizeObserver.disconnect()
    resizeObserver = null
  }
  if (chartInstance) {
    adapter.destroy(chartInstance)
    chartInstance = null
  }
})

const handleDownloadImage = () => {
  if (!chartInstance || renderError.value) return
  adapter.exportImage?.(chartInstance, props.chart?.title || 'chart')
}
</script>

<template>
  <div class="chart-card">
    <div class="chart-card-header">
      <span class="chart-title">{{ chart.title || '数据分析图表' }}</span>
      <div class="chart-header-actions">
        <span class="chart-badge">{{ chart.chart_type }} · {{ (chart.data || []).length }} 项</span>
        <button
          v-if="isReady && !renderError"
          type="button"
          class="chart-download-btn"
          @click="handleDownloadImage"
        >
          下载图片
        </button>
      </div>
    </div>
    <div class="chart-stage">
      <div v-if="!isReady" class="chart-skeleton">正在加载图表...</div>
      <div v-if="renderError" class="chart-empty">{{ renderError }}</div>
      <div v-show="!renderError" ref="containerRef" class="chart-canvas"></div>
    </div>
  </div>
</template>

<style scoped>
.chart-card {
  margin: 12px 0;
  border: 1px solid var(--border-color, #e3e6ea);
  border-radius: 12px;
  background: var(--surface-bg, #ffffff);
  padding: 14px 16px;
}

.chart-card-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 10px;
}

.chart-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary, #1f2937);
}

.chart-badge {
  font-size: 12px;
  color: var(--text-secondary, #6b7280);
  background: #f3f4f6;
  padding: 2px 8px;
  border-radius: 999px;
}

.chart-header-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

.chart-download-btn {
  padding: 2px 10px;
  font-size: 12px;
  border-radius: 999px;
  border: 1px solid #d1d5db;
  background: #ffffff;
  color: #374151;
  cursor: pointer;
  transition: all 0.15s ease;
}

.chart-download-btn:hover {
  border-color: #1a73e8;
  color: #1a73e8;
}

.chart-stage {
  position: relative;
  width: 100%;
  height: 300px;
}

.chart-canvas {
  width: 100%;
  height: 100%;
}

.chart-skeleton,
.chart-empty {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 13px;
  color: #6b7280;
  background: #f9fafb;
  border-radius: 8px;
}
</style>

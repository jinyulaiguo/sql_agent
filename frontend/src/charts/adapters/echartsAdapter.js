import * as echarts from 'echarts/core'
import { BarChart, LineChart, PieChart, ScatterChart } from 'echarts/charts'
import {
  GridComponent,
  LegendComponent,
  TitleComponent,
  TooltipComponent
} from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'

echarts.use([
  BarChart,
  LineChart,
  PieChart,
  ScatterChart,
  GridComponent,
  LegendComponent,
  TitleComponent,
  TooltipComponent,
  CanvasRenderer
])

const PALETTE = ['#4285f4', '#34a853', '#fbbc04', '#ea4335', '#8e24aa', '#00acc1', '#fb8c00']

function toNumber(val) {
  const num = Number(val)
  return Number.isFinite(num) ? num : 0
}

function buildBarOrLineOption(chart) {
  const rows = Array.isArray(chart.data) ? chart.data : []
  const xField = chart.x_field
  const yFields = Array.isArray(chart.y_fields) ? chart.y_fields : []
  const seriesField = chart.series_field
  const chartType = chart.chart_type === 'line' ? 'line' : 'bar'

  if (seriesField) {
    const xValues = [...new Set(rows.map((r) => String(r[xField] ?? '')))]
    const groupValues = [...new Set(rows.map((r) => String(r[seriesField] ?? '')))]
    const primaryY = yFields[0]
    const lookup = new Map()
    for (const r of rows) {
      lookup.set(`${String(r[xField] ?? '')}__${String(r[seriesField] ?? '')}`, toNumber(r[primaryY]))
    }
    const series = groupValues.map((g) => ({
      name: g,
      type: chartType,
      smooth: chartType === 'line',
      data: xValues.map((x) => lookup.get(`${x}__${g}`) ?? 0)
    }))

    return {
      color: PALETTE,
      tooltip: { trigger: 'axis' },
      legend: { bottom: 0, type: 'scroll' },
      grid: { left: 48, right: 24, top: 24, bottom: 48, containLabel: true },
      xAxis: {
        type: 'category',
        data: xValues,
        axisLabel: { rotate: xValues.length > 8 ? 30 : 0 }
      },
      yAxis: { type: 'value' },
      series
    }
  }

  const xValues = rows.map((r) => String(r[xField] ?? ''))
  // 检测多指标量纲是否差异过大（>20 倍自动启用双 Y 轴）
  let useDualAxis = false
  if (yFields.length === 2) {
    const max0 = Math.max(...rows.map((r) => Math.abs(toNumber(r[yFields[0]]))), 1)
    const max1 = Math.max(...rows.map((r) => Math.abs(toNumber(r[yFields[1]]))), 1)
    if (Math.max(max0, max1) / Math.min(max0, max1) > 20) {
      useDualAxis = true
    }
  }

  const series = yFields.map((y, idx) => ({
    name: y,
    type: chartType,
    smooth: chartType === 'line',
    yAxisIndex: useDualAxis && idx === 1 ? 1 : 0,
    barMaxWidth: 36,
    data: rows.map((r) => toNumber(r[y]))
  }))

  return {
    color: PALETTE,
    tooltip: { trigger: 'axis' },
    legend: yFields.length > 1 ? { bottom: 0, type: 'scroll' } : undefined,
    grid: { left: 48, right: useDualAxis ? 48 : 24, top: 24, bottom: yFields.length > 1 ? 48 : 28, containLabel: true },
    xAxis: {
      type: 'category',
      data: xValues,
      axisLabel: { rotate: xValues.length > 8 ? 30 : 0 }
    },
    yAxis: useDualAxis
      ? [
          { type: 'value', name: yFields[0] },
          { type: 'value', name: yFields[1] }
        ]
      : { type: 'value' },
    series
  }
}

function buildPieOption(chart) {
  const rows = Array.isArray(chart.data) ? chart.data : []
  const xField = chart.x_field
  const yField = (chart.y_fields && chart.y_fields[0]) || ''
  let items = rows
    .map((r) => ({
      name: String(r[xField] ?? ''),
      value: Math.max(0, toNumber(r[yField]))
    }))
    .sort((a, b) => b.value - a.value)

  // 超过 12 项合并长尾，防止饼图标签重叠
  if (items.length > 12) {
    const top = items.slice(0, 10)
    const restSum = items.slice(10).reduce((acc, cur) => acc + cur.value, 0)
    top.push({ name: '其他', value: Number(restSum.toFixed(2)) })
    items = top
  }

  return {
    color: PALETTE,
    tooltip: { trigger: 'item', formatter: '{b}: {c} ({d}%)' },
    legend: { bottom: 0, type: 'scroll' },
    series: [
      {
        name: chart.title || yField,
        type: 'pie',
        radius: ['40%', '68%'],
        center: ['50%', '45%'],
        itemStyle: { borderRadius: 4, borderColor: '#fff', borderWidth: 1.5 },
        data: items
      }
    ]
  }
}

function buildScatterOption(chart) {
  const rows = Array.isArray(chart.data) ? chart.data : []
  const xField = chart.x_field
  const yField = (chart.y_fields && chart.y_fields[0]) || ''

  return {
    color: PALETTE,
    tooltip: {
      trigger: 'item',
      formatter: (params) => {
        const val = params.value || []
        return `${xField}: ${val[0]}<br/>${yField}: ${val[1]}`
      }
    },
    grid: { left: 48, right: 24, top: 24, bottom: 32, containLabel: true },
    xAxis: { type: 'value', name: xField },
    yAxis: { type: 'value', name: yField },
    series: [
      {
        type: 'scatter',
        symbolSize: 10,
        data: rows.map((r) => [toNumber(r[xField]), toNumber(r[yField])])
      }
    ]
  }
}

export function buildEChartsOption(chart) {
  switch (chart.chart_type) {
    case 'pie':
      return buildPieOption(chart)
    case 'scatter':
      return buildScatterOption(chart)
    case 'line':
    case 'bar':
    default:
      return buildBarOrLineOption(chart)
  }
}

export const echartsAdapter = {
  mount(el, chart) {
    const instance = echarts.init(el)
    instance.setOption(buildEChartsOption(chart), true)
    return instance
  },
  update(instance, chart) {
    if (!instance) return
    instance.setOption(buildEChartsOption(chart), true)
  },
  resize(instance) {
    if (instance) instance.resize()
  },
  destroy(instance) {
    if (instance) instance.dispose()
  },
  exportImage(instance, filename = 'chart') {
    if (!instance) return
    const dataUrl = instance.getDataURL({
      type: 'png',
      pixelRatio: 2,
      backgroundColor: '#ffffff'
    })
    const safeName = String(filename || 'chart').replace(/[\\/:*?"<>|]+/g, '_')
    const link = document.createElement('a')
    link.href = dataUrl
    link.download = `${safeName}.png`
    document.body.appendChild(link)
    link.click()
    link.remove()
  }
}

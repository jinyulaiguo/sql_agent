import { echartsAdapter } from './echartsAdapter'

const ADAPTERS = {
  echarts: echartsAdapter
}

export function getChartAdapter(name = 'echarts') {
  return ADAPTERS[name] || echartsAdapter
}

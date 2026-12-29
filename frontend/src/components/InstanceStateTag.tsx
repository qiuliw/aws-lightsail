import { Tag } from 'antd'

export const instanceStateLabel: Record<string, string> = {
  running: '运行中',
  stopped: '已关机',
  pending: '创建中',
  stopping: '关机中',
  starting: '启动中',
  rebooting: '重启中',
  shutting_down: '关闭中',
  terminated: '已终止',
  unknown: '未知',
}

const stateColor: Record<string, string> = {
  running: 'green',
  pending: 'processing',
  stopping: 'orange',
  starting: 'processing',
}

export default function InstanceStateTag({ state }: { state: string }) {
  return <Tag color={stateColor[state]}>{instanceStateLabel[state] || state}</Tag>
}

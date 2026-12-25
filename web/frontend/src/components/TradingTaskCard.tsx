import type { ReactNode } from 'react'
import {
  Button,
  Card,
  Collapse,
  Modal,
  Space,
  Tag,
  Typography,
} from 'antd'
import { PlayCircleOutlined, ScheduleOutlined } from '@ant-design/icons'
import type { NightlyStatus, TradingTaskKey } from '../api'

const { Paragraph, Text } = Typography

export type TradingRunConfig = {
  title: string
  width?: number
  intro: string
  params?: { label: string; value: string }[]
  steps: string[]
  warning?: string
  footer?: string
}

type Props = {
  taskKey: TradingTaskKey
  title: string
  blurb: string
  status: NightlyStatus | null
  busy: string
  runConfig: TradingRunConfig
  onAction: (key: TradingTaskKey, action: string) => void
  extraActions?: ReactNode
  showReport?: boolean
  reportLabel?: string
}

function enabledTag(enabled: boolean | undefined) {
  if (enabled === undefined) return <Tag>未知</Tag>
  return enabled ? <Tag color="success">已启用</Tag> : <Tag color="default">已禁用</Tag>
}

function execTag(status: string | null | undefined) {
  const s = status || 'Ready'
  if (s === 'Running') return <Tag color="processing">执行中</Tag>
  if (s === 'Disabled') return <Tag color="default">未启用</Tag>
  return <Tag color="success">待命</Tag>
}

/** 交易时段定时任务卡片：样式与 JobsPage 的夜跑/盘前卡片一致。 */
export default function TradingTaskCard({
  taskKey,
  title,
  blurb,
  status,
  busy,
  runConfig,
  onAction,
  extraActions,
  showReport = false,
  reportLabel,
}: Props) {
  const runKey = `${taskKey}-run`
  return (
    <Card
      className="panel-card"
      title={
        <Space>
          <ScheduleOutlined />
          {title}
        </Space>
      }
    >
      <Paragraph style={{ marginTop: 0 }}>{blurb}</Paragraph>
      <div style={{ marginBottom: 12 }}>
        <Text type="secondary" style={{ marginRight: 8 }}>
          当前定时任务状态：
        </Text>
        <Space size={6}>
          {enabledTag(status?.enabled)}
          {execTag(status?.status)}
        </Space>
      </div>
      <div className="trading-task-grid">
        <div>
          {[
            { k: '日程', v: status?.schedule || '—' },
            { k: '上次运行', v: status?.last_run || '—' },
            { k: '上次结果', v: status?.last_status || '—' },
            { k: '上次信息', v: status?.last_message || '—' },
            { k: '下次运行', v: status?.next_run || '—' },
          ].map((item) => (
            <div className="kv-row" key={item.k}>
              <Text type="secondary">{item.k}</Text>
              <Text code style={{ maxWidth: '70%', textAlign: 'right' }}>
                {item.v}
              </Text>
            </div>
          ))}
        </div>
        <div>
          <Collapse
            size="small"
            items={[
              ...(showReport
                ? [{
                    key: 'report',
                    label: reportLabel || '最近一份复盘报告',
                    children: (
                      <pre className="mono job-pre" style={{ maxHeight: 320 }}>
                        {(status?.latest_report || '').trim() || '暂无报告'}
                      </pre>
                    ),
                  }]
                : []),
              {
                key: 'logs',
                label: '调度日志预览（最近 100 行）',
                children: (
                  <>
                    {status?.log_file && (
                      <div style={{ marginBottom: 8 }}>
                        <Text type="secondary">完整日志文件：</Text>
                        <Text code copyable style={{ fontSize: 12 }}>
                          {status.log_file}
                        </Text>
                      </div>
                    )}
                    <pre className="mono job-pre" style={{ maxHeight: 320 }}>
                      {(status?.logs || []).join('\n') || '暂无日志'}
                    </pre>
                  </>
                ),
              },
            ]}
          />
        </div>
      </div>
      <div style={{ marginTop: 12, overflowX: 'auto' }}>
        <Space size={8} wrap={false} style={{ whiteSpace: 'nowrap' }}>
          <Button
            type="primary"
            icon={<PlayCircleOutlined />}
            loading={busy === runKey}
            disabled={!!busy && busy !== runKey}
            onClick={() => {
              Modal.confirm({
                title: runConfig.title,
                width: 520,
                content: (
                  <Space orientation="vertical" size={10} style={{ width: '100%', marginTop: 8 }}>
                    <Text>{runConfig.intro}</Text>
                    {runConfig.params && runConfig.params.length > 0 && (
                      <div>
                        <Text strong>参数</Text>
                        {runConfig.params.map((p) => (
                          <div className="kv-row" key={p.label}>
                            <Text type="secondary">{p.label}</Text>
                            <Text code>{p.value}</Text>
                          </div>
                        ))}
                      </div>
                    )}
                    <div>
                      <Text strong>将依次执行</Text>
                      <ol style={{ margin: '8px 0 0', paddingLeft: 20 }}>
                        {runConfig.steps.map((step, i) => (
                          <li key={i}>{step}</li>
                        ))}
                      </ol>
                    </div>
                    {runConfig.warning && (
                      <Text type="warning" style={{ fontSize: 12 }}>
                        {runConfig.warning}
                      </Text>
                    )}
                    {runConfig.footer && (
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        {runConfig.footer}
                      </Text>
                    )}
                  </Space>
                ),
                okText: '开始执行',
                cancelText: '取消',
                onOk: () => onAction(taskKey, 'run'),
              })
            }}
          >
            立即跑
          </Button>
          <Button
            disabled={!!busy}
            loading={busy === `${taskKey}-enable`}
            onClick={() => onAction(taskKey, 'enable')}
          >
            启用
          </Button>
          <Button
            disabled={!!busy}
            loading={busy === `${taskKey}-disable`}
            onClick={() => onAction(taskKey, 'disable')}
          >
            禁用
          </Button>
          {extraActions}
        </Space>
      </div>
    </Card>
  )
}

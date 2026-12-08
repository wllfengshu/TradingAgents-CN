import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Badge, Button, Card, Space, Typography } from 'antd'
import { LoadingOutlined } from '@ant-design/icons'
import { api, type JobInfo } from '../api'

export default function JobToast() {
  const nav = useNavigate()
  const [job, setJob] = useState<JobInfo | null>(null)

  useEffect(() => {
    let alive = true
    const tick = async () => {
      try {
        const res = await api.listJobs()
        if (!alive) return
        const running = res.items.find((j) => j.status === 'queued' || j.status === 'running')
        setJob(running || null)
      } catch {
        /* ignore */
      }
      if (alive) setTimeout(() => void tick(), 5000)
    }
    void tick()
    return () => {
      alive = false
    }
  }, [])

  if (!job) return null

  return (
    <Card className="job-toast" size="small">
      <Space orientation="vertical" size={6} style={{ width: '100%' }}>
        <Space>
          <Badge status="processing" />
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            任务进行中
          </Typography.Text>
          <LoadingOutlined />
        </Space>
        <Typography.Text strong>
          {job.kind} · {job.status}
        </Typography.Text>
        <Typography.Text type="secondary" ellipsis>
          {job.message || '…'}
        </Typography.Text>
        <Button type="link" size="small" style={{ paddingInline: 0 }} onClick={() => nav('/ops/jobs')}>
          查看任务 →
        </Button>
      </Space>
    </Card>
  )
}

import { useState } from 'react'
import { Alert, Button, Card, Form, Input, Typography } from 'antd'
import { api } from '../api'

export default function LoginPage({ onLoggedIn }: { onLoggedIn: () => void }) {
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)

  return (
    <div className="zs-login">
      <Card className="zs-login-card">
        <Typography.Title level={3} style={{ marginTop: 0 }}>
          登录 ZStock
        </Typography.Title>
        <Typography.Paragraph type="secondary">
          控制台可以查看持仓并下单，进入前需要管理员密码。
        </Typography.Paragraph>
        {error ? <Alert type="error" showIcon message={error} style={{ marginBottom: 16 }} /> : null}
        <Form
          layout="vertical"
          onFinish={async (values: { password: string }) => {
            setLoading(true)
            setError('')
            try {
              await api.login(values.password)
              onLoggedIn()
            } catch (err) {
              setError(err instanceof Error ? err.message : '登录失败')
            } finally {
              setLoading(false)
            }
          }}
        >
          <Form.Item
            label="管理员密码"
            name="password"
            rules={[{ required: true, message: '请输入密码' }]}
          >
            <Input.Password autoFocus autoComplete="current-password" />
          </Form.Item>
          <Button type="primary" htmlType="submit" block loading={loading}>
            登录
          </Button>
        </Form>
      </Card>
    </div>
  )
}

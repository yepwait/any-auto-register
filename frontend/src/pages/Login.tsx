import { useState } from 'react'
import { App, Card, ConfigProvider, Form, Input, Button, Typography } from 'antd'
import { LockOutlined, SafetyCertificateOutlined, UserOutlined } from '@ant-design/icons'
import { getTheme, type SkinMode, type ThemeMode } from '@/theme'
import { setToken } from '@/lib/utils'

type Step = 'password' | '2fa'


function errorMessage(error: unknown, fallback: string) {
  return error instanceof Error ? error.message : fallback
}


function AuthStoryPanel() {
  return (
    <section className="auth-story-panel">
      <div className="auth-story-brand">
        <div className="admin-brand-mark"><SafetyCertificateOutlined /></div>
        <div>
          <strong>Any Register.</strong>
          <small>账号自动化控制台</small>
        </div>
      </div>
      <div className="auth-story-copy">
        <span className="auth-story-kicker">LOCAL CONTROL PLANE</span>
        <h1>把账号、任务与凭证，放在同一个工作空间。</h1>
        <p>集中管理注册任务、平台账号与自动维护状态；每个操作都保留清晰的执行反馈。</p>
        <div className="auth-story-points">
          <span><SafetyCertificateOutlined /> 凭证按本地安全策略保存</span>
          <span><UserOutlined /> 多平台账号统一管理</span>
          <span><LockOutlined /> 登录和维护入口可控</span>
        </div>
      </div>
      <small className="auth-story-footer">仅用于已授权的本地管理环境</small>
    </section>
  )
}

function LoginContent() {
  const { message } = App.useApp()
  const [step, setStep] = useState<Step>('password')
  const [tempToken, setTempToken] = useState('')
  const [loading, setLoading] = useState(false)

  const handleLogin = async (values: { password: string }) => {
    setLoading(true)
    try {
      const res = await fetch('/api/auth/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password: values.password }),
      })
      const data = await res.json()
      if (!res.ok) throw new Error(data.detail || '登录失败')
      if (data.requires_2fa) {
        setTempToken(data.temp_token)
        setStep('2fa')
      } else {
        setToken(data.access_token)
        window.location.href = '/'
      }
    } catch (error: unknown) {
      message.error(errorMessage(error, '登录失败'))
    } finally {
      setLoading(false)
    }
  }

  const handleTotp = async (values: { code: string }) => {
    setLoading(true)
    try {
      const res = await fetch('/api/auth/verify-totp', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ temp_token: tempToken, code: values.code }),
      })
      const data = await res.json()
      if (!res.ok) throw new Error(data.detail || '验证失败')
      setToken(data.access_token)
      window.location.href = '/'
    } catch (error: unknown) {
      message.error(errorMessage(error, '验证失败'))
    } finally {
      setLoading(false)
    }
  }

  const cardStyle: React.CSSProperties = {
    width: '100%',
    maxWidth: 380,
    boxShadow: 'none',
    borderRadius: 12,
  }

  const wrapStyle: React.CSSProperties = {
    minHeight: '100vh',
    display: 'grid',
    background: 'var(--bg-layout)',
  }

  if (step === '2fa') {
    return (
      <div className="auth-shell" style={wrapStyle}>
        <AuthStoryPanel />
        <div className="auth-form-panel">
        <Card className="auth-card"
          style={cardStyle}
          title={
            <div style={{ textAlign: 'center', padding: '8px 0' }}>
              <SafetyCertificateOutlined style={{ fontSize: 28, color: 'var(--accent)', marginBottom: 8, display: 'block' }} />
              <div style={{ fontSize: 18, fontWeight: 700 }}>双因素验证</div>
              <Typography.Text type="secondary" style={{ fontSize: 13, fontWeight: 400 }}>
                请输入验证器 App 中的 6 位验证码
              </Typography.Text>
            </div>
          }
        >
          <Form layout="vertical" onFinish={handleTotp} requiredMark={false}>
            <Form.Item
              name="code"
              label="验证码"
              rules={[
                { required: true, message: '请输入验证码' },
                { len: 6, message: '验证码为 6 位数字' },
              ]}
            >
              <Input
                prefix={<SafetyCertificateOutlined />}
                placeholder="000000"
                size="large"
                maxLength={6}
                style={{ letterSpacing: 6, textAlign: 'center' }}
              />
            </Form.Item>
            <Form.Item style={{ marginBottom: 0, marginTop: 8 }}>
              <Button type="primary" htmlType="submit" block size="large" loading={loading}>
                验证并登录
              </Button>
            </Form.Item>
            <div style={{ textAlign: 'center', marginTop: 12 }}>
              <Button type="link" size="small" onClick={() => setStep('password')}>
                返回密码登录
              </Button>
            </div>
          </Form>
        </Card>
        </div>
      </div>
    )
  }

  return (
    <div className="auth-shell" style={wrapStyle}>
      <AuthStoryPanel />
      <div className="auth-form-panel">
      <Card className="auth-card"
        style={cardStyle}
        title={
          <div style={{ textAlign: 'center', padding: '8px 0', background: 'transparent' }}>
            <UserOutlined style={{ fontSize: 28, color: 'var(--accent)', marginBottom: 8, display: 'block' }} />
            <div style={{ fontSize: 18, fontWeight: 700 }}>请输入密码登录</div>
          </div>
        }
      >
        <Form layout="vertical" onFinish={handleLogin} requiredMark={false}>
          <Form.Item
            name="password"
            label="密码"
            rules={[{ required: true, message: '请输入密码' }]}
          >
            <Input.Password prefix={<LockOutlined />} placeholder="请输入访问密码" size="large" />
          </Form.Item>
          <Form.Item style={{ marginBottom: 0, marginTop: 8 }}>
            <Button type="primary" htmlType="submit" block size="large" loading={loading}>
              登录
            </Button>
          </Form.Item>
        </Form>
      </Card>
      </div>
    </div>
  )
}

export default function Login() {
  const themeMode = (localStorage.getItem('theme') as ThemeMode) || 'dark'
  const skinMode = (localStorage.getItem('ui-skin') as SkinMode) || 'designed'
  const currentTheme = getTheme(themeMode, skinMode)

  return (
    <ConfigProvider theme={currentTheme}>
      <App>
        <LoginContent />
      </App>
    </ConfigProvider>
  )
}

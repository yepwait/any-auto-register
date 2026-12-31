import { BrowserRouter, Routes, Route, useLocation, useNavigate } from 'react-router-dom'
import { lazy, Suspense, useState, useEffect } from 'react'
import { App as AntdApp, ConfigProvider, Layout, Menu, Button, Spin } from 'antd'
import {
  CloudOutlined,
  DashboardOutlined,
  MailOutlined,
  PlusOutlined,
  UserOutlined,
  GlobalOutlined,
  HistoryOutlined,
  SettingOutlined,
  SunOutlined,
  MoonOutlined,
  BgColorsOutlined,
  LogoutOutlined,
  PlayCircleOutlined,
  CreditCardOutlined,
  SafetyCertificateOutlined,
  TeamOutlined,
} from '@ant-design/icons'
import zhCN from 'antd/es/locale/zh_CN'
const Dashboard = lazy(() => import('@/pages/Dashboard'))
const Accounts = lazy(() => import('@/pages/Accounts'))
const ICloudPage = lazy(() => import('@/pages/ICloud'))
const MailPoolPage = lazy(() => import('@/pages/MailPoolPage'))
const RegisterTaskPage = lazy(() => import('@/pages/RegisterTaskPage'))
const Proxies = lazy(() => import('@/pages/Proxies'))
const Settings = lazy(() => import('@/pages/Settings'))
const TaskHistory = lazy(() => import('@/pages/TaskHistory'))
const RunningTasks = lazy(() => import('@/pages/RunningTasks'))
const Payments = lazy(() => import('@/pages/Payments'))
const Inspection = lazy(() => import('@/pages/Inspection'))
const SmsStock = lazy(() => import('@/pages/SmsStock'))
const TeamAccounts = lazy(() => import('@/pages/TeamAccounts'))
const Login = lazy(() => import('@/pages/Login'))
import { applyThemeVars, getTheme, type SkinMode } from './theme'
import { apiFetch, clearToken, getToken } from '@/lib/utils'

const { Sider, Content } = Layout
const ChatgptWebPool = lazy(() => import('@/pages/ChatgptWebPool'))


const PAGE_TITLES: Record<string, string> = {
  '/': '运营总览',
  '/register': '新建注册任务',
  '/mail-pool': '邮箱池',
  '/icloud': 'iCloud 邮箱',
  '/running-tasks': '任务运行',
  '/payments': '支付中心',
  '/inspection': 'Codex／RT 巡检',
  '/chatgpt-web-pool': 'Web 账号池',
  '/team-accounts': 'Team 账号',
  '/sms-stock': '接码补库',
  '/history': '任务历史',
  '/proxies': '代理管理',
}

function pageTitleFor(path: string) {
  if (path.startsWith('/accounts')) return 'ChatGPT 账号'
  if (path.startsWith('/settings')) return '全局配置'
  return PAGE_TITLES[path] || '控制台'
}

function ProtectedLayout() {
  const navigate = useNavigate()
  const [ready, setReady] = useState(false)

  useEffect(() => {
    fetch('/api/auth/status')
      .then(r => r.json())
      .then(s => {
        const token = getToken()
        if (s.has_password && !token) {
          navigate('/login', { replace: true })
        } else {
          setReady(true)
        }
      })
      .catch(() => setReady(true))
  }, [navigate])

  if (!ready) {
    return (
      <div style={{ minHeight: '100vh', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
        <Spin size="large" />
      </div>
    )
  }

  return <AppContent />
}

function AppContent() {
  const [themeMode, setThemeMode] = useState<'dark' | 'light'>(() =>
    (localStorage.getItem('theme') as 'dark' | 'light') || 'dark'
  )
  const [skinMode, setSkinMode] = useState<SkinMode>(() =>
    (localStorage.getItem('ui-skin') as SkinMode) || 'designed'
  )
  const [collapsed, setCollapsed] = useState(false)
  const [platforms, setPlatforms] = useState<{ key: string; label: string }[]>([])
  const [hasPassword, setHasPassword] = useState(false)
  const location = useLocation()
  const navigate = useNavigate()

  useEffect(() => {
    applyThemeVars(themeMode, skinMode)
    localStorage.setItem('theme', themeMode)
    localStorage.setItem('ui-skin', skinMode)
  }, [themeMode, skinMode])

  useEffect(() => {
    fetch('/api/auth/status').then(r => r.json()).then(s => setHasPassword(s.has_password)).catch(() => {})
  }, [])

  useEffect(() => {
    apiFetch('/platforms')
      .then((data: unknown) => {
        const next = Array.isArray(data) ? data.flatMap(item => {
          if (!item || typeof item !== 'object') return []
          const record = item as Record<string, unknown>
          const key = typeof record.name === 'string' ? record.name : ''
          const label = typeof record.display_name === 'string' ? record.display_name : key
          return key ? [{ key, label }] : []
        }) : []
        setPlatforms(next)
      })
      .catch(() => {})
  }, [])

  const isLight = themeMode === 'light'
  const isDesigned = skinMode === 'designed'
  const currentTheme = getTheme(themeMode, skinMode)

  const getSelectedKey = () => {
    const path = location.pathname
    if (path === '/') return ['/']
    if (path.startsWith('/accounts')) return [path]
    if (path === '/mail-pool') return ['/mail-pool']
    if (path === '/icloud') return ['/icloud']
    if (path === '/register') return ['/register']
    if (path === '/history') return ['/history']
    if (path === '/proxies') return ['/proxies']
    if (path === '/settings') return ['/settings']
    if (path === '/running-tasks') return ['/running-tasks']
    if (path === '/payments') return ['/payments']
    if (path.startsWith('/inspection')) return ['/inspection']
    if (path.startsWith('/chatgpt-web-pool')) return ['/chatgpt-web-pool']
    if (path.startsWith('/team-accounts')) return ['/team-accounts']
    if (path.startsWith('/sms-stock')) return ['/sms-stock']
    return ['/']
  }

  const menuItems = [
    {
      key: '/',
      icon: <DashboardOutlined />,
      label: '仪表盘',
    },
    {
      key: '/register',
      icon: <PlusOutlined />,
      label: '新建任务',
    },
    {
      key: '/running-tasks',
      icon: <PlayCircleOutlined />,
      label: '任务运行',
    },
    {
      key: '/inspection',
      icon: <SafetyCertificateOutlined />,
      label: 'Codex／RT 巡检',
    },
    {
      key: '/chatgpt-web-pool',
      icon: <GlobalOutlined />,
      label: 'Web 账号池',
    },
    {
      key: '/team-accounts',
      icon: <TeamOutlined />,
      label: 'Team 账号',
    },
    {
      key: '/sms-stock',
      icon: <SafetyCertificateOutlined />,
      label: '接码自动补库',
    },
    {
      key: '/payments',
      icon: <CreditCardOutlined />,
      label: '支付中心',
    },
    {
      key: '/accounts',
      icon: <UserOutlined />,
      label: '平台管理',
      children: platforms.filter(p => p.key !== 'icloud').map(p => ({
        key: `/accounts/${p.key}`,
        label: p.label,
      })),
    },
    {
      key: '/mail-pool',
      icon: <MailOutlined aria-hidden="true" />,
      label: '邮箱池',
    },
    {
      key: '/icloud',
      icon: <CloudOutlined />,
      label: 'iCloud 邮箱',
    },
    {
      key: '/history',
      icon: <HistoryOutlined />,
      label: '任务历史',
    },
    {
      key: '/proxies',
      icon: <GlobalOutlined />,
      label: '代理管理',
    },
    {
      key: '/settings',
      icon: <SettingOutlined />,
      label: '全局配置',
    },
  ]

  return (
    <ConfigProvider theme={currentTheme} locale={zhCN}>
      <AntdApp>
      <Layout className="admin-app-layout">
        <Sider
          className="admin-sidebar"
          collapsible
          breakpoint="lg"
          collapsedWidth={64}
          onBreakpoint={broken => { if (broken) setCollapsed(true) }}
          collapsed={collapsed}
          onCollapse={setCollapsed}
          style={{
            background: 'var(--bg-container)',
            borderRight: '1px solid var(--border)',
            position: 'sticky',
            top: 0,
            height: '100dvh',
            overflow: 'hidden',
          }}
          width={200}
        >
          <div className="admin-brand">
            <div className="admin-brand-mark"><DashboardOutlined /></div>
            {!collapsed ? (
              <div className="admin-brand-copy">
                <strong>Any Register.</strong>
                <small>账号自动化控制台</small>
              </div>
            ) : null}
          </div>
          <Menu
            mode="inline"
            selectedKeys={getSelectedKey()}
            defaultOpenKeys={['/accounts']}
            items={menuItems}
            onClick={({ key }) => navigate(key)}
            style={{
              borderRight: 0,
              background: 'transparent',
              flex: '1 1 auto',
              minHeight: 0,
              overflowY: 'auto',
            }}
          />
          <div
            style={{
              padding: '8px 16px',
              flexShrink: 0,
              display: 'flex',
              flexDirection: 'column',
              gap: 8,
            }}
          >
            <Button
              block
              icon={<BgColorsOutlined />}
              title={isDesigned ? '切换回原版皮肤' : '切换到设计版皮肤'}
              onClick={() => setSkinMode(isDesigned ? 'original' : 'designed')}
              style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: collapsed ? 'center' : 'space-between',
              }}
            >
              {!collapsed && (isDesigned ? '使用原版' : '切换设计版')}
            </Button>
            {!isDesigned ? (
              <Button
                block
                icon={isLight ? <SunOutlined /> : <MoonOutlined />}
                onClick={() => setThemeMode(isLight ? 'dark' : 'light')}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: collapsed ? 'center' : 'space-between',
                }}
              >
                {!collapsed && (isLight ? '亮色模式' : '暗色模式')}
              </Button>
            ) : null}
            {hasPassword && (
              <Button
                block
                danger
                icon={<LogoutOutlined />}
                onClick={() => { clearToken(); navigate('/login') }}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: collapsed ? 'center' : 'space-between',
                }}
              >
                {!collapsed && '退出登录'}
              </Button>
            )}
          </div>
        </Sider>
        <Content
          className="admin-shell-content"
          style={{
            display: 'flex',
            flexDirection: 'column',
            overflow: 'hidden',
            background: 'var(--bg-layout)',
          }}
        >
          <header className="admin-topbar">
            <div className="admin-topbar-title">{pageTitleFor(location.pathname)}</div>
            <div className="admin-topbar-meta">
              <span className="admin-environment">本地控制台</span>
              <span className="admin-topbar-user">
                <UserOutlined />
                {hasPassword ? '管理员' : '本地用户'}
                <span className="admin-user-avatar">{hasPassword ? '管' : '本'}</span>
              </span>
            </div>
          </header>
          <div className="admin-shell-scroll">
          <Suspense fallback={<div style={{ padding: 80, textAlign: 'center' }}><Spin size="large" /></div>}>
          <Routes>
            <Route path="/" element={<Dashboard />} />
            <Route path="/accounts" element={<Accounts />} />
            <Route path="/accounts/:platform" element={<Accounts />} />
            <Route path="/register" element={<RegisterTaskPage />} />
            <Route path="/mail-pool" element={<MailPoolPage />} />
            <Route path="/icloud" element={<ICloudPage />} />
            <Route path="/running-tasks" element={<RunningTasks />} />
            <Route path="/payments" element={<Payments />} />
            <Route path="/inspection" element={<Inspection />} />
            <Route path="/chatgpt-web-pool" element={
              <Suspense fallback={<div style={{ padding: 80, textAlign: 'center' }}><Spin size="large" /></div>}>
                <ChatgptWebPool />
              </Suspense>
            } />
            <Route path="/team-accounts" element={<TeamAccounts />} />
            <Route path="/sms-stock" element={<SmsStock />} />
            <Route path="/history" element={<TaskHistory />} />
            <Route path="/proxies" element={<Proxies />} />
            <Route path="/settings" element={<Settings />} />
          </Routes>
          </Suspense>
          </div>
        </Content>
      </Layout>
      </AntdApp>
    </ConfigProvider>
  )
}

export default function App() {
  return (
    <BrowserRouter>
      <Suspense fallback={<div style={{ padding: 80, textAlign: 'center' }}><Spin size="large" /></div>}>
        <Routes>
          <Route path="/login" element={<Login />} />
          <Route path="/*" element={<ProtectedLayout />} />
        </Routes>
      </Suspense>
    </BrowserRouter>
  )
}

import { useCallback, useState, type ReactNode } from 'react'
import { useNavigate } from 'react-router-dom'
import { Button, Space, Tag, Typography } from 'antd'
import { ArrowRightOutlined, PlusOutlined, ReloadOutlined } from '@ant-design/icons'
import { AdminPageHeader } from '@/components/admin/AdminPage'
import { getMailImportSnapshot, type MailImportSnapshot } from '@/api/mailImports'
import { usePollingRequest } from '@/hooks/usePollingRequest'
import { getPlatformColor, getPlatformLabel } from '@/lib/platforms'
import { apiFetch } from '@/lib/utils'

const { Text } = Typography

type Counter = number | null | undefined

interface AccountSummary {
  total?: number
  chatgpt_total?: number
  healthy?: number
  expired_or_invalid?: number
  today_new?: number
  last_7d_new?: number
  rt_ready?: number
  rt_recovery_pending?: number
  sms_verified?: number
  sms_unverified?: number
  two_factor?: { bound?: number; pending?: number; unbound?: number }
  quality?: Record<string, number>
  plus_status?: Record<string, number>
  cleanup?: {
    deletable?: number
    recoverable?: number
    review?: number
    unknown?: number
    by_state?: Record<string, number>
  }
  by_platform?: Record<string, number> | null
  by_status?: Record<string, number> | null
}

interface TaskSummary {
  id: string
  platform: string
  source: string
  kind?: string
  status: string
  total?: number | null
  progress?: string | null
  registered?: number | null
  success?: number | null
  skipped?: number | null
  error_count?: number | null
  created_at?: number | string | null
  updated_at?: number | string | null
}

interface TaskDailyStat {
  date: string
  task_count: number
  success: number
  skipped: number
  errors: number
  registered: number
}

interface TaskSummaryMetrics {
  active_count?: number
  task_count_7d?: number
  success_7d?: number
  skipped_7d?: number
  errors_7d?: number
  registered_7d?: number
  processed_7d?: number
  success_rate_7d?: number | null
  daily_7d?: TaskDailyStat[]
  active_items?: TaskSummary[]
  recent_items?: TaskSummary[]
  recent_failures?: TaskSummary[]
}

interface TeamCapacity {
  status?: string
  total_seats?: number | null
  used_seats?: number | null
  available_seats?: number | null
  invitable_seats?: number | null
  pending_invites?: number | null
  is_full?: boolean | null
}

interface TeamWorkspaceSummary {
  workspace_id?: string
  workspace_name?: string
  plan?: string
  plan_type?: string
  owner_email?: string
  member_count?: number
  pending_count?: number
  checked_at?: string
  capacity?: TeamCapacity | null
}

interface TeamSummary {
  workspace_count?: number
  synced_workspace_count?: number
  unsynced_workspace_count?: number
  unknown_capacity_workspace_count?: number
  full_workspace_count?: number
  member_count?: number
  pending_invites?: number
  pending_seat_reservations?: number
  total_seats?: number | null
  used_seats?: number | null
  available_seats?: number | null
  invitable_seats?: number | null
  workspaces?: TeamWorkspaceSummary[]
}

interface DashboardOverview {
  generated_at?: string
  timezone?: string
  accounts?: AccountSummary | null
  tasks?: TaskSummaryMetrics | null
  team?: TeamSummary | null
}

interface MaintenanceStatus {
  enabled?: boolean | null
  active?: TaskSummary | null
  tasks?: TaskSummary[]
}

interface WebPoolStatus extends MaintenanceStatus {
  snapshot?: {
    total_accounts?: number | null
    normal_accounts?: number | null
    available_accounts?: number | null
    remaining_quota?: number | null
    known_remaining_quota?: number | null
    quota_known?: boolean | null
    unknown_quota_accounts?: number | null
    unlimited_accounts?: number | null
    limited_accounts?: number | null
    abnormal_accounts?: number | null
    disabled_accounts?: number | null
    checked_at?: number | string | null
  } | null
  pending_uploads?: number | null
  realtime?: { status?: string | null; secret_configured?: boolean | null } | null
}

interface SmsStockStatus extends MaintenanceStatus {
  inventory?: {
    verified_accounts?: number | null
    pending_accounts?: number | null
    ready_candidates?: number | null
    missing_accounts?: number | null
    daily_attempts_used?: number | null
    daily_attempts_remaining?: number | null
  } | null
}

interface InspectionStatus extends MaintenanceStatus {
  last_task?: TaskSummary | null
}

interface DashboardData {
  overview: DashboardOverview | null
  webPool: WebPoolStatus | null
  smsStock: SmsStockStatus | null
  inspection: InspectionStatus | null
  mailPool: MailImportSnapshot | null
}

interface StatusSegment {
  key: string
  label: string
  count: number
  color: string
}

interface ActionItem {
  severity: 'danger' | 'warning' | 'info'
  title: string
  detail: string
  to?: string
}

const EMPTY_DATA: DashboardData = {
  overview: null,
  webPool: null,
  smsStock: null,
  inspection: null,
  mailPool: null,
}

const TASK_SOURCES: Record<string, string> = {
  manual: '手动注册',
  api: 'API 注册',
  schedule: '定时注册',
  backfill_rt: '补 RT',
  bind_2fa: '绑定 2FA',
  rotate_2fa: '换绑 2FA',
  chatgpt_login: '登录获取凭证',
  payment: '支付',
  inspection: 'Codex／RT 巡检',
  sms_stock: '接码自动补库',
  sms_stock_register: '补库注册子任务',
  chatgpt_web_pool: 'Web 池巡检',
  chatgpt_web_pool_register: 'Web 池邮箱注册子任务',
}

const TASK_STATUS_LABELS: Record<string, string> = {
  pending: '等待中',
  running: '运行中',
  done: '已完成',
  failed: '失败',
  stopped: '已停止',
}

const TASK_STATUS_TONES: Record<string, string> = {
  pending: 'accent',
  running: 'running',
  done: 'ok',
  failed: 'danger',
  stopped: 'muted',
}

const PLATFORM_COLORS = [
  'var(--accent)',
  'var(--success)',
  'var(--warning)',
  'var(--danger)',
  'var(--text-muted)',
]

function validCount(value: Counter): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null
}

function countText(value: Counter, fallback = '—'): string {
  const count = validCount(value)
  return count === null ? fallback : count.toLocaleString('zh-CN')
}

function percentValue(value: Counter, total: Counter): number | null {
  const part = validCount(value)
  const whole = validCount(total)
  if (part === null || whole === null || whole <= 0) return null
  return Math.max(0, Math.min(100, part / whole * 100))
}

function percentText(value: Counter, total: Counter): string {
  const percent = percentValue(value, total)
  if (percent === null) return '—'
  return `${percent.toFixed(Number.isInteger(percent) ? 0 : 1)}%`
}

function clampPercent(value: number | null): number {
  if (value === null || !Number.isFinite(value)) return 0
  return Math.max(0, Math.min(100, value))
}

function formatTime(value: number | string | null | undefined): string {
  if (value === null || value === undefined || value === '') return '时间未知'
  const numeric = typeof value === 'string' ? Number(value) : value
  const date = Number.isFinite(numeric)
    ? new Date(numeric > 1_000_000_000_000 ? numeric : numeric * 1000)
    : new Date(value)
  if (Number.isNaN(date.getTime())) return '时间未知'
  return date.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
}

function formatClock(date: Date | null): string {
  if (!date) return '等待同步'
  return date.toLocaleTimeString('zh-CN', {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  })
}

function taskSource(task: TaskSummary): string {
  const kind = task.kind || ''
  return TASK_SOURCES[kind] || TASK_SOURCES[task.source] || kind || task.source || '后台任务'
}

function taskStatusMeta(status: string | undefined): { label: string; tone: string } {
  const key = String(status || '')
  return {
    label: TASK_STATUS_LABELS[key] || key || '未知',
    tone: TASK_STATUS_TONES[key] || 'muted',
  }
}

function taskHasErrors(task: TaskSummary | null | undefined): boolean {
  return task?.status === 'failed' || (validCount(task?.error_count) ?? 0) > 0
}

function latestTask(status: MaintenanceStatus | null | undefined): TaskSummary | null {
  if (!status) return null
  return status.active || status.tasks?.[0] || null
}

function statusSegments(accounts: AccountSummary | null): StatusSegment[] {
  const statuses = accounts?.by_status ?? {}
  const countFor = (keys: string[]) => keys.reduce((sum, key) => sum + (validCount(statuses[key]) ?? 0), 0)
  const known = new Set(['subscribed', 'trial', 'registered', 'expired', 'invalid', 'deleted', 'banned'])
  const other = Object.entries(statuses).reduce(
    (sum, [key, value]) => known.has(key) ? sum : sum + (validCount(value) ?? 0),
    0,
  )
  const segments: StatusSegment[] = [
    { key: 'subscribed', label: '已订阅', count: countFor(['subscribed']), color: 'var(--success)' },
    { key: 'trial', label: '试用中', count: countFor(['trial']), color: 'var(--accent)' },
    { key: 'registered', label: '已注册', count: countFor(['registered']), color: 'var(--text-muted)' },
    { key: 'expired', label: '已过期', count: countFor(['expired']), color: 'var(--warning)' },
    {
      key: 'abnormal',
      label: '失效／删除／封禁',
      count: countFor(['invalid', 'deleted', 'banned']),
      color: 'var(--danger)',
    },
  ]
  if (other > 0) {
    segments.push({ key: 'other', label: '其他状态', count: other, color: 'var(--border-strong)' })
  }
  return segments
}

function buildActionItems(data: DashboardData, settled: boolean): ActionItem[] {
  if (!settled) return []

  const items: ActionItem[] = []
  const { overview, webPool, smsStock, inspection, mailPool } = data
  const accounts = overview?.accounts
  const tasks = overview?.tasks
  const team = overview?.team

  if (!overview) {
    items.push({
      severity: 'danger',
      title: '账号与任务汇总未同步',
      detail: '聚合概览读取失败，请刷新或检查后端接口。',
    })
  } else {
    const expired = validCount(accounts?.expired_or_invalid) ?? 0
    if (expired > 0) {
      items.push({
        severity: 'danger',
        title: `失效或异常账号 ${expired.toLocaleString('zh-CN')} 个`,
        detail: '建议确认账号状态，判断补 RT 或清理。',
        to: '/accounts',
      })
    }
    const recovery = validCount(accounts?.rt_recovery_pending) ?? 0
    if (recovery > 0) {
      items.push({
        severity: 'warning',
        title: `待补 RT 账号 ${recovery.toLocaleString('zh-CN')} 个`,
        detail: '仍有可恢复凭证，可安排补 RT 或巡检。',
        to: '/inspection',
      })
    }
    const cleanup = validCount(accounts?.cleanup?.deletable) ?? 0
    if (cleanup > 0) {
      items.push({
        severity: 'warning',
        title: `具备删除证据的账号 ${cleanup.toLocaleString('zh-CN')} 个`,
        detail: '建议整理前复核，避免误删可恢复账号。',
        to: '/accounts',
      })
    }
    const taskErrors = validCount(tasks?.errors_7d) ?? 0
    if (taskErrors > 0) {
      items.push({
        severity: 'danger',
        title: `近 7 日任务失败项 ${taskErrors.toLocaleString('zh-CN')}`,
        detail: '查看最近任务日志，定位失败来源。',
        to: '/running-tasks',
      })
    }
    const unknownTeam = validCount(team?.unknown_capacity_workspace_count) ?? 0
    if (unknownTeam > 0) {
      items.push({
        severity: 'warning',
        title: `Team 容量未同步 ${unknownTeam.toLocaleString('zh-CN')} 个工作区`,
        detail: '同步后可确认团队人数、席位与是否已满。',
        to: '/team-accounts',
      })
    }
    const fullTeam = validCount(team?.full_workspace_count) ?? 0
    if (fullTeam > 0) {
      items.push({
        severity: 'info',
        title: `Team 已满 ${fullTeam.toLocaleString('zh-CN')} 个工作区`,
        detail: '如需继续邀请，需要释放或扩容席位。',
        to: '/team-accounts',
      })
    }
  }

  if (webPool?.realtime?.status === 'error') {
    items.push({
      severity: 'danger',
      title: 'Web 池实时通知异常',
      detail: '检查 Web 池配置与实时触发状态。',
      to: '/chatgpt-web-pool',
    })
  } else if (webPool?.enabled && webPool.realtime?.secret_configured === false) {
    items.push({
      severity: 'warning',
      title: 'Web 池实时触发未配置',
      detail: '自动补号可能无法被外部事件即时唤醒。',
      to: '/chatgpt-web-pool',
    })
  }
  const webAbnormal = validCount(webPool?.snapshot?.abnormal_accounts) ?? 0
  if (webAbnormal > 0) {
    items.push({
      severity: 'warning',
      title: `Web 池异常账号 ${webAbnormal.toLocaleString('zh-CN')} 个`,
      detail: '查看最近快照，确认账号是否需要重新检查。',
      to: '/chatgpt-web-pool',
    })
  }

  const smsMissing = validCount(smsStock?.inventory?.missing_accounts) ?? 0
  if (smsMissing > 0) {
    items.push({
      severity: 'warning',
      title: `接码 RT 库存还差 ${smsMissing.toLocaleString('zh-CN')} 个`,
      detail: '可安排接码自动补库或补 RT。',
      to: '/sms-stock',
    })
  }
  if (taskHasErrors(latestTask(smsStock))) {
    items.push({
      severity: 'danger',
      title: '接码补库最近任务有失败项',
      detail: '进入接码补库页查看最近任务日志。',
      to: '/sms-stock',
    })
  }
  if (taskHasErrors(inspection?.last_task || latestTask(inspection))) {
    items.push({
      severity: 'warning',
      title: 'Codex／RT 巡检最近有失败项',
      detail: '查看巡检结果并确认失败账号。',
      to: '/inspection',
    })
  }
  const mailFailed = validCount(mailPool?.stats?.failed) ?? 0
  if (mailFailed > 0) {
    items.push({
      severity: 'warning',
      title: `邮箱池失败 ${mailFailed.toLocaleString('zh-CN')} 个`,
      detail: '检查邮箱池失败原因并决定是否隔离。',
      to: '/mail-pool',
    })
  }

  const missingSources = [
    webPool ? '' : 'Web 池',
    smsStock ? '' : '接码库存',
    inspection ? '' : 'Codex／RT 巡检',
    mailPool ? '' : '邮箱池',
  ].filter(Boolean)
  if (missingSources.length > 0) {
    items.push({
      severity: 'warning',
      title: `${missingSources.length} 项服务状态未同步`,
      detail: `${missingSources.join('、')} 本次读取失败，对应数值按未知展示。`,
    })
  }

  const severityRank = { danger: 0, warning: 1, info: 2 }
  items.sort((left, right) => severityRank[left.severity] - severityRank[right.severity])
  return items.slice(0, 5)
}

async function readStatus<T>(path: string, signal: AbortSignal): Promise<T | null> {
  try {
    return await apiFetch(path, { signal }) as T
  } catch {
    // Each source can fail independently; a broken maintenance endpoint must not hide the others.
    return null
  }
}

async function readMailPool(signal: AbortSignal): Promise<MailImportSnapshot | null> {
  try {
    return await getMailImportSnapshot({ type: 'microsoft', previewLimit: 1, signal })
  } catch {
    return null
  }
}

function PanelHeader({ title, subtitle, action }: {
  title: string
  subtitle?: string
  action?: ReactNode
}) {
  return <div className="dash-panel-head">
    <div>
      <h2>{title}</h2>
      {subtitle ? <p>{subtitle}</p> : null}
    </div>
    {action}
  </div>
}

function AssetDonut({ segments, total }: { segments: StatusSegment[]; total: number }) {
  const radius = 48
  const circumference = 2 * Math.PI * radius
  let offset = 0
  const visible = segments.filter(segment => segment.count > 0)

  return <div className="dash-donut-wrap">
    <svg
      className="dash-donut"
      viewBox="0 0 124 124"
      role="img"
      aria-label={`账号状态分布，共 ${total.toLocaleString('zh-CN')} 个`}
    >
      <circle className="dash-donut-track" cx="62" cy="62" r={radius} />
      {visible.map(segment => {
        const fraction = total > 0 ? segment.count / total : 0
        const dash = Math.max(0, fraction * circumference - 2)
        const dashOffset = -offset
        offset += fraction * circumference
        return <circle
          key={segment.key}
          className="dash-donut-segment"
          cx="62"
          cy="62"
          r={radius}
          stroke={segment.color}
          strokeDasharray={`${dash} ${circumference}`}
          strokeDashoffset={dashOffset}
          transform="rotate(-90 62 62)"
        />
      })}
    </svg>
    <div className="dash-donut-center">
      <strong>{total.toLocaleString('zh-CN')}</strong>
      <span>总账号</span>
    </div>
  </div>
}

function CoverageTile({ label, value, suffix, tone = 'default' }: {
  label: string
  value: Counter
  suffix: string
  tone?: 'default' | 'success' | 'danger'
}) {
  return <div className={`dash-coverage-tile dash-coverage-tile--${tone}`}>
    <span>{label}</span>
    <strong>{countText(value)}</strong>
    <small>{suffix}</small>
  </div>
}

function PoolGaugeCard({
  label,
  value,
  suffix,
  percent,
  meta,
  tone = 'muted',
  actionLabel,
  onClick,
}: {
  label: string
  value: string
  suffix: string
  percent: number | null
  meta: string
  tone?: 'success' | 'warning' | 'danger' | 'muted'
  actionLabel: string
  onClick: () => void
}) {
  return <article className="dash-pool-card">
    <div className="dash-pool-head">
      <span className="dash-pool-label">
        <i className={`dash-pool-status-dot dash-pool-status-dot--${tone}`} />
        <span>{label}</span>
      </span>
      <button type="button" className="dash-icon-btn" aria-label={actionLabel} onClick={onClick}>
        <ArrowRightOutlined />
      </button>
    </div>
    <div className="dash-pool-main">
      <strong className="dash-pool-value">{value}</strong>
      <span className="dash-pool-suffix">{suffix}</span>
    </div>
    <div className={`dash-pool-bar ${percent === null ? 'dash-pool-bar--unknown' : `dash-pool-bar--${tone}`}`}>
      {percent !== null ? <span style={{ width: `${clampPercent(percent)}%` }} /> : null}
    </div>
    <div className="dash-pool-meta">{meta}</div>
  </article>
}

function TaskTrendChart({ daily }: { daily: TaskDailyStat[] }) {
  const maxProcessed = Math.max(
    1,
    ...daily.map(item => item.success + item.skipped + item.errors),
  )

  return <div className="dash-trend-wrap">
    <div className="dash-trend-bars" role="img" aria-label="近 7 日任务成功、跳过与失败趋势">
      {daily.map((item, index) => {
        const processed = item.success + item.skipped + item.errors
        const taskCount = item.task_count || 0
        const height = processed > 0
          ? Math.max(6, processed / maxProcessed * 100)
          : taskCount > 0 ? 4 : 0
        const successHeight = processed > 0 ? item.success / processed * 100 : 0
        const skippedHeight = processed > 0 ? item.skipped / processed * 100 : 0
        const errorHeight = processed > 0 ? item.errors / processed * 100 : 0
        const isToday = index === daily.length - 1
        const dayLabel = isToday ? '今日' : item.date.slice(5)
        const tooltip = `${item.date}：任务 ${taskCount} 个，成功 ${item.success}，跳过 ${item.skipped}，失败 ${item.errors}`

        return <div className="dash-trend-column" key={item.date} title={tooltip}>
          <span className="dash-trend-value">{processed || taskCount || ''}</span>
          <div className="dash-trend-track">
            {height > 0 ? <div className="dash-trend-stack" style={{ height: `${height}%` }}>
              {processed === 0
                ? <span className="dash-trend-seg dash-trend-seg--skipped" style={{ height: '100%' }} />
                : <>
                  {errorHeight > 0 ? <span className="dash-trend-seg dash-trend-seg--errors" style={{ height: `${errorHeight}%` }} /> : null}
                  {skippedHeight > 0 ? <span className="dash-trend-seg dash-trend-seg--skipped" style={{ height: `${skippedHeight}%` }} /> : null}
                  {successHeight > 0 ? <span className="dash-trend-seg dash-trend-seg--success" style={{ height: `${successHeight}%` }} /> : null}
                </>}
            </div> : null}
          </div>
          <span className="dash-trend-date">{dayLabel}</span>
        </div>
      })}
    </div>
    <div className="dash-trend-legend">
      <span><i style={{ background: 'var(--success)' }} />成功</span>
      <span><i style={{ background: 'var(--text-muted)' }} />跳过</span>
      <span><i style={{ background: 'var(--danger)' }} />失败</span>
      <span className="dash-trend-legend-note">柱高按处理量，顶部数字为当日处理量</span>
    </div>
  </div>
}

function ServiceHealthRow({
  title,
  status,
  lastTask,
  detail,
  onClick,
}: {
  title: string
  status: MaintenanceStatus | null
  lastTask: TaskSummary | null
  detail: string
  onClick: () => void
}) {
  let tone = 'muted'
  let stateLabel = '未同步'
  if (status) {
    if (status.active) {
      tone = 'running'
      stateLabel = status.active.status === 'pending' ? '等待中' : '运行中'
    } else if (taskHasErrors(lastTask)) {
      tone = 'danger'
      stateLabel = '最近有失败'
    } else if (typeof status.enabled === 'boolean') {
      tone = status.enabled ? 'ok' : 'muted'
      stateLabel = status.enabled ? '自动维护开启' : '自动维护关闭'
    } else {
      stateLabel = '开关未知'
    }
  }

  return <button type="button" className="dash-health-row" onClick={onClick}>
    <i className={`dash-status-dot dash-status-dot--${tone}`} />
    <span className="dash-health-copy">
      <span className="dash-health-title">
        {title}
        <span className={`dash-state-pill dash-state-pill--${tone}`}>{stateLabel}</span>
      </span>
      <span className="dash-health-sub">{detail}</span>
    </span>
    <span className="dash-health-time">{lastTask ? formatTime(lastTask.created_at) : '暂无记录'}</span>
    <ArrowRightOutlined className="dash-row-arrow" />
  </button>
}

function RecentTaskList({ items, onOpen }: { items: TaskSummary[]; onOpen: () => void }) {
  if (items.length === 0) {
    return <div className="dash-empty-state">
      <strong>还没有任务记录</strong>
      <span>创建注册任务或执行一次维护后，这里会显示最近执行情况。</span>
    </div>
  }

  return <div className="dash-task-list">
    {items.map(task => {
      const status = taskStatusMeta(task.status)
      const registered = validCount(task.registered)
      const total = validCount(task.total)
      const percent = registered !== null && total !== null && total > 0
        ? Math.min(100, registered / total * 100)
        : task.status === 'done' ? 100 : null
      return <button type="button" className="dash-task-row" key={task.id} onClick={onOpen}>
        <span className="dash-task-content">
          <i className={`dash-status-dot dash-status-dot--${status.tone}`} />
          <span className="dash-task-main">
            <strong>{taskSource(task)}</strong>
            <span>{task.progress || `#${task.id.slice(-8)}`}</span>
          </span>
          <Tag color={getPlatformColor(task.platform)}>{getPlatformLabel(task.platform)}</Tag>
          <span className="dash-task-counts">
            成功 {countText(task.success)} · 跳过 {countText(task.skipped)} · 失败 {countText(task.error_count)}
          </span>
          <span className="dash-task-time">{formatTime(task.created_at)}</span>
          <ArrowRightOutlined className="dash-row-arrow" />
        </span>
        {percent !== null ? <span className="dash-task-progress">
          <span style={{ width: `${Math.max(0, Math.min(100, percent))}%` }} />
        </span> : null}
      </button>
    })}
  </div>
}

function TeamWorkspaceList({ items, onOpen }: { items: TeamWorkspaceSummary[]; onOpen: () => void }) {
  if (items.length === 0) {
    return <div className="dash-empty-state">
      <strong>尚未识别到 Team 工作区</strong>
      <span>先绑定 Team 所有者账号并同步，即可查看成员、席位占用和满员状态。</span>
    </div>
  }

  return <div className="dash-team-list">
    {items.map(workspace => {
      const capacity = workspace.capacity || {}
      const known = capacity.status === 'known'
      const totalSeats = validCount(capacity.total_seats)
      const usedSeats = validCount(capacity.used_seats)
      const invitable = validCount(capacity.invitable_seats)
      const percent = known ? percentValue(usedSeats, totalSeats) : null
      const name = workspace.workspace_name || `工作区 ${workspace.workspace_id?.slice(-8) || '未知'}`
      const serverType = workspace.plan_type || workspace.plan || 'Team'

      return <button type="button" className="dash-team-row" key={workspace.workspace_id || name} onClick={onOpen}>
        <span className="dash-team-row-head">
          <span className="dash-team-name">
            <strong>{name}</strong>
            <Tag>{serverType}</Tag>
          </span>
          {known
            ? capacity.is_full
              ? <span className="dash-state-pill dash-state-pill--warning">已满</span>
              : <span className="dash-state-pill dash-state-pill--ok">{countText(invitable)} 可邀请</span>
            : <span className="dash-state-pill dash-state-pill--muted">容量未同步</span>}
        </span>
        <span className="dash-team-meta">
          <span>{workspace.owner_email || '所有者未记录'}</span>
          <span>{countText(workspace.member_count)} 名成员</span>
          <span>{countText(workspace.pending_count)} 条待邀请</span>
        </span>
        {known
          ? <span className="dash-team-capacity">
            <span className="dash-team-bar">
              <span style={{ width: `${clampPercent(percent)}%` }} />
            </span>
            <span className="dash-team-seat-text">{countText(usedSeats)} / {countText(totalSeats)} 席位</span>
          </span>
          : <span className="dash-team-seat-text">进入工作区同步后显示人数与席位</span>}
      </button>
    })}
  </div>
}

function ActionQueue({ items, onNavigate, settled }: {
  items: ActionItem[]
  onNavigate: (path: string) => void
  settled: boolean
}) {
  if (!settled) return null
  if (items.length === 0) {
    return <div className="dash-all-clear">
      <strong>当前没有需要立即处理的异常</strong>
      <span>账号状态、任务与资源容量均未发现明确告警。</span>
    </div>
  }

  return <div className="dash-action-list">
    {items.map(item => <button
      type="button"
      className="dash-action-item"
      key={`${item.severity}-${item.title}`}
      onClick={() => item.to && onNavigate(item.to)}
      disabled={!item.to}
    >
      <i className={`dash-action-dot dash-action-dot--${item.severity}`} />
      <span className="dash-action-copy">
        <strong>{item.title}</strong>
        <span>{item.detail}</span>
      </span>
      {item.to ? <ArrowRightOutlined /> : null}
    </button>)}
  </div>
}

function DashboardSkeleton() {
  return <div className="dash-skeleton-grid" aria-label="正在同步运营数据">
    <div className="dash-skeleton-card dash-skeleton-card--hero">
      <span className="dash-skeleton-line dash-skeleton-line--short" />
      <span className="dash-skeleton-line dash-skeleton-line--number" />
      <span className="dash-skeleton-line" />
      <span className="dash-skeleton-line" />
    </div>
    {[1, 2, 3, 4].map(item => <div className="dash-skeleton-card" key={item}>
      <span className="dash-skeleton-line dash-skeleton-line--short" />
      <span className="dash-skeleton-line dash-skeleton-line--number" />
      <span className="dash-skeleton-line" />
    </div>)}
    <div className="dash-skeleton-card dash-skeleton-card--wide">
      <span className="dash-skeleton-line dash-skeleton-line--short" />
      <span className="dash-skeleton-line" />
      <span className="dash-skeleton-line" />
      <span className="dash-skeleton-line" />
    </div>
    <div className="dash-skeleton-card">
      <span className="dash-skeleton-line dash-skeleton-line--short" />
      <span className="dash-skeleton-line" />
      <span className="dash-skeleton-line" />
    </div>
  </div>
}

export default function Dashboard() {
  const navigate = useNavigate()
  const [data, setData] = useState<DashboardData>(EMPTY_DATA)
  const [settled, setSettled] = useState(false)
  const [lastSyncedAt, setLastSyncedAt] = useState<Date | null>(null)

  const requestDashboard = useCallback(async (signal: AbortSignal): Promise<DashboardData> => {
    const [overview, webPool, smsStock, inspection, mailPool] = await Promise.all([
      readStatus<DashboardOverview>('/dashboard/overview', signal),
      readStatus<WebPoolStatus>('/chatgpt-web-pool/status', signal),
      readStatus<SmsStockStatus>('/sms-stock/status', signal),
      readStatus<InspectionStatus>('/inspection/status', signal),
      readMailPool(signal),
    ])
    return { overview, webPool, smsStock, inspection, mailPool }
  }, [])

  const { loading, refresh } = usePollingRequest({
    request: requestDashboard,
    intervalMs: 30_000,
    onSuccess: result => {
      setData(result)
      setSettled(true)
      if (Object.values(result).some(Boolean)) setLastSyncedAt(new Date())
    },
    onError: () => {
      setData(EMPTY_DATA)
      setSettled(true)
    },
  })

  const { overview, webPool, smsStock, inspection, mailPool } = data
  const accounts = overview?.accounts || null
  const tasks = overview?.tasks || null
  const team = overview?.team || null
  const totalAccounts = validCount(accounts?.total) ?? 0
  const chatgptTotal = validCount(accounts?.chatgpt_total)
  const segments = statusSegments(accounts)
  const visibleSegments = totalAccounts > 0
    ? segments.filter(segment => segment.count > 0)
    : []

  const platformEntries = Object.entries(accounts?.by_platform || {})
    .map(([platform, value]) => ({ platform, count: validCount(value) ?? 0 }))
    .filter(entry => entry.count > 0)
    .sort((left, right) => right.count - left.count)

  const mailStats = mailPool?.stats || null
  const mailAvailable = validCount(mailStats?.available)
  const mailTotal = validCount(mailStats?.total)
  const mailPercent = percentValue(mailAvailable, mailTotal)
  const mailFailed = validCount(mailStats?.failed) ?? 0

  const webSnapshot = webPool?.snapshot || null
  const webAvailable = validCount(webSnapshot?.available_accounts)
  const webTotal = validCount(webSnapshot?.total_accounts)
  const webPercent = percentValue(webAvailable, webTotal)
  const webPending = validCount(webPool?.pending_uploads)
  const webQuotaKnown = webSnapshot?.quota_known
  const webRemainingQuota = webQuotaKnown === false
    ? validCount(webSnapshot?.known_remaining_quota)
    : validCount(webSnapshot?.remaining_quota)
  const webQuotaText = webRemainingQuota === null
    ? '未知'
    : webQuotaKnown === false ? `已知 ${countText(webRemainingQuota)}` : countText(webRemainingQuota)
  const webAbnormal = validCount(webSnapshot?.abnormal_accounts) ?? 0

  const smsInventory = smsStock?.inventory || null
  const smsReady = validCount(smsInventory?.verified_accounts)
  const smsMissing = validCount(smsInventory?.missing_accounts)
  const smsTarget = smsReady !== null && smsMissing !== null ? smsReady + smsMissing : null
  const smsPercent = percentValue(smsReady, smsTarget)
  const smsPending = validCount(smsInventory?.pending_accounts)
  const smsCandidates = validCount(smsInventory?.ready_candidates)

  const teamWorkspaceCount = validCount(team?.workspace_count)
  const teamTotalSeats = validCount(team?.total_seats)
  const teamInvitable = validCount(team?.invitable_seats)
  const teamFull = validCount(team?.full_workspace_count) ?? 0
  const teamUnknown = validCount(team?.unknown_capacity_workspace_count) ?? 0
  const teamPercent = percentValue(teamInvitable, teamTotalSeats)
  const teamKnown = team !== null && teamTotalSeats !== null && teamInvitable !== null

  const daily7d = tasks?.daily_7d || []
  const taskSuccessRate = validCount(tasks?.success_rate_7d)
  const taskErrorCount = validCount(tasks?.errors_7d)
  const actions = buildActionItems(data, settled)

  const webLastTask = latestTask(webPool)
  const smsLastTask = latestTask(smsStock)
  const inspectionLastTask = inspection?.active || inspection?.last_task || inspection?.tasks?.[0] || null

  const serviceRows = [
    {
      key: 'web',
      title: 'Web 池巡检',
      status: webPool,
      lastTask: webLastTask,
      detail: webPool
        ? `可用 ${countText(webAvailable)} / ${countText(webTotal)} · 待上传 ${countText(webPending)}`
        : '状态本次未同步',
      to: '/chatgpt-web-pool',
    },
    {
      key: 'sms',
      title: '接码自动补库',
      status: smsStock,
      lastTask: smsLastTask,
      detail: smsStock
        ? `RT 库存 ${countText(smsReady)} · 目标缺口 ${countText(smsMissing)}`
        : '状态本次未同步',
      to: '/sms-stock',
    },
    {
      key: 'inspection',
      title: 'Codex／RT 巡检',
      status: inspection,
      lastTask: inspectionLastTask,
      detail: inspectionLastTask
        ? `${taskSource(inspectionLastTask)} · ${taskStatusMeta(inspectionLastTask.status).label} · 失败 ${countText(inspectionLastTask.error_count)}`
        : '暂无巡检记录',
      to: '/inspection',
    },
  ]

  const poolCards = [
    {
      label: '邮箱池可用',
      value: mailPool ? countText(mailAvailable) : '—',
      suffix: mailStats ? `/ ${countText(mailTotal)}` : mailPool ? '个' : '未同步',
      percent: mailPercent,
      meta: mailStats
        ? `使用中 ${countText(mailStats.in_use)} · 失败 ${countText(mailStats.failed)} · 禁用 ${countText(mailStats.disabled)}`
        : mailPool?.error || '微软邮箱池快照暂不可用',
      tone: mailStats ? (mailFailed > 0 ? 'danger' : 'success') : 'muted',
      actionLabel: '进入邮箱池',
      to: '/mail-pool',
    },
    {
      label: 'Web 池可用',
      value: webSnapshot ? countText(webAvailable) : '—',
      suffix: webSnapshot ? `/ ${countText(webTotal)}` : '未同步',
      percent: webPercent,
      meta: webSnapshot
        ? `待上传 ${countText(webPending)} · 剩余额度 ${webQuotaText}`
        : '暂无 Web 池快照',
      tone: webAbnormal > 0 || webPool?.realtime?.status === 'error'
        ? 'danger'
        : webSnapshot ? 'success' : 'muted',
      actionLabel: '进入 Web 池巡检',
      to: '/chatgpt-web-pool',
    },
    {
      label: '接码 RT 就绪库存',
      value: smsInventory ? countText(smsReady) : '—',
      suffix: smsTarget !== null ? `/ ${countText(smsTarget)}` : '未同步',
      percent: smsPercent,
      meta: smsInventory
        ? `待处理 ${countText(smsPending)} · 候选 ${countText(smsCandidates)} · 缺口 ${countText(smsMissing)}`
        : '接码库存状态未同步',
      tone: smsInventory ? ((smsMissing ?? 0) > 0 ? 'warning' : 'success') : 'muted',
      actionLabel: '进入接码自动补库',
      to: '/sms-stock',
    },
    {
      label: 'Team 可邀请席位',
      value: teamKnown ? countText(teamInvitable) : teamWorkspaceCount === 0 ? '0' : '—',
      suffix: teamKnown ? `/ ${countText(teamTotalSeats)}` : teamWorkspaceCount === 0 ? '个工作区' : '容量未同步',
      percent: teamKnown ? teamPercent : teamWorkspaceCount === 0 ? 0 : null,
      meta: team
        ? teamWorkspaceCount === 0
          ? '尚未绑定 Team 工作区'
          : `${countText(teamWorkspaceCount)} 个工作区 · ${countText(teamFull)} 个已满${teamUnknown > 0 ? ` · ${countText(teamUnknown)} 个待同步` : ''} · 待邀请 ${countText(team.pending_invites)}`
        : 'Team 汇总未同步',
      tone: !team ? 'muted' : teamUnknown > 0 || teamFull > 0 ? 'warning' : 'success',
      actionLabel: '进入 Team 管理',
      to: '/team-accounts',
    },
  ] as const

  return <div className="admin-page dashboard-page">
    <AdminPageHeader
      title="运营驾驶舱"
      kicker="CONTROL ROOM"
      description={`账号资产、Team 席位、任务趋势与服务健康 · ${loading && settled ? '正在同步' : `最后同步 ${formatClock(lastSyncedAt)}`}`}
      extra={<Space wrap>
        <span className="dash-sync-meta">30 秒自动刷新</span>
        <Button type="primary" icon={<PlusOutlined />} onClick={() => navigate('/register')}>新建注册任务</Button>
        <Button icon={<ReloadOutlined />} loading={loading} onClick={() => void refresh()}>刷新</Button>
      </Space>}
    />

    {settled && !overview ? <div className="dash-banner" role="status">
      账号、任务与 Team 汇总本次未同步，下方资源池与服务状态仍可独立查看。
    </div> : null}

    {!settled && loading ? <DashboardSkeleton /> : <>
      <div className="dash-grid">
        <section className="dash-panel dash-hero dash-col-8">
          <PanelHeader
            title="账号资产健康"
            subtitle="全平台账号状态与 ChatGPT 凭证覆盖率"
            action={<div className="dash-hero-delta">
              <span>今日新增 <strong>{countText(accounts?.today_new)}</strong></span>
              <span>近 7 日新增 <strong>{countText(accounts?.last_7d_new)}</strong></span>
              <button type="button" className="dash-link-btn" onClick={() => navigate('/accounts')}>
                账号明细 <ArrowRightOutlined />
              </button>
            </div>}
          />

          {!accounts
            ? <div className="dash-empty-state">
              <strong>账号汇总未同步</strong>
              <span>无法计算状态分布与 RT、2FA、接码覆盖率，请稍后刷新。</span>
            </div>
            : <>
              <div className="dash-hero-body">
                <AssetDonut segments={segments} total={totalAccounts} />
                <div className="dash-hero-side">
                  <div className="dash-status-legend">
                    {visibleSegments.length > 0
                      ? visibleSegments.map(segment => <div className="dash-legend-item" key={segment.key}>
                        <i className="dash-legend-dot" style={{ background: segment.color }} />
                        <span className="dash-legend-text">
                          <span>{segment.label}</span>
                          <span className="dash-legend-count">
                            <strong>{segment.count.toLocaleString('zh-CN')}</strong>
                            <small>{percentText(segment.count, totalAccounts)}</small>
                          </span>
                        </span>
                      </div>)
                      : <span className="dash-muted">暂无账号记录</span>}
                  </div>

                  <div className="dash-coverage-grid">
                    <CoverageTile
                      label="RT 就绪"
                      value={accounts.rt_ready}
                      suffix={chatgptTotal === null ? '未同步' : `/ ${countText(chatgptTotal)}`}
                      tone="success"
                    />
                    <CoverageTile
                      label="已接码"
                      value={accounts.sms_verified}
                      suffix={chatgptTotal === null ? '未同步' : `/ ${countText(chatgptTotal)}`}
                    />
                    <CoverageTile
                      label="2FA 已绑定"
                      value={accounts.two_factor?.bound}
                      suffix={chatgptTotal === null ? '未同步' : `/ ${countText(chatgptTotal)}`}
                    />
                    <CoverageTile
                      label="可清理账号"
                      value={accounts.cleanup?.deletable}
                      suffix={(validCount(accounts.cleanup?.deletable) ?? 0) > 0 ? '需复核后处理' : '暂无待清理'}
                      tone={(validCount(accounts.cleanup?.deletable) ?? 0) > 0 ? 'danger' : 'default'}
                    />
                  </div>
                </div>
              </div>

              <div className="dash-platform-strip">
                <div className="dash-strip-title">
                  <span>平台结构</span>
                  <span>总计 <strong>{countText(accounts.total)}</strong> 个账号</span>
                </div>
                {platformEntries.length > 0
                  ? <>
                    <div className="dash-stack-bar" aria-hidden="true">
                      {platformEntries.map((entry, index) => <span
                        key={entry.platform}
                        style={{
                          width: `${totalAccounts > 0 ? entry.count / totalAccounts * 100 : 0}%`,
                          background: PLATFORM_COLORS[index % PLATFORM_COLORS.length],
                        }}
                      />)}
                    </div>
                    <div className="dash-platform-legend">
                      {platformEntries.map(entry => <span className="dash-platform-legend-item" key={entry.platform}>
                        <Tag color={getPlatformColor(entry.platform)}>{getPlatformLabel(entry.platform)}</Tag>
                        <strong>{countText(entry.count)}</strong>
                        <span>{percentText(entry.count, totalAccounts)}</span>
                      </span>)}
                    </div>
                  </> : <span className="dash-muted">暂无平台分布</span>}
              </div>
            </>}
        </section>

        <section className="dash-panel dash-action-card dash-col-4">
          <PanelHeader
            title="需要处理"
            subtitle="按严重程度汇总真实异常与同步缺口"
          />
          <ActionQueue items={actions} settled={settled} onNavigate={navigate} />
        </section>
      </div>

      <div className="dash-pool-grid">
        {poolCards.map(card => <PoolGaugeCard
          key={card.label}
          label={card.label}
          value={card.value}
          suffix={card.suffix}
          percent={card.percent}
          meta={card.meta}
          tone={card.tone}
          actionLabel={card.actionLabel}
          onClick={() => navigate(card.to)}
        />)}
      </div>

      <div className="dash-grid">
        <section className="dash-panel dash-task-panel dash-col-8">
          <PanelHeader
            title="近 7 日任务脉搏"
            subtitle={`${overview?.timezone || 'Asia/Shanghai'} 时区 · 成功 ÷ 已处理量`}
            action={<button type="button" className="dash-link-btn" onClick={() => navigate('/running-tasks')}>
              全部任务 <ArrowRightOutlined />
            </button>}
          />

          {!tasks
            ? <div className="dash-empty-state">
              <strong>任务汇总未同步</strong>
              <span>当前无法读取近 7 日任务趋势与活动任务。</span>
            </div>
            : <>
              <div className="dash-task-stats">
                <div className="dash-task-stat">
                  <span>近 7 日任务</span>
                  <strong>{countText(tasks.task_count_7d)}</strong>
                </div>
                <div className="dash-task-stat dash-task-stat--success">
                  <span>处理成功率</span>
                  <strong>{taskSuccessRate === null ? '—' : `${taskSuccessRate.toFixed(1)}%`}</strong>
                </div>
                <div className={`dash-task-stat ${(taskErrorCount ?? 0) > 0 ? 'dash-task-stat--danger' : ''}`}>
                  <span>失败项</span>
                  <strong>{countText(taskErrorCount)}</strong>
                </div>
                <div className="dash-task-stat">
                  <span>当前活动</span>
                  <strong>{countText(tasks.active_count)}</strong>
                </div>
              </div>

              {daily7d.length > 0
                ? <TaskTrendChart daily={daily7d} />
                : <div className="dash-empty-state"><span>暂无近 7 日趋势数据</span></div>}

              <div className="dash-active-strip">
                <span>当前活动</span>
                {(tasks.active_items || []).length > 0
                  ? <>
                    {(tasks.active_items || []).slice(0, 2).map(task => {
                      const status = taskStatusMeta(task.status)
                      return <span className="dash-active-chip" key={task.id}>
                        <i className={`dash-status-dot dash-status-dot--${status.tone}`} />
                        <strong>{taskSource(task)}</strong>
                        <span>{countText(task.registered)} / {countText(task.total)}</span>
                      </span>
                    })}
                    {(tasks.active_count || 0) > 2
                      ? <span className="dash-active-chip">另有 {(tasks.active_count || 0) - 2} 个</span>
                      : null}
                  </>
                  : <span className="dash-active-idle">当前空闲</span>}
              </div>
            </>}
        </section>

        <section className="dash-panel dash-col-4">
          <PanelHeader
            title="服务健康"
            subtitle="自动维护开关与最近一次执行结果"
          />
          <div className="dash-health-list">
            {serviceRows.map(row => <ServiceHealthRow
              key={row.key}
              title={row.title}
              status={row.status}
              lastTask={row.lastTask}
              detail={row.detail}
              onClick={() => navigate(row.to)}
            />)}
          </div>
        </section>
      </div>

      <div className="dash-grid">
        <section className="dash-panel dash-col-7">
          <PanelHeader
            title="最近任务"
            subtitle="运行中、已完成与失败任务的最新记录"
            action={<button type="button" className="dash-link-btn" onClick={() => navigate('/history')}>
              任务历史 <ArrowRightOutlined />
            </button>}
          />
          <RecentTaskList items={tasks?.recent_items || []} onOpen={() => navigate('/running-tasks')} />
        </section>

        <section className="dash-panel dash-col-5">
          <PanelHeader
            title="Team 工作区"
            subtitle={team
              ? `${countText(team.synced_workspace_count)} / ${countText(team.workspace_count)} 个工作区已同步容量`
              : '成员数、席位占用和满员状态'}
            action={<button type="button" className="dash-link-btn" onClick={() => navigate('/team-accounts')}>
              管理工作区 <ArrowRightOutlined />
            </button>}
          />
          {!team
            ? <div className="dash-empty-state">
              <strong>Team 汇总未同步</strong>
              <span>无法确认当前工作区数量与席位容量，请稍后刷新。</span>
            </div>
            : <TeamWorkspaceList items={team.workspaces || []} onOpen={() => navigate('/team-accounts')} />}
        </section>
      </div>

      <Text type="secondary" style={{ fontSize: 11 }}>
        容量、成功率与异常均依据真实接口数据计算。未同步字段显示为“—／未同步”，不会按 0 计入。
      </Text>
    </>}
  </div>
}

import { useEffect, useState, useCallback, useRef, useMemo } from 'react'
import { useParams } from 'react-router-dom'
import {
  Table,
  Card,
  Button,
  Checkbox,
  Input,
  InputNumber,
  Select,
  Tag,
  Space,
  Modal,
  Form,
  message,
  Popconfirm,
  Dropdown,
  Typography,
  Alert,
  Switch,
  theme,
} from 'antd'
import type { MenuProps } from 'antd'
import {
  ReloadOutlined,
  CopyOutlined,
  LinkOutlined,
  PlusOutlined,
  DownloadOutlined,
  UploadOutlined,
  MoreOutlined,
  DeleteOutlined,
  SyncOutlined,
  KeyOutlined,
  FilterOutlined,
  SafetyCertificateOutlined,
  TeamOutlined,
  ExperimentOutlined,
  CheckCircleOutlined,
} from '@ant-design/icons'
import { AccountExportModal } from '@/components/AccountExportModal'
import { AccountFilterBar } from '@/components/AccountFilterBar'
import { ChatGPTBind2faSwitch } from '@/components/ChatGPTBind2faSwitch'
import { ChatGPTRegisterFlowSelect } from '@/components/ChatGPTRegisterFlowSelect'
import { ChatGPTRegistrationModeSwitch } from '@/components/ChatGPTRegistrationModeSwitch'
import { TaskLogPanel } from '@/components/TaskLogPanel'
import { useTableViewport } from '@/hooks/useTableViewport'
import type { TaskKind } from '@/components/TaskLogPanel'
import { PaymentOperationDrawer } from '@/components/payments/PaymentOperationDrawer'
import { usePersistentChatGPTBind2fa } from '@/hooks/usePersistentChatGPTBind2fa'
import { usePersistentChatGPTRegisterFlow } from '@/hooks/usePersistentChatGPTRegisterFlow'
import { usePersistentChatGPTRegistrationMode } from '@/hooks/usePersistentChatGPTRegistrationMode'
import { parseBooleanConfigValue } from '@/lib/configValueParsers'
import { hasInvalidFilterRange, loadAccountFilterState, type AccountFilterState } from '@/lib/accountFilters'
import { buildChatGPTRegistrationRequestAdapter } from '@/lib/chatgptRegistrationRequestAdapter'
import { apiFetch } from '@/lib/utils'
import { normalizeExecutorForPlatform } from '@/lib/platforms'
import {
  DEFAULT_REGISTER_RETRY_TIMES,
  normalizeRegisterRetryTimes,
} from '@/lib/registerRetry'

const { Text } = Typography

const STATUS_COLORS: Record<string, string> = {
  registered: 'default',
  trial: 'success',
  subscribed: 'success',
  expired: 'warning',
  invalid: 'error',
  // 被 OpenAI 删除/停用的号单独一档，用更深的红紫和"已失效"区分开
  deleted: 'volcano',
}

const STATUS_LABELS: Record<string, string> = {
  registered: '已注册',
  trial: '试用中',
  subscribed: '已订阅',
  expired: '已过期',
  invalid: '已失效',
  deleted: '已删除/停用',
}

// 纯前端动作，不发请求，所以不和后端的 action id 抢命名空间
const COPY_TOTP_ACTION_ID = '__copy_totp_secret'

const BATCH_UPLOAD_ACTIONS = [
  { id: 'upload_cpa', label: '上传 CPA' },
  { id: 'upload_sub2api', label: '上传 Sub2API' },
  { id: 'upload_tm', label: '上传 Team Manager' },
  { id: 'upload_codex_proxy', label: '上传 CodexProxy' },
] as const

type BatchUploadActionId = (typeof BATCH_UPLOAD_ACTIONS)[number]['id']

// 这些动作要跑几十秒的协议链（还可能停下来等一封验证码），同步等只能看见一个
// 转圈。改走后台任务，和注册一样用日志弹窗把每一步显示出来。
const TASK_BACKED_ACTIONS: Record<
  string,
  { endpoint: string; kind: TaskKind; body: (accountId: number) => Record<string, unknown> }
> = {
  login: {
    endpoint: '/tasks/chatgpt-login',
    kind: 'chatgpt_login',
    body: (accountId) => ({ account_ids: [accountId], only_missing_login: false, delay_seconds: 0 }),
  },
  backfill_refresh_token: {
    endpoint: '/tasks/backfill-rt',
    kind: 'backfill_rt',
    body: (accountId) => ({ account_ids: [accountId], only_missing_rt: false, delay_seconds: 0 }),
  },
  bind_2fa: {
    endpoint: '/tasks/bind-2fa',
    kind: 'bind_2fa',
    body: (accountId) => ({ account_ids: [accountId], only_missing_2fa: false, delay_seconds: 0 }),
  },
  rotate_2fa: {
    endpoint: '/tasks/bind-2fa',
    kind: 'rotate_2fa',
    body: (accountId) => ({
      account_ids: [accountId],
      replace_existing: true,
      only_missing_2fa: false,
      delay_seconds: 0,
    }),
  },
}

function parseExtraJson(raw: string | undefined) {
  if (!raw) return {}
  try {
    const parsed = JSON.parse(raw)
    return parsed && typeof parsed === 'object' ? parsed : {}
  } catch {
    return {}
  }
}

function normalizeAccount(account: any) {
  const extra = parseExtraJson(account.extra_json)
  const syncStatuses = extra.sync_statuses && typeof extra.sync_statuses === 'object' ? extra.sync_statuses : {}
  const cpaSync = syncStatuses.cpa && typeof syncStatuses.cpa === 'object' ? syncStatuses.cpa : {}
  const sub2apiSync = syncStatuses.sub2api && typeof syncStatuses.sub2api === 'object' ? syncStatuses.sub2api : {}
  const cliproxySync = syncStatuses.cliproxyapi && typeof syncStatuses.cliproxyapi === 'object' ? syncStatuses.cliproxyapi : {}
  const webPoolSync = syncStatuses.chatgpt2api && typeof syncStatuses.chatgpt2api === 'object' ? syncStatuses.chatgpt2api : {}
  const chatgptLocal = extra.chatgpt_local && typeof extra.chatgpt_local === 'object' ? extra.chatgpt_local : {}
  const chatgptTeam = extra.chatgpt_team && typeof extra.chatgpt_team === 'object' ? extra.chatgpt_team : {}
  const plusCheck = extra.plus_check && typeof extra.plus_check === 'object' ? extra.plus_check : {}
  const qualityMark = extra.chatgpt_quality_mark && typeof extra.chatgpt_quality_mark === 'object'
    ? extra.chatgpt_quality_mark
    : {}
  const qualityStatus = ['normal', 'degraded', 'rate_limited', 'both'].includes(String(qualityMark.status || ''))
    ? String(qualityMark.status)
    : ''
  const ccfpCheck = extra.ccfingerprint && typeof extra.ccfingerprint === 'object' ? extra.ccfingerprint : {}
  const cleanupStatus = String(account.cleanup_status || '')
  const cleanupReason = String(account.cleanup_reason || '')
  const totpSecret = String(extra.totp_secret || '')
  const twoFactorBound = extra.chatgpt_2fa?.bound ?? Boolean(totpSecret)
  const twoFactorRotation =
    extra.two_factor_rotation && typeof extra.two_factor_rotation === 'object'
      ? extra.two_factor_rotation
      : {}
  const twoFactorState = twoFactorBound === true
    ? 'bound'
    : totpSecret
      ? 'pending'
      : 'unbound'
  const smsVerification = extra.sms_verification && typeof extra.sms_verification === 'object' ? extra.sms_verification : {}
  return {
    ...account,
    extra,
    cpaSync,
    sub2apiSync,
    cliproxySync,
    chatgptLocal,
    chatgptTeam,
    plusCheck,
    qualityMark,
    qualityStatus,
    ccfpCheck,
    cleanupStatus,
    cleanupReason,
    cleanupDeletable: Boolean(account.cleanup_deletable),
    totpSecret,
    twoFactorBound,
    twoFactorState,
    twoFactorRotation,
    smsVerification,
    webPoolOnly: extra.account_purpose === 'chatgpt_web_pool' || ['1', 'true'].includes(String(extra.chatgpt_web_only).toLowerCase()),
    webPoolSync,
  }

}

function formatSyncTime(value?: string) {
  if (!value) return ''
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

function formatCreatedAt(value?: string) {
  if (!value) return { date: '-', time: '' }
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) {
    return { date: value, time: '' }
  }
  return {
    date: date.toLocaleDateString(),
    time: date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
  }
}

function authStateMeta(state?: string) {
  switch (state) {
    case 'access_token_valid':
      return { color: 'success', label: 'AT有效' }
    case 'account_deactivated':
      return { color: 'error', label: '已失效' }
    case 'access_token_invalidated':
      return { color: 'error', label: 'AT失效' }
    case 'unauthorized':
      return { color: 'error', label: '未授权' }
    case 'missing_access_token':
      return { color: 'default', label: '缺少AT' }
    case 'banned_like':
      return { color: 'error', label: '疑似封禁' }
    case 'probe_failed':
      return { color: 'warning', label: '探测失败' }
    default:
      return { color: 'default', label: '未探测' }
  }
}

function codexStateMeta(state?: string) {
  switch (state) {
    case 'usable':
      return { color: 'success', label: '可用' }
    case 'account_deactivated':
      return { color: 'error', label: '已失效' }
    case 'access_token_invalidated':
      return { color: 'error', label: 'AT失效' }
    case 'unauthorized':
      return { color: 'error', label: '未授权' }
    case 'payment_required':
      return { color: 'warning', label: '需付费/权限' }
    case 'workspace_deactivated':
      return { color: 'warning', label: '工作区已停用' }
    case 'quota_exhausted':
      return { color: 'warning', label: '额度耗尽' }
    case 'skipped_auth_invalid':
      return { color: 'default', label: '未测' }
    case 'probe_failed':
      return { color: 'warning', label: '探测失败' }
    default:
      return { color: 'default', label: '未探测' }
  }
}

type SmsVerification = {
  verified?: unknown
  country?: string
  manual?: boolean
  source?: string
  at?: string
}

type RefreshAttempt = {
  strategy?: string
  ok?: boolean
  http_status?: number
  error_code?: string
}

type AccountProbe = {
  checked_at?: string
  auth?: {
    state?: string
    message?: string
    checked_at?: string
    refresh_attempts?: RefreshAttempt[]
  }
  subscription?: {
    plan?: string
    checked_at?: string
    workspace_plan_type?: string
    workspace_status?: 'active' | 'inactive' | 'not_found' | 'unknown'
    workspace_error_code?: string
  }
  codex?: { state?: string; message?: string; checked_at?: string }
}

type WebPoolSync = {
  needs_resync?: boolean
  ready?: boolean
  imported?: boolean
  quota?: number | null
  checked_at?: string
}

const SMS_VERIFIED_VALUES = new Set(['1', 'true', 'yes', 'y', 'verified'])

function isSmsVerified(verification?: SmsVerification) {
  if (!verification) return false
  if (typeof verification.verified === 'boolean') return verification.verified
  return SMS_VERIFIED_VALUES.has(String(verification.verified ?? '').trim().toLowerCase())
}

function smsVerificationMeta(verification?: SmsVerification) {
  if (isSmsVerified(verification)) {
    const suffix = verification?.manual
      ? ' (手动)'
      : verification?.country
        ? ` (${verification.country})`
        : ''
    const title = verification?.manual
      ? [
        '手动标记为已接码',
        verification.at ? `标记时间：${formatSyncTime(verification.at)}` : '',
      ].filter(Boolean).join('\n')
      : undefined
    return { color: 'success', label: `已接码${suffix}`, title }
  }
  return { color: 'default', label: '无接码记录', title: '可在账号详情或「接码标记」中手动设置' }
}

function refreshAttemptTitle(attempt: RefreshAttempt) {
  const strategy = attempt.strategy === 'oauth' ? 'OAuth' : 'Session'
  const code = typeof attempt.error_code === 'string' && /^[A-Za-z0-9_.:-]{1,80}$/.test(attempt.error_code)
    ? attempt.error_code : ''
  return [
    `${strategy} 刷新${attempt.ok ? '成功' : '失败'}`,
    attempt.http_status ? `HTTP ${attempt.http_status}` : '',
    code,
  ].filter(Boolean).join(' · ')
}

function rtProbeMeta(probe: AccountProbe | undefined, hasRefreshToken: boolean): { color: string; label: string; title?: string } {
  // 只有 OAuth 刷新尝试能直接说明 RT 结果，AT/Codex 探测保留各自的含义。
  const attempts = probe?.auth?.refresh_attempts
  const oauthAttempt = Array.isArray(attempts) ? attempts.findLast((attempt) => attempt?.strategy === 'oauth') : undefined
  if (typeof oauthAttempt?.ok === 'boolean') {
    return {
      color: oauthAttempt.ok ? 'success' : 'warning',
      label: oauthAttempt.ok ? 'RT 刷新成功' : 'RT 刷新失败',
      title: refreshAttemptTitle(oauthAttempt),
    }
  }

  const codexState = probe?.codex?.state
  if (codexState && !['not_checked', 'skipped_auth_invalid', 'unknown'].includes(codexState)) {
    const meta = codexStateMeta(codexState)
    return { ...meta, label: `Codex ${meta.label}` }
  }
  const authState = probe?.auth?.state
  if (authState && authState !== 'unknown') return authStateMeta(authState)
  return { color: 'default', label: hasRefreshToken ? '有 RT · 未检测' : '无 RT · 未检测' }
}

function WebPoolSyncSummary({ sync, compact = false }: { sync: WebPoolSync; compact?: boolean }) {
  const needsResync = sync.needs_resync === true
  const color = needsResync ? 'warning' : sync.ready ? 'success' : sync.imported ? 'warning' : 'default'
  const label = needsResync
    ? '凭证更新待同步'
    : sync.ready ? 'Web 远端已确认可用' : sync.imported ? '已入 Web 池，未确认可用' : 'Web 账号待上传'
  const shortLabel = needsResync
    ? 'Web 待同步'
    : sync.ready ? 'Web 可用' : sync.imported ? 'Web 已入池' : 'Web 待上传'
  const title = [
    label,
    sync.checked_at ? `上次同步：${formatSyncTime(sync.checked_at)}` : '',
    sync.imported ? `上次记录图片额度：${sync.quota ?? '-'}` : '',
    needsResync ? '本地凭证已更新，等待同步后重新确认 Web 可用性。' : '',
  ].filter(Boolean).join('\n')

  if (compact) {
    return <Tag color={color} title={title}>{shortLabel}</Tag>
  }

  return (
    <Space direction="vertical" size={2}>
      <Tag color={color} title={title}>
        {label}
      </Tag>
      {needsResync ? <Text type="secondary" style={{ fontSize: 12 }}>本地凭证已更新，等待同步后重新确认 Web 可用性。</Text> : null}
      {sync.imported ? (
        <Text type="secondary" style={{ fontSize: 12 }}>上次记录图片额度：{sync.quota ?? '-'}（非实时）</Text>
      ) : null}
    </Space>
  )
}

const CLEANUP_DELETABLE_FILTERS = new Set(['deletable', 'openai_deleted', 'mailbox_locked', 'marked'])

const joinFilterValues = (values: string[]) => values.join(',')

const QUALITY_MARK_ACTIONS = [
  { key: 'normal', label: '标记为正常' },
  { key: 'degraded', label: '标记为降智' },
  { key: 'rate_limited', label: '标记为限流' },
  { key: 'both', label: '标记为降智 + 限流' },
  { type: 'divider' as const },
  { key: 'unmarked', label: '清除质量标记' },
]

const SMS_VERIFICATION_ACTIONS = [
  { key: 'verified', label: '标记为已接码' },
  { key: 'unverified', label: '清除接码记录' },
]

const QUALITY_MARK_LABELS: Record<string, string> = {
  normal: '正常',
  degraded: '降智',
  rate_limited: '限流',
  both: '降智 + 限流',
  unmarked: '未标记',
}

function qualityMarkMeta(status?: string) {
  switch (status) {
    case 'normal':
      return { color: 'success', label: '正常' }
    case 'degraded':
      return { color: 'orange', label: '降智' }
    case 'rate_limited':
      return { color: 'volcano', label: '限流' }
    case 'both':
      return { color: 'error', label: '降智+限流' }
    default:
      return { color: 'default', label: '未标记' }
  }
}

function cleanupStatusMeta(status?: string) {
  switch (status) {
    case 'openai_deleted':
      return { color: 'error', label: '可删除 · 已停用' }
    case 'mailbox_locked':
      return { color: 'volcano', label: '可删除 · 无2FA' }
    case 'marked':
      return { color: 'warning', label: '可删除 · 已标记' }
    case 'recoverable':
      return { color: 'success', label: '不可删 · 可恢复' }
    case 'review':
      return { color: 'gold', label: '待确认' }
    default:
      return { color: 'default', label: '未判断' }
  }
}

type TeamSeatCapacity = {
  status: 'known' | 'unavailable'
  total_seats: number | null
  used_seats: number | null
  available_seats: number | null
  pending_invites?: number
  pending_seat_reservations?: number
  invitable_seats?: number | null
  invites_complete?: boolean
  is_full: boolean | null
  plan_type?: string
  active_until?: string
  checked_at?: string
}

type TeamWorkspaceSummary = {
  workspace_id: string
  workspace_name: string
  plan?: string
  plan_type?: string
  role?: string
  owner_account_id: number
  owner_email: string
  member_count: number
  pending_count: number
  capacity: TeamSeatCapacity
  checked_at: string
}

type TeamWorkspaceCandidate = {
  account_id: number
  email: string
  status: string
  plan: string
  sms_verified: boolean
  role: string
  workspace_id: string
  workspace_name: string
  login_sources: string[]
  can_password_login: boolean
  team_hint: boolean
  owner_hint: boolean
}

type TeamWorkspaceOverview = {
  workspaces: TeamWorkspaceSummary[]
  candidates: TeamWorkspaceCandidate[]
}

type TeamWorkspaceSnapshot = {
  owner: {
    account_id: number
    email: string
    role?: string
  }
  workspace: {
    workspace_id: string
    workspace_name?: string
    plan?: string
    plan_type?: string
    role?: string
  }
  checked_at: string
  warnings: string[]
  capacity: TeamSeatCapacity
  members: Array<{
    email: string
    local_account?: { account_id: number } | null
  }>
  invites: Array<{
    email: string
    local_account?: { account_id: number } | null
  }>
  counts: {
    members: number
    pending_invites: number
  }
}

function teamRoleCanInvite(role?: string) {
  const normalized = String(role || '').trim().toLowerCase().replace(/_/g, '-')
  return ['owner', 'admin', 'account-owner', 'account-admin', 'workspace-owner', 'workspace-admin']
    .includes(normalized)
}

function teamCapacityMeta(capacity?: TeamSeatCapacity | null) {
  if (
    !capacity
    || capacity.status !== 'known'
    || capacity.total_seats == null
    || capacity.used_seats == null
  ) {
    return { color: 'default', label: '席位数未同步' }
  }
  if (capacity.invitable_seats == null || capacity.invites_complete === false) {
    return { color: 'warning', label: '待邀请未同步' }
  }
  if (capacity.is_full) {
    return { color: 'error', label: '已满' }
  }
  return { color: 'success', label: `可再邀请 ${capacity.invitable_seats}` }
}

function teamWorkspaceOptionLabel(workspace: TeamWorkspaceSummary) {
  const capacity = workspace.capacity
  const seatText = capacity?.status === 'known'
    ? (
      capacity.invitable_seats == null
        ? `席位 ${capacity.used_seats ?? '-'}/${capacity.total_seats ?? '-'}`
        : capacity.is_full
          ? `已满 ${capacity.used_seats ?? '-'}/${capacity.total_seats ?? '-'}`
          : `可邀请 ${capacity.invitable_seats} 席`
    )
    : '席位未同步'
  return [
    workspace.workspace_name || workspace.workspace_id,
    `${workspace.member_count} 人`,
    `${workspace.pending_count} 待邀请`,
    seatText,
  ].join(' · ')
}

function plusTrialMeta(status?: string) {
  switch ((status || '').toLowerCase()) {
    case 'team_active':
      return { color: 'processing', label: 'Team 已生效' }
    case 'team_inactive':
      return { color: 'warning', label: 'Team/Enterprise 已停用' }
    case 'trial_eligible':
      return { color: 'success', label: '可领首月免费' }
    case 'plus_active':
      return { color: 'processing', label: 'Plus 生效中' }
    case 'free':
      return { color: 'default', label: 'Free' }
    case 'banned':
      return { color: 'error', label: '封号' }
    case 'token_invalid':
      return { color: 'warning', label: '凭证失效' }
    default:
      return { color: 'default', label: '未检测' }
  }
}

type PlanRecord = {
  chatgptTeam?: {
    status?: string
    checked_at?: string
    workspace_name?: string
    workspace_id?: string
    plan?: string
    plan_type?: string
  }
  plusCheck?: {
    status?: string
    checked_at?: string
    plan?: string
    workspace_name?: string
    workspace_id?: string
    workspace_account_id?: string
    workspace_plan_type?: string
    workspace_plan?: string
    workspace_kind?: string
  }
  chatgptLocal?: AccountProbe
}

function accountPlanKind(record: PlanRecord): 'team' | 'team_inactive' | 'plus' | 'free' | 'unknown' {
  const teamStatus = String(record?.chatgptTeam?.status || '').toLowerCase()
  const teamPlan = String(
    record?.chatgptTeam?.plan
      || record?.chatgptTeam?.plan_type
      || '',
  ).toLowerCase()
  const teamStatusInactive = ['inactive', 'cancelled', 'expired', 'deleted'].includes(teamStatus)
  const checkStatus = String(record?.plusCheck?.status || '').toLowerCase()
  const hasTeamWorkspace = Boolean(record?.chatgptTeam?.workspace_id)
  const teamIsExplicitlyActive = hasTeamWorkspace && teamStatus === 'active'
  if (teamStatusInactive || (checkStatus === 'team_inactive' && !teamIsExplicitlyActive)) return 'team_inactive'
  if (
    hasTeamWorkspace
    && (
      teamStatus === 'active'
      || ['team', 'business', 'chatgptbusinessplan', 'enterprise'].includes(teamPlan)
    )
  ) {
    return 'team'
  }

  const plusWorkspaceId = String(
    record?.plusCheck?.workspace_account_id
      || record?.plusCheck?.workspace_id
      || '',
  ).trim()
  const plusWorkspacePlan = String(
    record?.plusCheck?.workspace_plan_type
      || record?.plusCheck?.workspace_plan
      || record?.plusCheck?.workspace_kind
      || '',
  ).toLowerCase()
  if (
    plusWorkspaceId
    && ['team', 'business', 'chatgptbusinessplan', 'enterprise', 'edu', 'k12'].includes(plusWorkspacePlan)
  ) {
    return 'team'
  }

  const checkKind =
    checkStatus === 'team_active'
      ? 'team'
      : checkStatus === 'plus_active'
        ? 'plus'
        : checkStatus === 'free' || checkStatus === 'trial_eligible'
          ? 'free'
          : 'unknown'
  if (['banned', 'token_invalid', 'error', 'no_access_token'].includes(checkStatus)) {
    return 'unknown'
  }

  const localPlan = String(record?.chatgptLocal?.subscription?.plan || '').toLowerCase()
  const localKind =
    ['team', 'business', 'chatgptbusinessplan', 'enterprise'].includes(localPlan)
      ? 'team'
      : localPlan === 'plus'
        ? 'plus'
        : localPlan === 'free'
          ? 'free'
          : 'unknown'
  if (checkKind !== 'unknown' && localKind !== 'unknown') {
    const checkTime = Date.parse(String(record?.plusCheck?.checked_at || ''))
    const localTime = Date.parse(String(record?.chatgptLocal?.subscription?.checked_at || ''))
    return Number.isFinite(localTime) && (!Number.isFinite(checkTime) || localTime > checkTime)
      ? localKind
      : checkKind
  }
  return checkKind !== 'unknown' ? checkKind : localKind
}

function accountPlanMeta(record: PlanRecord) {
  const kind = accountPlanKind(record)
  if (kind === 'team_inactive') {
    const plan = record.chatgptTeam?.plan || record.chatgptTeam?.plan_type
      || record.plusCheck?.plan || record.plusCheck?.workspace_plan_type
    return { color: 'warning', label: String(plan).toLowerCase() === 'enterprise' ? 'Enterprise 已停用' : 'Team 已停用' }
  }
  if (kind === 'team') return { color: 'processing', label: 'Team' }
  if (kind === 'plus') return { color: 'success', label: 'Plus' }
  if (kind === 'free') return { color: 'default', label: 'Free' }
  return plusTrialMeta(record?.plusCheck?.status)
}

function planMeta(plan?: string) {
  switch ((plan || '').toLowerCase()) {
    case 'plus':
      return { color: 'success', label: 'Plus' }
    case 'team':
    case 'business':
    case 'chatgptbusinessplan':
      return { color: 'processing', label: 'Team' }
    case 'enterprise':
      return { color: 'processing', label: 'Enterprise' }
    case 'pro':
      return { color: 'processing', label: 'Pro' }
    case 'free':
      return { color: 'default', label: 'Free' }
    default:
      return { color: 'default', label: '未知' }
  }
}

function formatStructuredText(value?: string) {
  if (!value) return ''
  const trimmed = String(value).trim()
  if (!trimmed) return ''
  if (trimmed.startsWith('{') || trimmed.startsWith('[')) {
    try {
      return JSON.stringify(JSON.parse(trimmed), null, 2)
    } catch {
      return trimmed
    }
  }
  return trimmed
}

function SummaryField({
  label,
  value,
  code = false,
}: {
  label: string
  value?: string
  code?: boolean
}) {
  const { token } = theme.useToken()
  if (!value) return null

  const content = code ? formatStructuredText(value) : value
  const isBlock = code || content.length > 96 || content.includes('\n')

  return (
    <div
      style={{
        display: 'grid',
        gridTemplateColumns: '104px minmax(0, 1fr)',
        gap: 12,
        alignItems: 'start',
      }}
    >
      <Text type="secondary" style={{ fontSize: 12, lineHeight: '20px' }}>
        {label}
      </Text>
      {isBlock ? (
        <pre
          style={{
            margin: 0,
            padding: code ? '8px 10px' : 0,
            borderRadius: code ? token.borderRadius : 0,
            border: code ? `1px solid ${token.colorBorder}` : 'none',
            background: code ? token.colorBgElevated : 'transparent',
            color: code ? token.colorText : token.colorTextSecondary,
            fontFamily: code ? 'SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace' : 'inherit',
            fontSize: 12,
            lineHeight: 1.6,
            whiteSpace: 'pre-wrap',
            wordBreak: 'break-word',
            overflowWrap: 'anywhere',
            maxHeight: code ? 160 : 'none',
            overflow: code ? 'auto' : 'visible',
          }}
        >
          {content}
        </pre>
      ) : (
        <Text style={{ display: 'block', color: token.colorTextSecondary, lineHeight: '20px' }}>
          {content}
        </Text>
      )}
    </div>
  )
}

function DetailSection({ title, children }: { title: string; children: React.ReactNode }) {
  const { token } = theme.useToken()

  return (
    <div
      style={{
        marginTop: 16,
        padding: 14,
        borderRadius: token.borderRadiusLG,
        border: `1px solid ${token.colorBorder}`,
        background: token.colorFillAlter,
      }}
    >
      <div style={{ marginBottom: 10, fontWeight: 600, color: token.colorText }}>{title}</div>
      {children}
    </div>
  )
}

function LocalProbeSummary({ probe }: { probe?: AccountProbe }) {
  const checkedAt = probe?.checked_at || probe?.auth?.checked_at || probe?.subscription?.checked_at || probe?.codex?.checked_at
  const auth = probe?.auth || {}
  const subscription = probe?.subscription || {}
  const codex = probe?.codex || {}
  const attempts = Array.isArray(auth.refresh_attempts) ? auth.refresh_attempts : []

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
        <Tag color={authStateMeta(auth.state).color}>认证: {authStateMeta(auth.state).label}</Tag>
        <Tag color={planMeta(subscription.plan).color}>订阅: {planMeta(subscription.plan).label}</Tag>
        <Tag color={codexStateMeta(codex.state).color}>Codex: {codexStateMeta(codex.state).label}</Tag>
      </div>
      <SummaryField label="探测时间" value={checkedAt ? formatSyncTime(checkedAt) : ''} />
      <SummaryField label="认证信息" value={auth.message} code />
      {attempts.filter((attempt) => attempt?.strategy === 'oauth' || attempt?.strategy === 'session').map((attempt, index) => (
        <SummaryField key={index} label="刷新尝试" value={refreshAttemptTitle(attempt)} />
      ))}
      <SummaryField label="工作区套餐" value={subscription.workspace_plan_type} />
      <SummaryField label="Codex 信息" value={codex.message} code />
    </div>
  )
}

function cliproxyStateMeta(sync: any) {
  if (!sync || Object.keys(sync).length === 0) {
    return { color: 'default', label: '未同步' }
  }
  if (sync.remote_state === 'unreachable') {
    return { color: 'error', label: '不可连接' }
  }
  if (sync.remote_state === 'not_found') {
    return { color: 'default', label: '远端未发现' }
  }
  if (!sync.uploaded) {
    return { color: 'default', label: '未发现' }
  }
  if (sync.remote_state === 'relogin_required') {
    return { color: 'warning', label: '需重新登录' }
  }
  if (sync.remote_state === 'usable') {
    return { color: 'success', label: '远端可用' }
  }
  if (sync.remote_state === 'account_deactivated') {
    return { color: 'error', label: '远端已失效' }
  }
  if (sync.remote_state === 'access_token_invalidated') {
    return { color: 'error', label: '远端AT失效' }
  }
  if (sync.remote_state === 'unauthorized') {
    return { color: 'error', label: '远端未授权' }
  }
  if (sync.remote_state === 'payment_required') {
    return { color: 'warning', label: '远端需付费/权限' }
  }
  if (sync.remote_state === 'quota_exhausted') {
    return { color: 'warning', label: '远端额度耗尽' }
  }
  if (sync.status === 'active') {
    return { color: 'processing', label: '远端Active' }
  }
  if (sync.status === 'refreshing') {
    return { color: 'processing', label: '远端刷新中' }
  }
  if (sync.status === 'pending') {
    return { color: 'default', label: '远端待处理' }
  }
  if (sync.status === 'error') {
    return { color: 'error', label: '远端错误' }
  }
  if (sync.status === 'disabled') {
    return { color: 'default', label: '远端禁用' }
  }
  return { color: 'default', label: '未同步' }
}

function uploadSyncMeta(sync: any) {
  if (!sync || Object.keys(sync).length === 0) {
    return { color: 'default', label: '未上传' }
  }
  if (sync.uploaded || sync.uploaded_at) {
    return { color: 'success', label: '已上传' }
  }
  if (sync.last_attempt_ok === false) {
    return { color: 'error', label: '失败' }
  }
  if (sync.last_attempt_ok === true || sync.last_attempt_at) {
    return { color: 'processing', label: '已尝试' }
  }
  return { color: 'default', label: '未上传' }
}

function uploadSyncTitle(name: string, sync: any) {
  if (!sync || Object.keys(sync).length === 0) {
    return `${name} 未上传`
  }

  const parts: string[] = []
  if (sync.uploaded_at) {
    parts.push(`成功时间: ${formatSyncTime(sync.uploaded_at)}`)
  }
  if (sync.last_attempt_at) {
    parts.push(`最近尝试: ${formatSyncTime(sync.last_attempt_at)}`)
  }
  if (sync.last_message) {
    parts.push(`结果: ${sync.last_message}`)
  }
  return parts.join('\n') || `${name} 已记录状态`
}

function CliproxySyncSummary({ sync }: { sync: any }) {
  const meta = cliproxyStateMeta(sync)
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
        <Tag color={meta.color}>{meta.label}</Tag>
        {sync?.status ? <Tag>{`status: ${sync.status}`}</Tag> : null}
      </div>
      <SummaryField label="状态信息" value={sync?.status_message} code />
      <SummaryField label="auth-file" value={sync?.name} />
      <SummaryField label="API URL" value={sync?.base_url} />
      <SummaryField label="同步时间" value={sync?.last_synced_at ? formatSyncTime(sync.last_synced_at) : ''} />
      <SummaryField label="远端刷新时间" value={sync?.last_refresh ? formatSyncTime(sync.last_refresh) : ''} />
      <SummaryField label="下次重试时间" value={sync?.next_retry_after ? formatSyncTime(sync.next_retry_after) : ''} />
      <SummaryField label="探测信息" value={sync?.last_probe_message} code />
    </div>
  )
}

function TotpSecretAlert({ secret }: { secret: string }) {
  return (
    <Alert
      type="warning"
      showIcon
      message="TOTP 密钥只下发这一次，服务端取不回"
      description={
        <Space direction="vertical" size={4} style={{ width: '100%' }}>
          <Text
            style={{ fontFamily: 'monospace', fontSize: 13, wordBreak: 'break-all' }}
            copyable={{ text: secret, tooltips: ['复制密钥', '已复制'] }}
          >
            {secret}
          </Text>
          <Text type="secondary" style={{ fontSize: 12 }}>
            已随账号存库，之后可在账号详情或列表的「2FA 已绑」标签上再复制。
          </Text>
        </Space>
      }
    />
  )
}

function TwoFactorRotationAlert({
  rotation,
  email,
}: {
  rotation: any
  email?: string
}) {
  const status = String(rotation?.status || '')
  const candidateSecret = String(rotation?.candidate_secret || '')
  if (!status && !candidateSecret) return null

  if (status === 'completed') {
    return (
      <Alert
        type="success"
        showIcon
        message="2FA 已换绑"
        description={rotation?.at ? `完成时间：${formatSyncTime(String(rotation.at))}` : undefined}
      />
    )
  }

  if (candidateSecret) {
    return (
      <Alert
        type="warning"
        showIcon
        message="换绑激活结果待确认，旧密钥已保留"
        description={(
          <Space direction="vertical" size={6} style={{ width: '100%' }}>
            <Text>请分别用旧密钥和新密钥登录 ChatGPT，安全设置中哪一个能通过就以哪一个为准。</Text>
            <Text
              style={{ fontFamily: 'monospace', fontSize: 12, wordBreak: 'break-all' }}
              copyable={{ text: candidateSecret, tooltips: ['复制候选新密钥', '已复制'] }}
            >
              {candidateSecret}
            </Text>
            <Text type="secondary" style={{ fontSize: 12 }}>
              候选新密钥只保存在账号详情中，任务日志不会输出密钥。{email ? ` 账号：${email}` : ''}
            </Text>
          </Space>
        )}
      />
    )
  }

  return (
    <Alert
      type={status === 'failed_before_activation' ? 'error' : 'warning'}
      showIcon
      message={status === 'failed_before_activation' ? '2FA 换绑失败，旧密钥未覆盖' : '2FA 换绑状态待确认'}
      description={String(rotation?.message || '请打开账号详情核对当前状态。')}
    />
  )
}

function ActionMenu({ acc, onRefresh, actions }: { acc: any; onRefresh: () => void; actions: any[] }) {
  const [resultOpen, setResultOpen] = useState(false)
  const [resultTitle, setResultTitle] = useState('')
  const [resultStatus, setResultStatus] = useState<'success' | 'error'>('success')
  const [resultText, setResultText] = useState('')
  const [resultUrl, setResultUrl] = useState('')
  const [resultProbe, setResultProbe] = useState<any>(null)
  const [resultCliproxySync, setResultCliproxySync] = useState<any>(null)
  const [resultSecret, setResultSecret] = useState('')
  const [runningActionId, setRunningActionId] = useState<string | null>(null)
  const [taskModalTitle, setTaskModalTitle] = useState('')
  const [taskModalKind, setTaskModalKind] = useState<TaskKind>('backfill_rt')
  const [actionTaskId, setActionTaskId] = useState<string | null>(null)
  const [paymentOpen, setPaymentOpen] = useState(false)

  const showResult = (
    title: string,
    status: 'success' | 'error',
    text: string,
    url = '',
    probe: any = null,
    cliproxySync: any = null,
    secret = '',
  ) => {
    setResultTitle(title)
    setResultStatus(status)
    setResultText(text)
    setResultUrl(url)
    setResultProbe(probe)
    setResultCliproxySync(cliproxySync)
    setResultSecret(secret)
    setResultOpen(true)
  }

  const copyResultUrl = async () => {
    if (!resultUrl) return
    try {
      await navigator.clipboard.writeText(resultUrl)
      message.success('链接已复制')
    } catch {
      message.error('复制失败')
    }
  }

  const runAsTask = async (actionId: string, actionLabel: string) => {
    const task = TASK_BACKED_ACTIONS[actionId]
    setRunningActionId(actionId)
    try {
      const result = await apiFetch(task.endpoint, {
        method: 'POST',
        body: JSON.stringify(task.body(acc.id)),
      })
      setTaskModalTitle(`${actionLabel} - ${acc.email}`)
      setTaskModalKind(task.kind)
      setActionTaskId(result.task_id)
    } catch (e) {
      const detail = e instanceof Error ? e.message : String(e)
      message.error(`${actionLabel}失败: ${detail}`)
    } finally {
      setRunningActionId(null)
    }
  }

  const handleAction = async (actionId: string) => {
    if (runningActionId) return
    const actionLabel = actionId === 'rotate_2fa'
      ? '换绑 2FA'
      : actions.find((item) => item.id === actionId)?.label || actionId
    const toastKey = `account-action:${acc?.id}:${actionId}`

    if (actionId === COPY_TOTP_ACTION_ID) {
      try {
        await navigator.clipboard.writeText(acc.totpSecret)
        message.success('2FA 密钥已复制')
      } catch {
        message.error('复制失败，请在账号详情里手动复制')
      }
      return
    }

    if (actionId === 'payment_channel_link' || actionId === 'payment_channel_pay') {
      setPaymentOpen(true)
      return
    }

    if (actionId === 'rotate_2fa') {
      Modal.confirm({
        title: `确认换绑 ${acc.email} 的 2FA？`,
        content: '系统会用现有旧 TOTP 完成登录，再申请新因子。换绑成功后旧密钥可能立即失效。',
        okText: '确认换绑',
        cancelText: '取消',
        okButtonProps: { danger: true },
        onOk: () => runAsTask(actionId, actionLabel),
      })
      return
    }

    if (TASK_BACKED_ACTIONS[actionId]) {
      await runAsTask(actionId, actionLabel)
      return
    }

    setRunningActionId(actionId)
    message.loading({ content: `${actionLabel}运行中...`, key: toastKey, duration: 0 })

    try {
      const r = await apiFetch(`/actions/${acc.platform}/${acc.id}/${actionId}`, {
        method: 'POST',
        body: JSON.stringify({ params: {} }),
      })
      if (!r.ok) {
        const data = r.data || {}
        const probe = typeof data === 'object' && data ? data.probe || null : null
        const cliproxySync = typeof data === 'object' && data ? data.sync || null : null
        message.error({ content: `${actionLabel}失败`, key: toastKey })
        showResult(actionLabel, 'error', r.error || data.message || '操作失败', '', probe, cliproxySync)
        onRefresh()
        return
      }
      const data = r.data || {}
      // 绑 2FA 只在这一次响应里下发密钥，弹窗里必须能一键复制，关掉就没了
      const secret = typeof data === 'object' && data ? String(data.totp_secret || '') : ''
      if (secret) {
        message.success({ content: data.message || `${actionLabel}完成`, key: toastKey })
        showResult(actionLabel, 'success', String(data.message || '操作成功'), '', null, null, secret)
        onRefresh()
        return
      }
      if (data.url || data.checkout_url || data.cashier_url) {
        const targetUrl = data.url || data.checkout_url || data.cashier_url
        message.success({ content: `${actionLabel}完成`, key: toastKey })
        showResult(actionLabel, 'success', '操作成功，请在弹窗中打开或复制链接。', targetUrl)
      } else {
        message.success({ content: data.message || `${actionLabel}完成`, key: toastKey })
        const probe = typeof data === 'object' && data ? data.probe || null : null
        const cliproxySync = typeof data === 'object' && data ? data.sync || null : null
        const text =
          probe
            ? String(data.message || '操作成功')
            : cliproxySync
            ? String(data.message || '操作成功')
            : typeof data === 'string'
            ? data
            : Object.keys(data).length > 0
              ? JSON.stringify(data, null, 2)
              : '操作成功'
        showResult(actionLabel, 'success', text, '', probe, cliproxySync)
      }
      onRefresh()
    } catch (e: any) {
      const detail = e?.message ? String(e.message) : '请求失败'
      message.error({ content: detail, key: toastKey })
      showResult(actionLabel, 'error', detail)
    } finally {
      setRunningActionId(null)
    }
  }

  const menuItems: MenuProps['items'] = [
    ...(acc.totpSecret
      ? [{ key: 'rotate_2fa', label: '换绑 2FA' }]
      : []),
    ...(acc.totpSecret
      ? [{ key: COPY_TOTP_ACTION_ID, label: '复制 2FA 密钥' }]
      : []),
    ...actions.map((a) => ({
      key: a.id,
      label: runningActionId === a.id ? `${a.label}（运行中）` : a.label,
      disabled: Boolean(runningActionId),
    })),
  ]

  if (menuItems.length === 0) return null

  return (
    <>
      <Dropdown
        menu={{
          items: menuItems,
          onClick: ({ key }) => handleAction(String(key)),
        }}
      >
        <Button
          type="link"
          size="small"
          icon={<MoreOutlined />}
          loading={Boolean(runningActionId)}
        />
      </Dropdown>
      <Modal
        title={taskModalTitle}
        open={Boolean(actionTaskId)}
        onCancel={() => { setActionTaskId(null); onRefresh() }}
        footer={null}
        width={620}
        maskClosable={false}
        centered
        styles={{
          content: { display: 'flex', flexDirection: 'column', height: 'min(760px, calc(100dvh - 32px))' },
          header: { flexShrink: 0 },
          body: { display: 'flex', flex: 1, flexDirection: 'column', minHeight: 0, overflowY: 'auto' },
        }}
      >
        {taskModalKind === 'bind_2fa' || taskModalKind === 'rotate_2fa' ? (
          <div style={{ flexShrink: 0, marginBottom: 8 }}>
            <Button size="small" icon={<LinkOutlined />} href="https://chatgpt.com/" target="_blank" rel="noopener noreferrer">
              前往 ChatGPT 手动绑定
            </Button>
          </div>
        ) : null}
        {taskModalKind === 'bind_2fa' && acc.totpSecret ? (
          <div style={{ marginBottom: 12 }}>
            <TotpSecretAlert secret={acc.totpSecret} />
          </div>
        ) : null}
        {actionTaskId ? <TaskLogPanel taskId={actionTaskId} kind={taskModalKind} onDone={onRefresh} fitHeight /> : null}
      </Modal>
      <Modal
        title={resultTitle}
        open={resultOpen}
        onCancel={() => setResultOpen(false)}
        footer={[
          resultUrl ? (
            <Button key="copy" onClick={copyResultUrl}>
              复制链接
            </Button>
          ) : null,
          resultUrl ? (
            <Button
              key="open"
              type="primary"
              onClick={() => window.open(resultUrl, '_blank', 'noopener,noreferrer')}
            >
              打开链接
            </Button>
          ) : null,
          <Button key="ok" type={resultUrl ? 'default' : 'primary'} onClick={() => setResultOpen(false)}>
            确定
          </Button>,
        ].filter(Boolean)}
        maskClosable={false}
      >
        <Alert
          type={resultStatus}
          showIcon
          message={resultStatus === 'success' ? '操作完成' : '操作失败'}
          style={{ marginBottom: 12 }}
        />
        {resultProbe ? (
          <div style={{ marginBottom: 12 }}>
            <LocalProbeSummary probe={resultProbe} />
          </div>
        ) : null}
        {resultCliproxySync ? (
          <div style={{ marginBottom: 12 }}>
            <CliproxySyncSummary sync={resultCliproxySync} />
          </div>
        ) : null}
        {resultSecret ? (
          <div style={{ marginBottom: 12 }}>
            <TotpSecretAlert secret={resultSecret} />
          </div>
        ) : null}
        {resultUrl ? (
          <Space direction="vertical" style={{ width: '100%' }}>
            <Text copyable={{ text: resultUrl }} style={{ wordBreak: 'break-all' }}>
              {resultUrl}
            </Text>
          </Space>
        ) : null}
        {resultText ? (
          <pre
            style={{
              margin: 0,
              whiteSpace: 'pre-wrap',
              wordBreak: 'break-word',
              fontFamily: 'monospace',
              fontSize: 12,
            }}
          >
            {resultText}
          </pre>
        ) : null}
      </Modal>
      <PaymentOperationDrawer
        account={acc}
        open={paymentOpen}
        onClose={() => setPaymentOpen(false)}
        onDone={onRefresh}
      />
    </>
  )
}

export default function Accounts() {
  const { platform = 'chatgpt' } = useParams<{ platform: string }>()
  const { token } = theme.useToken()
  const [filterState, setFilterState] = useState(() => loadAccountFilterState(platform))
  const { platform: currentPlatform, filters } = filterState
  const {
    filterStatus, filterPlusStatus, filterSmsVerified, filterTwoFactorStatus,
    filterQualityStatus, filterCleanupStatus, createdAtStart, createdAtEnd,
  } = filters
  const [accounts, setAccounts] = useState<any[]>([])
  const [platformActions, setPlatformActions] = useState<any[]>([])
  const [total, setTotal] = useState(0)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(50)
  const [loading, setLoading] = useState(false)
  const loadSequence = useRef(0)
  const [search, setSearch] = useState('')
  const { viewportRef, bodyHeight } = useTableViewport()
  const [selectedRowKeys, setSelectedRowKeys] = useState<React.Key[]>([])
  const [teamInviteEmails, setTeamInviteEmails] = useState<string[]>([])
  const [teamInviteLoading, setTeamInviteLoading] = useState(false)
  const [teamInviteModalOpen, setTeamInviteModalOpen] = useState(false)
  const [teamInviteWorkspaces, setTeamInviteWorkspaces] = useState<TeamWorkspaceSummary[]>([])
  const [teamInviteCandidates, setTeamInviteCandidates] = useState<TeamWorkspaceCandidate[]>([])
  const [teamInviteCandidatesLoading, setTeamInviteCandidatesLoading] = useState(false)
  const [teamInviteWorkspaceId, setTeamInviteWorkspaceId] = useState<string>()
  const [teamInviteInviteeIds, setTeamInviteInviteeIds] = useState<number[]>([])
  const [teamInviteSnapshot, setTeamInviteSnapshot] = useState<TeamWorkspaceSnapshot | null>(null)
  const [teamInviteSnapshotLoading, setTeamInviteSnapshotLoading] = useState(false)
  const [teamInviteSnapshotError, setTeamInviteSnapshotError] = useState('')
  const teamInviteRequestRef = useRef(0)
  const teamInviteOverviewRequestRef = useRef(0)
  const [teamInviteSeatType, setTeamInviteSeatType] = useState('default')
  const [teamInviteTaskId, setTeamInviteTaskId] = useState<string | null>(null)
  const [teamInviteStarting, setTeamInviteStarting] = useState(false)
  const [emailCodeLoading, setEmailCodeLoading] = useState(false)
  const [latestEmailCode, setLatestEmailCode] = useState<{
    code: string
    email: string
    provider?: string
    checked_at?: string
  } | null>(null)

  const teamInviteMemberOptions = useMemo(() => {
    const existingEmails = new Set([
      ...(teamInviteSnapshot?.members || []),
      ...(teamInviteSnapshot?.invites || []),
    ].map((item) => String(item.email || '').trim().toLowerCase()))
    const ownerAccountId = Number(
      teamInviteSnapshot?.owner.account_id
      || teamInviteWorkspaces.find(
        (item) => item.workspace_id === teamInviteWorkspaceId,
      )?.owner_account_id
      || 0,
    )
    return teamInviteCandidates
      .filter((item) => Number(item.account_id) !== ownerAccountId)
      .map((item) => {
        const inTeam = existingEmails.has(String(item.email || '').trim().toLowerCase())
        const missingSms = !item.sms_verified
        return {
          value: Number(item.account_id),
          disabled: inTeam || missingSms,
          label: [
            item.email,
            item.plan,
            inTeam ? '已在 Team/待邀请' : '',
            missingSms ? '无接码记录' : '',
          ].filter(Boolean).join(' · '),
        }
      })
  }, [
    teamInviteCandidates,
    teamInviteSnapshot,
    teamInviteWorkspaceId,
    teamInviteWorkspaces,
  ])

  const [registerModalOpen, setRegisterModalOpen] = useState(false)
  const [addModalOpen, setAddModalOpen] = useState(false)
  const [importModalOpen, setImportModalOpen] = useState(false)
  const [exportModalOpen, setExportModalOpen] = useState(false)
  const [detailModalOpen, setDetailModalOpen] = useState(false)
  const [currentAccount, setCurrentAccount] = useState<any>(null)
  const verificationEmail = String(currentAccount?.extra?.bound_email || currentAccount?.email || '').trim()
  const isOutlookMailbox = /@(outlook|hotmail|live|msn)\.com$/i.test(verificationEmail)

  const [registerForm] = Form.useForm()
  const [addForm] = Form.useForm()
  const [detailForm] = Form.useForm()
  const { mode: chatgptRegistrationMode, setMode: setChatgptRegistrationMode } =
    usePersistentChatGPTRegistrationMode()
  const { registerFlow: chatgptRegisterFlow, setRegisterFlow: setChatgptRegisterFlow } =
    usePersistentChatGPTRegisterFlow()
  const { bind2fa: chatgptBind2fa, setBind2fa: setChatgptBind2fa } =
    usePersistentChatGPTBind2fa()
  const [importText, setImportText] = useState('')
  const [importLoading, setImportLoading] = useState(false)
  const [taskId, setTaskId] = useState<string | null>(null)
  const [registerLoading, setRegisterLoading] = useState(false)
  const [unrecoverableLoading, setUnrecoverableLoading] = useState(false)
  const [cleanupDeleteLoading, setCleanupDeleteLoading] = useState(false)
  const [qualityMarkLoading, setQualityMarkLoading] = useState(false)
  const [smsMarkLoading, setSmsMarkLoading] = useState(false)
  const [batchUploadLoading, setBatchUploadLoading] = useState<'' | `${BatchUploadActionId}_${'all' | 'selected'}`>('')
  const [statusSyncLoading, setStatusSyncLoading] = useState<
    'probe_selected' | 'probe_all' | 'remote_selected' | 'remote_all' | 'plus_selected' | 'plus_all' | ''
  >('')
  const [backfillRtModalOpen, setBackfillRtModalOpen] = useState(false)
  const [backfillRtLoading, setBackfillRtLoading] = useState(false)
  const [backfillRtTaskId, setBackfillRtTaskId] = useState<string | null>(null)
  const [backfillRtForm] = Form.useForm()
  const [bind2faModalOpen, setBind2faModalOpen] = useState(false)
  const [bind2faLoading, setBind2faLoading] = useState(false)
  const [bind2faTaskId, setBind2faTaskId] = useState<string | null>(null)
  const [bind2faForm] = Form.useForm()
  const [rotate2faModalOpen, setRotate2faModalOpen] = useState(false)
  const [rotate2faLoading, setRotate2faLoading] = useState(false)
  const [rotate2faTaskId, setRotate2faTaskId] = useState<string | null>(null)
  const [rotate2faAccountIds, setRotate2faAccountIds] = useState<number[]>([])
  const [rotate2faIgnoredCount, setRotate2faIgnoredCount] = useState(0)
  const [rotate2faForm] = Form.useForm()
  const [loginModalOpen, setLoginModalOpen] = useState(false)
  const [loginLoading, setLoginLoading] = useState(false)
  const [loginTaskId, setLoginTaskId] = useState<string | null>(null)
  const [loginForm] = Form.useForm()
  const [ccfpModalOpen, setCcfpModalOpen] = useState(false)
  const [ccfpLoading, setCcfpLoading] = useState(false)
  const [ccfpTaskId, setCcfpTaskId] = useState<string | null>(null)
  const [ccfpForm] = Form.useForm()

  const changeFilters = (next: AccountFilterState) => {
    setFilterState(next)
    if (next.filters !== filters) {
      setPage(1)
      setSelectedRowKeys([])
    }
  }

  useEffect(() => {
    if (platform === currentPlatform) return
    setFilterState(loadAccountFilterState(platform))
    setPage(1)
    setSelectedRowKeys([])
  }, [platform, currentPlatform])

  useEffect(() => {
    if (!detailModalOpen || !currentAccount) return
    detailForm.setFieldsValue({
      status: currentAccount.status,
      token: currentAccount.token,
      sms_verified: isSmsVerified(currentAccount.smsVerification),
    })
  }, [detailModalOpen, currentAccount, detailForm])

  const invalidFilterRange = hasInvalidFilterRange(filters)
  const load = useCallback(async () => {
    const sequence = ++loadSequence.current
    if (invalidFilterRange) {
      message.warning('开始时间不能晚于结束时间')
      setAccounts([])
      setTotal(0)
      setLoading(false)
      return
    }

    setLoading(true)
    try {
      const params = new URLSearchParams({ platform: currentPlatform, page: String(page), page_size: String(pageSize) })
      if (search) params.set('email', search)
      if (filterStatus.length) params.set('status', joinFilterValues(filterStatus))
      if (filterPlusStatus.length) params.set('plus_status', joinFilterValues(filterPlusStatus))
      if (filterSmsVerified.length) params.set('sms_verified', joinFilterValues(filterSmsVerified))
      if (filterTwoFactorStatus.length) params.set('two_factor_status', joinFilterValues(filterTwoFactorStatus))
      if (filterQualityStatus.length) params.set('quality_status', joinFilterValues(filterQualityStatus))
      if (filterCleanupStatus.length) params.set('cleanup_status', joinFilterValues(filterCleanupStatus))
      if (createdAtStart) params.set('created_at_start', createdAtStart)
      if (createdAtEnd) params.set('created_at_end', createdAtEnd)
      const data = await apiFetch(`/accounts?${params}`)
      if (sequence !== loadSequence.current) return
      setAccounts((data.items || []).map(normalizeAccount))
      setTotal(data.total)
    } finally {
      if (sequence === loadSequence.current) setLoading(false)
    }
  }, [currentPlatform, search, filterStatus, filterPlusStatus, filterSmsVerified, filterTwoFactorStatus, filterQualityStatus, filterCleanupStatus, createdAtStart, createdAtEnd, invalidFilterRange, page, pageSize])

  useEffect(() => {
    load()
  }, [load])

  useEffect(() => {
    apiFetch(`/actions/${currentPlatform}`)
      .then((data) => setPlatformActions(data.actions || []))
      .catch(() => setPlatformActions([]))
  }, [currentPlatform])

  const copyText = (text: string) => {
    navigator.clipboard.writeText(text)
    message.success('已复制')
  }

  const copySecret = (label: string, text: string) => {
    if (!text) {
      message.warning(`该账号没有${label}`)
      return
    }
    navigator.clipboard.writeText(text)
    message.success(`${label}已复制`)
  }

  const getRefreshToken = (record: { extra?: Record<string, unknown>; extra_json?: string }): string => {
    const extra = record.extra || parseExtraJson(record.extra_json)
    const refreshToken = extra.refresh_token || extra.refreshToken
    return typeof refreshToken === 'string' ? refreshToken : ''
  }

  const handleDelete = async (id: number) => {
    await apiFetch(`/accounts/${id}`, { method: 'DELETE' })
    message.success('删除成功')
    load()
  }

  const handleBatchDelete = async () => {
    if (selectedRowKeys.length === 0) return
    await apiFetch('/accounts/batch-delete', {
      method: 'POST',
      body: JSON.stringify({ ids: Array.from(selectedRowKeys) }),
    })
    message.success('批量删除成功')
    setSelectedRowKeys([])
    load()
  }

  const handleMarkUnrecoverable = async () => {
    if (currentPlatform !== 'chatgpt') return
    const selectedIds = Array.from(selectedRowKeys)
      .map(Number)
      .filter((value) => Number.isInteger(value) && value > 0)
    const selected = selectedIds.length > 0
    const body = {
      account_ids: selectedIds,
      all_filtered: !selected,
      email: selected ? '' : search,
      status: selected ? '' : joinFilterValues(filterStatus),
      plus_status: selected ? '' : joinFilterValues(filterPlusStatus),
      sms_verified: selected ? '' : joinFilterValues(filterSmsVerified),
      two_factor_status: selected ? '' : joinFilterValues(filterTwoFactorStatus),
      quality_status: selected ? '' : joinFilterValues(filterQualityStatus),
      cleanup_status: selected ? '' : joinFilterValues(filterCleanupStatus),
      dry_run: true,
    }

    setUnrecoverableLoading(true)
    try {
      const preview = await apiFetch('/accounts/mark-unrecoverable-deleted', {
        method: 'POST',
        body: JSON.stringify(body),
      }) as {
        matched: number
        already_deleted?: number
        ignored?: number
        items?: Array<{ id: number; email: string; reason?: string; last_login_message?: string }>
      }

      if (!preview.matched) {
        message.info(
          preview.already_deleted
            ? `没有新的可标记账号；${preview.already_deleted} 个已经是已删除状态`
            : '没有找到有明确证据的可清理账号',
        )
        return
      }

      const items = preview.items || []
      Modal.confirm({
        title: `发现 ${preview.matched} 个可清理账号`,
        width: 640,
        content: (
          <div>
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 12 }}
              message="只标记有明确证据的账号"
              description="包括 OpenAI 已明确删除/停用，以及邮箱授权失效且没有 2FA、无法重新登录的账号。普通 401、超时、代理错误，以及未明确停用且有 TOTP 的账号不会进入列表。"
            />
            <div style={{ maxHeight: 220, overflow: 'auto', fontSize: 12 }}>
              {items.slice(0, 20).map((item) => (
                <div key={item.id} style={{ padding: '4px 0', borderBottom: '1px solid var(--border-color, #f0f0f0)' }}>
                  <Text strong>{item.email || `#${item.id}`}</Text>
                  <div style={{ color: 'var(--text-muted)', marginTop: 2 }}>
                    {item.reason || item.last_login_message || '有明确的删除或不可恢复证据'}
                  </div>
                </div>
              ))}
              {items.length > 20 ? (
                <Text type="secondary">另有 {items.length - 20} 个账号未展开</Text>
              ) : null}
            </div>
          </div>
        ),
        okText: `标记 ${preview.matched} 个可清理`,
        cancelText: '取消',
        onOk: async () => {
          const applied = await apiFetch('/accounts/mark-unrecoverable-deleted', {
            method: 'POST',
            body: JSON.stringify({ ...body, dry_run: false }),
          }) as { marked: number }
          message.success(`已标记 ${applied.marked} 个账号，正在显示已删除列表`)
          setSelectedRowKeys([])
          setPage(1)
          setFilterState((previous) => ({
            ...previous,
            activeName: null,
            filters: { ...previous.filters, filterStatus: ['deleted'] },
          }))
        },
      })
    } catch (error) {
      message.error(error instanceof Error ? error.message : '扫描不可恢复账号失败')
    } finally {
      setUnrecoverableLoading(false)
    }
  }

  const handleDeleteUnrecoverable = async () => {
    if (currentPlatform !== 'chatgpt') return
    const selectedIds = Array.from(selectedRowKeys)
      .map(Number)
      .filter((value) => Number.isInteger(value) && value > 0)
    const selected = selectedIds.length > 0
    if (!selected && !filterCleanupStatus.some((value) => CLEANUP_DELETABLE_FILTERS.has(value))) {
      message.warning('先在“能否删除”筛选里选择“可删除（全部）”，或直接勾选要删除的账号')
      return
    }

    const body = {
      account_ids: selectedIds,
      all_filtered: !selected,
      email: selected ? '' : search,
      status: selected ? '' : joinFilterValues(filterStatus),
      plus_status: selected ? '' : joinFilterValues(filterPlusStatus),
      sms_verified: selected ? '' : joinFilterValues(filterSmsVerified),
      two_factor_status: selected ? '' : joinFilterValues(filterTwoFactorStatus),
      quality_status: selected ? '' : joinFilterValues(filterQualityStatus),
      cleanup_status: selected ? '' : joinFilterValues(filterCleanupStatus),
      dry_run: true,
    }

    setCleanupDeleteLoading(true)
    try {
      const preview = await apiFetch('/accounts/delete-unrecoverable', {
        method: 'POST',
        body: JSON.stringify(body),
      }) as {
        matched: number
        items?: Array<{ id: number; email: string; reason?: string }>
      }
      if (!preview.matched) {
        message.info('没有找到有明确证据的可删除账号')
        return
      }

      const items = preview.items || []
      Modal.confirm({
        title: `确认永久删除 ${preview.matched} 个账号？`,
        width: 640,
        content: (
          <div>
            <Alert
              type="error"
              showIcon
              style={{ marginBottom: 12 }}
              message="只删除 OpenAI 已停用，或邮箱失效且无 2FA、无法重登的账号"
              description="删除后本地账号记录不可恢复；普通 401、超时、代理错误，以及未明确停用且有 TOTP 的账号不会进入本次删除。"
            />
            <div style={{ maxHeight: 240, overflow: 'auto', fontSize: 12 }}>
              {items.slice(0, 20).map((item) => (
                <div key={item.id} style={{ padding: '4px 0', borderBottom: '1px solid var(--border-color, #f0f0f0)' }}>
                  <Text strong>{item.email || `#${item.id}`}</Text>
                  <div style={{ color: 'var(--text-muted)', marginTop: 2 }}>
                    {item.reason || '有明确的删除证据'}
                  </div>
                </div>
              ))}
              {items.length > 20 ? (
                <Text type="secondary">另有 {items.length - 20} 个账号未展开</Text>
              ) : null}
            </div>
          </div>
        ),
        okText: `永久删除 ${preview.matched} 个`,
        cancelText: '取消',
        okButtonProps: { danger: true },
        onOk: async () => {
          setCleanupDeleteLoading(true)
          try {
            const applied = await apiFetch('/accounts/delete-unrecoverable', {
              method: 'POST',
              body: JSON.stringify({ ...body, dry_run: false }),
            }) as { deleted: number }
            message.success(`已永久删除 ${applied.deleted} 个可清理账号`)
            setSelectedRowKeys([])
            await load()
          } catch (error) {
            message.error(error instanceof Error ? error.message : '批量清理失败')
            throw error
          } finally {
            setCleanupDeleteLoading(false)
          }
        },
      })
    } catch (error) {
      message.error(error instanceof Error ? error.message : '扫描可删除账号失败')
    } finally {
      setCleanupDeleteLoading(false)
    }
  }

  const handleQualityMark = async (markStatus: string, accountIds?: number[]) => {
    if (currentPlatform !== 'chatgpt') return
    const explicitIds = (accountIds || [])
      .map(Number)
      .filter((value) => Number.isInteger(value) && value > 0)
    const scopedBySelection = !accountIds && selectedRowKeys.length > 0
    const selectedIds = accountIds
      ? explicitIds
      : scopedBySelection
        ? Array.from(selectedRowKeys)
          .map(Number)
          .filter((value) => Number.isInteger(value) && value > 0)
        : []

    if (!accountIds && !scopedBySelection && total === 0) {
      message.warning('当前没有可标记的账号')
      return
    }

    const usingFilter = selectedIds.length === 0
    const body: Record<string, unknown> = {
      account_ids: selectedIds,
      all_filtered: usingFilter,
      mark_status: markStatus,
      email: usingFilter ? search : '',
      status: usingFilter ? joinFilterValues(filterStatus) : '',
      plus_status: usingFilter ? joinFilterValues(filterPlusStatus) : '',
      sms_verified: usingFilter ? joinFilterValues(filterSmsVerified) : '',
      two_factor_status: usingFilter ? joinFilterValues(filterTwoFactorStatus) : '',
      quality_status: usingFilter ? joinFilterValues(filterQualityStatus) : '',
      cleanup_status: usingFilter ? joinFilterValues(filterCleanupStatus) : '',
    }

    setQualityMarkLoading(true)
    try {
      const result = await apiFetch('/accounts/quality-mark', {
        method: 'POST',
        body: JSON.stringify(body),
      }) as { updated: number }
      const actionLabel = markStatus === 'unmarked'
        ? '已清除质量标记'
        : `已标记为${QUALITY_MARK_LABELS[markStatus] || markStatus}`
      message.success(`${actionLabel}：${result.updated} 个账号`)
      setSelectedRowKeys([])
      await load()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '更新质量标记失败')
    } finally {
      setQualityMarkLoading(false)
    }
  }

  const handleSmsVerificationMark = async (verified: boolean) => {
    if (currentPlatform !== 'chatgpt') return
    const selectedIds = selectedRowKeys
      .map(Number)
      .filter((value) => Number.isInteger(value) && value > 0)
    const usingFilter = selectedIds.length === 0

    if (usingFilter && total === 0) {
      message.warning('当前没有可标记的账号')
      return
    }

    const body: Record<string, unknown> = {
      account_ids: selectedIds,
      all_filtered: usingFilter,
      verified,
      email: usingFilter ? search : '',
      status: usingFilter ? joinFilterValues(filterStatus) : '',
      plus_status: usingFilter ? joinFilterValues(filterPlusStatus) : '',
      sms_verified: usingFilter ? joinFilterValues(filterSmsVerified) : '',
      two_factor_status: usingFilter ? joinFilterValues(filterTwoFactorStatus) : '',
      quality_status: usingFilter ? joinFilterValues(filterQualityStatus) : '',
      cleanup_status: usingFilter ? joinFilterValues(filterCleanupStatus) : '',
    }

    setSmsMarkLoading(true)
    try {
      const result = await apiFetch('/accounts/sms-verification-mark', {
        method: 'POST',
        body: JSON.stringify(body),
      }) as { updated: number; unchanged?: number }
      const actionLabel = verified ? '已标记为已接码' : '已清除接码记录'
      const unchanged = Number(result.unchanged || 0)
      message.success(
        `${actionLabel}：${result.updated} 个账号${unchanged > 0 ? `（${unchanged} 个无需变更）` : ''}`,
      )
      setSelectedRowKeys([])
      await load()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '更新接码记录失败')
    } finally {
      setSmsMarkLoading(false)
    }
  }

  const handleAdd = async () => {
    const values = await addForm.validateFields()
    await apiFetch('/accounts', {
      method: 'POST',
      body: JSON.stringify({ ...values, platform: currentPlatform }),
    })
    message.success('添加成功')
    setAddModalOpen(false)
    addForm.resetFields()
    load()
  }

  const handleImport = async () => {
    if (!importText.trim()) return
    setImportLoading(true)
    try {
      // 空行交给后端跳过，保留原始行号，错误提示才能和粘贴内容对得上。
      const lines = importText.split('\n')
      const res = await apiFetch('/accounts/import', {
        method: 'POST',
        body: JSON.stringify({ platform: currentPlatform, lines }),
      }) as {
        created: number
        failed?: number
        errors?: { line: number; message: string }[]
        skipped?: { line: number; email: string; message: string }[]
      }
      const created = Number(res.created || 0)
      const skipped = res.skipped?.length || 0
      const failed = Number(res.failed || 0)
      const summary = `新增 ${created} 个，跳过 ${skipped} 个，失败 ${failed} 个`
      if (created > 0) {
        message.success(`导入完成：${summary}`)
        setImportModalOpen(false)
        setImportText('')
      } else {
        message.warning(`未导入账号：${summary}`)
      }
      const errors = res.errors || []
      const skippedItems = res.skipped || []
      const details = [
        ...errors.slice(0, 20).map((item) => `第 ${item.line} 行：${item.message}`),
        ...skippedItems.slice(0, 20).map((item) => `第 ${item.line} 行 ${item.email}：${item.message}`),
      ]
      if (details.length > 0) {
        Modal.info({
          title: '导入明细',
          content: (
            <pre style={{ margin: 0, whiteSpace: 'pre-wrap', wordBreak: 'break-word', fontSize: 12 }}>
              {details.join('\n')}
              {errors.length > 20 || skippedItems.length > 20 ? '\n（仅显示前 20 条错误和 20 条跳过记录）' : ''}
            </pre>
          ),
        })
      }
      load()
    } catch (e: any) {
      message.error(`导入失败: ${e.message}`)
    } finally {
      setImportLoading(false)
    }
  }

  const handleRegister = async () => {
    const values = await registerForm.validateFields()
    setRegisterLoading(true)
    try {
      const cfg = await apiFetch('/config')
      const executorType = normalizeExecutorForPlatform(currentPlatform, cfg.default_executor)
      const registerExtra = {
        mail_provider: cfg.mail_provider || 'luckmail',
        applemail_base_url: cfg.applemail_base_url,
        applemail_pool_dir: cfg.applemail_pool_dir,
        applemail_pool_file: cfg.applemail_pool_file,
        applemail_mailboxes: cfg.applemail_mailboxes,
        laoudo_auth: cfg.laoudo_auth,
        laoudo_email: cfg.laoudo_email,
        laoudo_account_id: cfg.laoudo_account_id,
        gptmail_base_url: cfg.gptmail_base_url,
        gptmail_api_key: cfg.gptmail_api_key,
        gptmail_domain: cfg.gptmail_domain,
        maliapi_base_url: cfg.maliapi_base_url,
        maliapi_api_key: cfg.maliapi_api_key,
        maliapi_domain: cfg.maliapi_domain,
        maliapi_auto_domain_strategy: cfg.maliapi_auto_domain_strategy,
        yescaptcha_key: cfg.yescaptcha_key,
        moemail_api_url: cfg.moemail_api_url,
        moemail_api_key: cfg.moemail_api_key,
        skymail_api_base: cfg.skymail_api_base,
        skymail_token: cfg.skymail_token,
        skymail_domain: cfg.skymail_domain,
        cloudmail_api_base: cfg.cloudmail_api_base,
        cloudmail_admin_email: cfg.cloudmail_admin_email,
        cloudmail_admin_password: cfg.cloudmail_admin_password,
        cloudmail_domain: cfg.cloudmail_domain,
        cloudmail_subdomain: cfg.cloudmail_subdomain,
        cloudmail_timeout: cfg.cloudmail_timeout,
        duckmail_address: cfg.duckmail_address,
        duckmail_password: cfg.duckmail_password,
        duckmail_api_url: cfg.duckmail_api_url,
        duckmail_provider_url: cfg.duckmail_provider_url,
        duckmail_bearer: cfg.duckmail_bearer,
        freemail_api_url: cfg.freemail_api_url,
        freemail_admin_token: cfg.freemail_admin_token,
        freemail_username: cfg.freemail_username,
        freemail_password: cfg.freemail_password,
        freemail_domain: cfg.freemail_domain,
        cfworker_api_url: cfg.cfworker_api_url,
        cfworker_admin_token: cfg.cfworker_admin_token,
        cfworker_custom_auth: cfg.cfworker_custom_auth,
        cfworker_domain: cfg.cfworker_domain,
        cfworker_subdomain: cfg.cfworker_subdomain,
        cfworker_random_subdomain: parseBooleanConfigValue(cfg.cfworker_random_subdomain),
        cfworker_random_name_subdomain: parseBooleanConfigValue(cfg.cfworker_random_name_subdomain),
        cfworker_fingerprint: cfg.cfworker_fingerprint,
        luckmail_base_url: cfg.luckmail_base_url,
        luckmail_api_key: cfg.luckmail_api_key,
        luckmail_email_type: cfg.luckmail_email_type,
        luckmail_domain: cfg.luckmail_domain,
      }
      const chatgptRegistrationRequestAdapter =
        buildChatGPTRegistrationRequestAdapter(
          currentPlatform,
          chatgptRegistrationMode,
          chatgptRegisterFlow,
          chatgptBind2fa,
        )
      const adaptedRegisterExtra = chatgptRegistrationRequestAdapter
        ? chatgptRegistrationRequestAdapter.extendExtra(registerExtra)
        : registerExtra

      const res = await apiFetch('/tasks/register', {
        method: 'POST',
        body: JSON.stringify({
          platform: currentPlatform,
          count: values.count,
          concurrency: values.concurrency,
          register_retry_times: normalizeRegisterRetryTimes(values.register_retry_times),
          register_delay_seconds: values.register_delay_seconds || 0,
          executor_type: executorType,
          captcha_solver: cfg.default_captcha_solver || 'yescaptcha',
          proxy: null,
          extra: adaptedRegisterExtra,
        }),
      })
      setTaskId(res.task_id)
    } finally {
      setRegisterLoading(false)
    }
  }

  const handleDetailSave = async () => {
    const values = await detailForm.validateFields()
    await apiFetch(`/accounts/${currentAccount.id}`, {
      method: 'PATCH',
      body: JSON.stringify(values),
    })
    message.success('保存成功')
    setDetailModalOpen(false)
    load()
  }

  const showBatchActionResult = (title: string, result: any) => {
    const lines = (result.items || [])
      .filter((item: any) => !item.ok)
      .map((item: any) => `[${item.id || '-'}] ${item.email || '-'}: ${item.message || '失败'}`)

    if (lines.length === 0) return

    Modal.info({
      title,
      width: 760,
      content: (
        <pre
          style={{
            margin: 0,
            maxHeight: 360,
            overflow: 'auto',
            padding: 12,
            borderRadius: 8,
            background: 'var(--bg-subtle)',
            fontSize: 12,
            lineHeight: 1.5,
            whiteSpace: 'pre-wrap',
            wordBreak: 'break-word',
          }}
        >
          {lines.join('\n')}
        </pre>
      ),
    })
  }

  const openTeamInviteList = async (accountIds = selectedRowKeys.map(Number)) => {
    setTeamInviteLoading(true)
    try {
      const result: { emails: string[] } = await apiFetch('/accounts/team-invite-emails', {
        method: 'POST',
        body: JSON.stringify({ account_ids: accountIds }),
      })
      setTeamInviteEmails(result.emails)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '获取邀请邮箱失败')
    } finally {
      setTeamInviteLoading(false)
    }
  }

  const syncTeamInviteWorkspace = async (
    workspace: TeamWorkspaceSummary,
    options: { silent?: boolean } = {},
  ) => {
    const requestId = ++teamInviteRequestRef.current
    setTeamInviteSnapshotError('')
    setTeamInviteSnapshotLoading(true)
    try {
      const result = await apiFetch(
        `/team/workspaces/${workspace.owner_account_id}/sync?workspace_id=${encodeURIComponent(workspace.workspace_id)}`,
        { method: 'POST' },
      ) as TeamWorkspaceSnapshot
      if (requestId !== teamInviteRequestRef.current) return
      setTeamInviteSnapshot(result)
      setTeamInviteWorkspaces((current) => current.map((item) => (
        item.workspace_id === workspace.workspace_id
          ? {
              ...item,
              member_count: result.counts.members,
              pending_count: result.counts.pending_invites,
              capacity: result.capacity,
              checked_at: result.checked_at,
            }
          : item
      )))
      const occupiedIds = new Set(
        [...result.members, ...result.invites]
          .map((item) => Number(item.local_account?.account_id || 0))
          .filter((value) => value > 0),
      )
      setTeamInviteInviteeIds((current) => current.filter(
        (value) => value !== result.owner.account_id && !occupiedIds.has(value),
      ))
      if (!options.silent) {
        if (result.capacity?.status === 'known') {
          message.success('已同步团队人数、邀请和席位')
        } else {
          message.warning('成员已同步，但席位数量暂时不可用')
        }
      }
    } catch (error) {
      if (requestId !== teamInviteRequestRef.current) return
      const detail = error instanceof Error ? error.message : 'Team 同步失败'
      setTeamInviteSnapshotError(detail)
      if (!options.silent) message.error(detail)
    } finally {
      if (requestId === teamInviteRequestRef.current) {
        setTeamInviteSnapshotLoading(false)
      }
    }
  }

  const selectTeamInviteWorkspace = (workspaceId: string) => {
    const workspace = teamInviteWorkspaces.find(
      (item) => item.workspace_id === workspaceId,
    )
    setTeamInviteWorkspaceId(workspaceId)
    setTeamInviteSnapshot(null)
    setTeamInviteSnapshotError('')
    if (workspace) void syncTeamInviteWorkspace(workspace)
  }

  const openTeamInviteModal = async () => {
    const requestId = ++teamInviteOverviewRequestRef.current
    setTeamInviteModalOpen(true)
    setTeamInviteTaskId(null)
    setTeamInviteSnapshot(null)
    setTeamInviteSnapshotError('')
    setTeamInviteInviteeIds(
      selectedRowKeys
        .map(Number)
        .filter((value) => Number.isInteger(value) && value > 0),
    )
    setTeamInviteCandidatesLoading(true)
    try {
      const result = await apiFetch('/team/workspaces') as TeamWorkspaceOverview
      if (requestId !== teamInviteOverviewRequestRef.current) return
      const workspaces = result.workspaces || []
      const candidates = result.candidates || []
      const selectedIds = new Set(selectedRowKeys.map(Number))
      const preferredCandidate = candidates.find((item) => (
        selectedIds.has(Number(item.account_id))
        && Boolean(item.workspace_id)
      ))
      const preferredWorkspace = workspaces.find(
        (item) => item.workspace_id === preferredCandidate?.workspace_id,
      ) || workspaces.find(
        (item) => selectedIds.has(Number(item.owner_account_id)),
      ) || workspaces[0]
      const eligibleIds = new Set(
        candidates
          .filter((item) => item.sms_verified)
          .map((item) => Number(item.account_id)),
      )
      setTeamInviteWorkspaces(workspaces)
      setTeamInviteCandidates(candidates)
      setTeamInviteInviteeIds((current) => current.filter(
        (value) => eligibleIds.has(value),
      ))
      setTeamInviteWorkspaceId(preferredWorkspace?.workspace_id)
      if (preferredWorkspace) {
        void syncTeamInviteWorkspace(preferredWorkspace)
      } else {
        message.warning('没有识别到 Team 工作区，请先在 Team 页面同步工作区')
      }
    } catch (error) {
      if (requestId !== teamInviteOverviewRequestRef.current) return
      message.error(error instanceof Error ? error.message : '加载 Team 工作区失败')
    } finally {
      if (requestId === teamInviteOverviewRequestRef.current) {
        setTeamInviteCandidatesLoading(false)
      }
    }
  }

  const closeTeamInviteModal = () => {
    teamInviteOverviewRequestRef.current += 1
    teamInviteRequestRef.current += 1
    setTeamInviteModalOpen(false)
    setTeamInviteTaskId(null)
    setTeamInviteSnapshot(null)
    setTeamInviteSnapshotLoading(false)
    setTeamInviteSnapshotError('')
  }

  const startTeamInviteTask = async () => {
    const selectedWorkspace = teamInviteWorkspaces.find(
      (item) => item.workspace_id === teamInviteWorkspaceId,
    )
    const adminAccountId = Number(
      teamInviteSnapshot?.owner.account_id
      || selectedWorkspace?.owner_account_id
      || 0,
    )
    const workspaceId = (
      teamInviteSnapshot?.workspace.workspace_id
      || selectedWorkspace?.workspace_id
      || ''
    )
    const role = (
      teamInviteSnapshot?.owner.role
      || teamInviteSnapshot?.workspace.role
      || selectedWorkspace?.role
      || ''
    )
    const memberIds = teamInviteInviteeIds
      .map(Number)
      .filter((value) => (
        Number.isInteger(value) && value > 0 && value !== adminAccountId
      ))
    if (!workspaceId || !adminAccountId) {
      message.warning('请先选择 Team')
      return
    }
    if (!teamRoleCanInvite(role)) {
      message.error('当前 Team 管理员没有邀请权限，请先重新同步工作区')
      return
    }
    if (memberIds.length === 0) {
      message.warning('至少选择一个待邀请成员')
      return
    }

    setTeamInviteStarting(true)
    try {
      const result = await apiFetch('/tasks/team-invite', {
        method: 'POST',
        body: JSON.stringify({
          admin_account_id: adminAccountId,
          workspace_id: workspaceId,
          account_ids: memberIds,
          seat_type: teamInviteSeatType,
          accept_attempts: 3,
          accept_delay_seconds: 2,
        }),
      }) as { task_id: string }
      setTeamInviteTaskId(result.task_id)
      message.success(
        `已开始为 ${memberIds.length} 个账号加入 ${teamInviteSnapshot?.workspace.workspace_name || selectedWorkspace?.workspace_name || 'Team'}`,
      )
    } catch (error) {
      message.error(error instanceof Error ? error.message : '协议邀请入 Team 启动失败')
    } finally {
      setTeamInviteStarting(false)
    }
  }

  const fetchLatestEmailCode = async () => {
    if (!currentAccount?.id) return
    setEmailCodeLoading(true)
    setLatestEmailCode(null)
    try {
      const result = await apiFetch(`/accounts/${currentAccount.id}/email-code`, {
        method: 'POST',
      }) as {
        code: string
        email: string
        provider?: string
        checked_at?: string
      }
      setLatestEmailCode(result)
      message.success('已读取邮箱中的最新验证码')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '查询邮箱验证码失败')
    } finally {
      setEmailCodeLoading(false)
    }
  }

  const handleBatchStatusSync = async (kind: 'probe' | 'remote' | 'plus', scope: 'selected' | 'all') => {
    if (currentPlatform !== 'chatgpt') return

    const loadingKey = `${kind}_${scope}` as typeof statusSyncLoading
    const actionId =
      kind === 'probe' ? 'probe_local_status' : kind === 'plus' ? 'check_plus_trial' : 'sync_cliproxyapi_status'
    const actionLabel =
      kind === 'probe' ? '本地状态同步' : kind === 'plus' ? 'Plus 试用检测' : 'CLIProxyAPI 状态同步'
    const scopeLabel = scope === 'selected' ? '所选账号' : '当前筛选账号'
    const toastKey = `status-sync:${loadingKey}`

    const body: Record<string, unknown> = {
      params: {},
    }

    if (scope === 'selected') {
      const accountIds = Array.from(selectedRowKeys)
        .map((value) => Number(value))
        .filter((value) => Number.isInteger(value) && value > 0)

      if (accountIds.length === 0) {
        message.warning('请先选择要同步的账号')
        return
      }
      body.account_ids = accountIds
    } else {
      body.all_filtered = true
      if (search) body.email = search
      if (filterStatus.length) body.status = joinFilterValues(filterStatus)
      if (filterPlusStatus.length) body.plus_status = joinFilterValues(filterPlusStatus)
      if (filterSmsVerified.length) body.sms_verified = joinFilterValues(filterSmsVerified)
      if (filterTwoFactorStatus.length) body.two_factor_status = joinFilterValues(filterTwoFactorStatus)
      if (filterQualityStatus.length) body.quality_status = joinFilterValues(filterQualityStatus)
      if (filterCleanupStatus.length) body.cleanup_status = joinFilterValues(filterCleanupStatus)
    }

    setStatusSyncLoading(loadingKey)
    message.loading({ content: `${scopeLabel}${actionLabel}进行中...`, key: toastKey, duration: 0 })
    try {
      const result = await apiFetch(`/actions/${currentPlatform}/${actionId}/batch`, {
        method: 'POST',
        body: JSON.stringify(body),
      })

      if (!result.total) {
        message.info({ content: '没有可处理的账号', key: toastKey })
      } else if (!result.failed) {
        message.success({ content: `${scopeLabel}${actionLabel}完成：成功 ${result.success} / ${result.total}`, key: toastKey })
      } else if (!result.success) {
        message.error({ content: `${scopeLabel}${actionLabel}失败：成功 ${result.success} / ${result.total}`, key: toastKey })
      } else {
        message.warning({ content: `${scopeLabel}${actionLabel}部分完成：成功 ${result.success} / ${result.total}`, key: toastKey })
      }

      showBatchActionResult(`${scopeLabel}${actionLabel}结果`, result)
      await load()
    } catch (e: any) {
      message.error({ content: `${actionLabel}失败: ${e.message}`, key: toastKey })
    } finally {
      setStatusSyncLoading('')
    }
  }

  const handleBatchUpload = async (actionId: BatchUploadActionId, scope: 'selected' | 'all') => {
    const action = BATCH_UPLOAD_ACTIONS.find((item) => item.id === actionId)
    if (!action) return

    const toastKey = `batch-upload:${actionId}:${scope}`
    const scopeLabel = scope === 'selected' ? '所选账号' : '当前筛选账号'

    const body: Record<string, unknown> = {
      params: {},
    }

    if (scope === 'selected') {
      const accountIds = Array.from(selectedRowKeys)
        .map((value) => Number(value))
        .filter((value) => Number.isInteger(value) && value > 0)

      if (accountIds.length === 0) {
        message.warning(`请先选择要${action.label}的账号`)
        return
      }
      body.account_ids = accountIds
    } else {
      body.all_filtered = true
      if (search) body.email = search
      if (filterStatus.length) body.status = joinFilterValues(filterStatus)
      if (filterPlusStatus.length) body.plus_status = joinFilterValues(filterPlusStatus)
      if (filterSmsVerified.length) body.sms_verified = joinFilterValues(filterSmsVerified)
      if (filterTwoFactorStatus.length) body.two_factor_status = joinFilterValues(filterTwoFactorStatus)
      if (filterQualityStatus.length) body.quality_status = joinFilterValues(filterQualityStatus)
      if (filterCleanupStatus.length) body.cleanup_status = joinFilterValues(filterCleanupStatus)
    }

    setBatchUploadLoading(`${actionId}_${scope}`)
    message.loading({ content: `${scopeLabel}${action.label}进行中...`, key: toastKey, duration: 0 })
    try {
      const result = await apiFetch(`/actions/${currentPlatform}/${actionId}/batch`, {
        method: 'POST',
        body: JSON.stringify(body),
      })

      if (!result.total) {
        message.info({ content: '没有可处理的账号', key: toastKey })
      } else if (!result.failed) {
        message.success({ content: `${scopeLabel}${action.label}完成：成功 ${result.success} / ${result.total}`, key: toastKey })
      } else if (!result.success) {
        message.error({ content: `${scopeLabel}${action.label}失败：成功 ${result.success} / ${result.total}`, key: toastKey })
      } else {
        message.warning({ content: `${scopeLabel}${action.label}部分完成：成功 ${result.success} / ${result.total}`, key: toastKey })
      }

      showBatchActionResult(`${scopeLabel}${action.label}结果`, result)
      await load()
    } catch (e: any) {
      message.error({ content: `${action.label}失败: ${e.message}`, key: toastKey })
    } finally {
      setBatchUploadLoading('')
    }
  }

  const missingRtCount = accounts.filter((item) => !getRefreshToken(item)).length
  const missing2faCount = accounts.filter((item) => item.twoFactorState === 'unbound').length

  const handleBackfillRt = async () => {
    const values = await backfillRtForm.validateFields()
    const scope = selectedRowKeys.length > 0 ? 'selected' : 'all'

    const body: Record<string, unknown> = {
      only_missing_rt: values.only_missing_rt !== false,
      allow_login: values.allow_login !== false,
      concurrency: Number(values.concurrency) || 1,
      delay_seconds: Number(values.delay_seconds) || 0,
    }

    if (scope === 'selected') {
      body.account_ids = Array.from(selectedRowKeys)
        .map((value) => Number(value))
        .filter((value) => Number.isInteger(value) && value > 0)
    } else {
      body.all_filtered = true
      if (search) body.email = search
      if (filterStatus.length) body.status = joinFilterValues(filterStatus)
      if (filterPlusStatus.length) body.plus_status = joinFilterValues(filterPlusStatus)
      if (filterSmsVerified.length) body.sms_verified = joinFilterValues(filterSmsVerified)
      if (filterTwoFactorStatus.length) body.two_factor_status = joinFilterValues(filterTwoFactorStatus)
      if (filterQualityStatus.length) body.quality_status = joinFilterValues(filterQualityStatus)
      if (filterCleanupStatus.length) body.cleanup_status = joinFilterValues(filterCleanupStatus)
    }

    setBackfillRtLoading(true)
    try {
      const result = await apiFetch('/tasks/backfill-rt', {
        method: 'POST',
        body: JSON.stringify(body),
      })
      setBackfillRtTaskId(result.task_id)
      message.success(`已开始给 ${result.total} 个账号补 RT`)
    } catch (e) {
      message.error(`补 RT 启动失败: ${e instanceof Error ? e.message : String(e)}`)
    } finally {
      setBackfillRtLoading(false)
    }
  }

  const closeBackfillRtModal = () => {
    setBackfillRtModalOpen(false)
    setBackfillRtTaskId(null)
    backfillRtForm.resetFields()
  }

  const handleCcfpCheck = async () => {
    const values = await ccfpForm.validateFields()
    const selectedIds = Array.from(selectedRowKeys)
      .map((value) => Number(value))
      .filter((value) => Number.isInteger(value) && value > 0)
    const body: Record<string, unknown> = {
      model: String(values.model || '').trim(),
      level: values.level || 'quick',
      concurrency: Number(values.concurrency) || 1,
      delay_seconds: Number(values.delay_seconds) || 0,
      auto_mark_questionable: values.auto_mark_questionable === true,
    }
    if (selectedIds.length > 0) {
      body.account_ids = selectedIds
    } else {
      body.all_filtered = true
      if (search) body.email = search
      if (filterStatus.length) body.status = joinFilterValues(filterStatus)
      if (filterPlusStatus.length) body.plus_status = joinFilterValues(filterPlusStatus)
      if (filterSmsVerified.length) body.sms_verified = joinFilterValues(filterSmsVerified)
      if (filterTwoFactorStatus.length) body.two_factor_status = joinFilterValues(filterTwoFactorStatus)
      if (filterQualityStatus.length) body.quality_status = joinFilterValues(filterQualityStatus)
      if (filterCleanupStatus.length) body.cleanup_status = joinFilterValues(filterCleanupStatus)
    }

    setCcfpLoading(true)
    try {
      const result = await apiFetch('/tasks/ccfp-check', {
        method: 'POST',
        body: JSON.stringify(body),
      }) as { task_id: string; total: number }
      setCcfpTaskId(result.task_id)
      message.success(`已开始检测 ${result.total} 个账号`)
    } catch (error) {
      message.error(`CCFP 检测启动失败: ${error instanceof Error ? error.message : String(error)}`)
    } finally {
      setCcfpLoading(false)
    }
  }

  const closeCcfpModal = () => {
    setCcfpModalOpen(false)
    setCcfpTaskId(null)
    setCcfpLoading(false)
    ccfpForm.resetFields()
  }

  const handleBind2fa = async () => {
    const selectedIds = Array.from(selectedRowKeys)
      .map((value) => Number(value))
      .filter((value) => Number.isInteger(value) && value > 0)
    if (selectedIds.length === 0) {
      message.warning('请先勾选要绑定 2FA 的账号')
      return
    }

    const values = await bind2faForm.validateFields()
    setBind2faLoading(true)
    try {
      const result = await apiFetch('/tasks/bind-2fa', {
        method: 'POST',
        body: JSON.stringify({
          account_ids: selectedIds,
          only_missing_2fa: true,
          allow_login: values.allow_login !== false,
          concurrency: Number(values.concurrency) || 1,
          delay_seconds: Number(values.delay_seconds) || 0,
        }),
      }) as { task_id: string; total: number }
      setBind2faTaskId(result.task_id)
      message.success(`已开始为 ${result.total} 个未绑定账号绑定 2FA`)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '批量绑定 2FA 启动失败')
    } finally {
      setBind2faLoading(false)
    }
  }

  const closeBind2faModal = () => {
    setBind2faModalOpen(false)
    setBind2faTaskId(null)
    bind2faForm.resetFields()
  }

  const openRotate2faModal = () => {
    const selectedIds = new Set(
      selectedRowKeys
        .map((value) => Number(value))
        .filter((value) => Number.isInteger(value) && value > 0),
    )
    const selectedAccounts = accounts.filter((account) => selectedIds.has(Number(account.id)))
    if (selectedAccounts.length !== selectedIds.size) {
      message.warning('所选账号中包含非当前页记录，请在本页重新勾选后再换绑 2FA')
      return
    }

    const eligibleAccounts = selectedAccounts.filter((account) => Boolean(account.totpSecret))
    if (eligibleAccounts.length === 0) {
      message.warning('所选账号都没有已保存的旧 TOTP 密钥，无法换绑')
      return
    }

    setRotate2faAccountIds(eligibleAccounts.map((account) => Number(account.id)))
    setRotate2faIgnoredCount(selectedAccounts.length - eligibleAccounts.length)
    setRotate2faTaskId(null)
    setRotate2faModalOpen(true)
  }

  const handleRotate2fa = async () => {
    if (rotate2faAccountIds.length === 0) {
      message.warning('没有可换绑的账号')
      return
    }
    const values = await rotate2faForm.validateFields()
    setRotate2faLoading(true)
    try {
      const result = await apiFetch('/tasks/bind-2fa', {
        method: 'POST',
        body: JSON.stringify({
          account_ids: rotate2faAccountIds,
          replace_existing: true,
          only_missing_2fa: false,
          allow_login: values.allow_login !== false,
          concurrency: Number(values.concurrency) || 1,
          delay_seconds: Number(values.delay_seconds) || 0,
        }),
      }) as { task_id: string; total: number }
      setRotate2faTaskId(result.task_id)
      message.success(`已开始为 ${result.total} 个账号换绑 2FA`)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '批量换绑 2FA 启动失败')
    } finally {
      setRotate2faLoading(false)
    }
  }

  const closeRotate2faModal = () => {
    setRotate2faModalOpen(false)
    setRotate2faTaskId(null)
    setRotate2faAccountIds([])
    setRotate2faIgnoredCount(0)
    rotate2faForm.resetFields()
  }

  const handleChatGPTLogin = async () => {
    const values = await loginForm.validateFields()
    const scope = selectedRowKeys.length > 0 ? 'selected' : 'all'
    const body: Record<string, unknown> = {
      only_missing_login: values.only_missing_login !== false,
      concurrency: Number(values.concurrency) || 1,
      delay_seconds: Number(values.delay_seconds) || 0,
    }
    if (scope === 'selected') {
      body.account_ids = Array.from(selectedRowKeys)
        .map((value) => Number(value))
        .filter((value) => Number.isInteger(value) && value > 0)
    } else {
      body.all_filtered = true
      if (search) body.email = search
      if (filterStatus.length) body.status = joinFilterValues(filterStatus)
      if (filterPlusStatus.length) body.plus_status = joinFilterValues(filterPlusStatus)
      if (filterSmsVerified.length) body.sms_verified = joinFilterValues(filterSmsVerified)
      if (filterTwoFactorStatus.length) body.two_factor_status = joinFilterValues(filterTwoFactorStatus)
      if (filterQualityStatus.length) body.quality_status = joinFilterValues(filterQualityStatus)
      if (filterCleanupStatus.length) body.cleanup_status = joinFilterValues(filterCleanupStatus)
    }

    setLoginLoading(true)
    try {
      const result = await apiFetch('/tasks/chatgpt-login', {
        method: 'POST',
        body: JSON.stringify(body),
      }) as { task_id: string; total: number }
      setLoginTaskId(result.task_id)
      message.success(`已开始登录 ${result.total} 个账号`)
    } catch (e) {
      message.error(`登录任务启动失败: ${e instanceof Error ? e.message : String(e)}`)
    } finally {
      setLoginLoading(false)
    }
  }

  const closeLoginModal = () => {
    setLoginModalOpen(false)
    setLoginTaskId(null)
    loginForm.resetFields()
  }

  const getStatusSyncScope = (): 'selected' | 'all' => (selectedRowKeys.length > 0 ? 'selected' : 'all')

  const getBatchUploadScope = (): 'selected' | 'all' => (selectedRowKeys.length > 0 ? 'selected' : 'all')

  const isChatgptPlatform = currentPlatform === 'chatgpt'
  const selectedRotatableCount = accounts.filter((account) =>
    selectedRowKeys.some((value) => Number(value) === Number(account.id))
    && Boolean(account.totpSecret),
  ).length
  const hasUploadCpaAction = platformActions.some((item) => item?.id === 'upload_cpa')
  const batchUploadActions = BATCH_UPLOAD_ACTIONS.filter((action) =>
    platformActions.some((item) => item?.id === action.id),
  )
  const monospaceStyle: React.CSSProperties = {
    fontFamily: 'SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace',
    fontSize: 11,
  }
  const secondaryTextStyle: React.CSSProperties = {
    fontSize: 11,
    color: token.colorTextSecondary,
  }
  const cellStackStyle: React.CSSProperties = {
    display: 'flex',
    flexDirection: 'column',
    gap: 3,
    minWidth: 0,
  }
  // 复制按钮紧跟在截断后的密文右边，别被超长 token 顶到列的最右侧。
  const secretCellStyle: React.CSSProperties = {
    display: 'flex',
    alignItems: 'center',
    gap: 4,
    minWidth: 0,
  }
  const secretPreviewStyle: React.CSSProperties = {
    ...monospaceStyle,
    flex: 1,
    minWidth: 0,
    filter: 'blur(4px)',
    whiteSpace: 'nowrap',
    overflow: 'hidden',
    textOverflow: 'ellipsis',
    opacity: 0.9,
  }
  const columns: any[] = [
    {
      title: '邮箱',
      dataIndex: 'email',
      key: 'email',
      width: 250,
      fixed: 'left',
      render: (text: string, record: any) => (
        <div style={cellStackStyle}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
            <Text
              style={{ ...monospaceStyle, flex: 1, minWidth: 0, whiteSpace: 'nowrap' }}
              ellipsis={{ tooltip: text }}
            >
              {text}
            </Text>
            <Button type="text" size="small" icon={<CopyOutlined />} onClick={() => copyText(text)} />
          </div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 4, minWidth: 0 }}>
            <Text type="secondary" style={secondaryTextStyle} ellipsis={{ tooltip: record.user_id || `账号 #${record.id}` }}>
              {record.user_id ? `UID: ${record.user_id}` : `账号 #${record.id}`}
            </Text>
            {record.webPoolOnly ? <Tag color="cyan" style={{ marginInlineEnd: 0 }}>Web 注册来源</Tag> : null}
          </div>
        </div>
      ),
    },
    {
      title: '密码',
      dataIndex: 'password',
      key: 'password',
      width: 150,
      render: (text: string) => (
        <div style={secretCellStyle}>
          <Text style={secretPreviewStyle} title={text}>
            {text}
          </Text>
          <Button type="text" size="small" icon={<CopyOutlined />} onClick={() => copyText(text)} />
        </div>
      ),
    },
    {
      title: 'RT',
      key: 'refresh_token',
      width: 150,
      render: (_: any, record: any) => {
        const rt = getRefreshToken(record)
        if (!rt) return <span style={{ color: 'var(--text-muted)' }}>-</span>
        return (
          <div style={secretCellStyle}>
            <Text style={{ ...secretPreviewStyle, fontSize: 11 }} title={rt}>
              {rt}
            </Text>
            <Button type="text" size="small" icon={<CopyOutlined />} onClick={() => copyText(rt)} />
          </div>
        )
      },
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      width: 110,
      render: (status: string, record: any) => {
        const displayStatus =
          status === 'invalid' && ['openai_deleted', 'marked'].includes(record.cleanupStatus)
            ? 'deleted'
            : status
        return (
          <Tag color={STATUS_COLORS[displayStatus] || 'default'} title={status}>
            {STATUS_LABELS[displayStatus] || displayStatus}
          </Tag>
        )
      },
    },
    {
      title: '接码记录',
      key: 'sms_verification',
      width: 130,
      render: (_: unknown, record: { smsVerification?: SmsVerification }) => {
        const meta = smsVerificationMeta(record.smsVerification)
        return <Tag color={meta.color} title={meta.title}>{meta.label}</Tag>
      },
    },
  ]

  if (isChatgptPlatform) {
    const statusColumnIndex = columns.findIndex((column) => column.key === 'status')
    columns.splice(statusColumnIndex + 1, 0, {
      title: '能否删除',
      key: 'cleanup_status',
      width: 132,
      render: (_: unknown, record: any) => {
        const meta = cleanupStatusMeta(record.cleanupStatus)
        return (
          <Tag
            color={meta.color}
            style={{ marginInlineEnd: 0 }}
            title={record.cleanupReason || '没有足够的登录或探测记录'}
          >
            {meta.label}
          </Tag>
        )
      },
    })
    columns.splice(1, 0, {
      title: '套餐 / Plus / Team',
      key: 'plus_check',
      width: 190,
      fixed: 'left',
      render: (_: unknown, record: PlanRecord) => {
        const check = record.plusCheck || {}
        const meta = accountPlanMeta(record)
        const team = record.chatgptTeam || {}
        const checkedAt = formatSyncTime(team.checked_at || check.checked_at)
        const workspace = String(team.workspace_name || check.workspace_name || check.workspace_account_id || '').trim()
        const detail = [workspace, checkedAt].filter(Boolean).join(' · ')
        const planSummary = [meta.label, detail].filter(Boolean).join(' · ')
        return (
          <div
            title={planSummary}
            style={{ display: 'flex', alignItems: 'center', gap: 4, minWidth: 0 }}
          >
            <Tag color={meta.color} style={{ marginInlineEnd: 0 }}>{meta.label}</Tag>
            {detail ? (
              <Text
                type="secondary"
                ellipsis={{ tooltip: planSummary }}
                style={{ ...secondaryTextStyle, flex: 1, minWidth: 0 }}
              >
                {detail}
              </Text>
            ) : null}
          </div>
        )
      },
    })
    columns.splice(2, 0, {
      title: '质量',
      key: 'quality_mark',
      width: 108,
      fixed: 'left',
      render: (_: unknown, record: any) => {
        const meta = qualityMarkMeta(record.qualityStatus)
        return (
          <Dropdown
            trigger={['click']}
            menu={{
              items: QUALITY_MARK_ACTIONS,
              onClick: ({ key }) => handleQualityMark(key, [Number(record.id)]),
            }}
          >
            <Tag
              color={meta.color}
              style={{ cursor: 'pointer', marginInlineEnd: 0 }}
              title={
                record.ccfpCheck && record.ccfpCheck.score != null
                  ? `点击标记降智 / 限流状态 · CCFP ${record.ccfpCheck.verdict || ''} ${record.ccfpCheck.score}/100`
                  : '点击标记降智 / 限流状态'
              }
            >
              {meta.label}
            </Tag>
          </Dropdown>
        )
      },
    })
    columns.push(
      {
        title: 'RT 测活',
        key: 'rt_probe',
        width: 150,
        render: (_: unknown, record: { chatgptLocal?: AccountProbe; extra_json?: string }) => {
          const meta = rtProbeMeta(record.chatgptLocal, Boolean(getRefreshToken(record)))
          const probeMessage = record.chatgptLocal?.codex?.message || record.chatgptLocal?.auth?.message
          return <Tag color={meta.color} title={meta.title || probeMessage}>{meta.label}</Tag>
        },
      },
      {
        title: '本地状态',
        key: 'chatgpt_local_state',
        width: 320,
        render: (_: any, record: any) => {
          const auth = record.chatgptLocal?.auth || {}
          const codex = record.chatgptLocal?.codex || {}
          const cpaSync = record.cpaSync || {}
          const sub2apiSync = record.sub2apiSync || {}
          const authMeta = authStateMeta(auth.state)
          const codexMeta = codexStateMeta(codex.state)
          const cpaMeta = uploadSyncMeta(cpaSync)
          const sub2apiMeta = uploadSyncMeta(sub2apiSync)
          const smsMeta = smsVerificationMeta(record.smsVerification)
          const hasRefreshToken = Boolean(getRefreshToken(record))
          const rotation = record.twoFactorRotation || {}
          const rotationStatus = String(rotation.status || '')
          const candidateSecret = String(rotation.candidate_secret || '')
          const twoFactorLabel = record.twoFactorBound
            ? '2FA 已绑'
            : record.totpSecret
              ? '2FA 未确认'
              : '2FA 未绑'
          const statusSummary = [
            record.webPoolOnly ? 'Web 注册来源' : '',
            authMeta.label,
            `Codex ${codexMeta.label}`,
            hasRefreshToken ? '有 RT' : '无 RT',
            smsMeta.label,
            `CPA ${cpaMeta.label}`,
            `Sub2API ${sub2apiMeta.label}`,
            twoFactorLabel,
            rotationStatus === 'completed' ? '2FA 已换绑' : '',
            rotationStatus === 'pending_activation' ? '2FA 换绑待确认' : '',
            rotationStatus === 'failed_before_activation' ? '2FA 换绑失败' : '',
          ].filter(Boolean).join(' · ')

          return (
            <div
              style={{
                display: 'flex',
                flexDirection: 'column',
                gap: 2,
                maxHeight: 38,
                overflow: 'hidden',
              }}
              title={statusSummary}
            >
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 3 }}>
                {record.webPoolOnly ? <WebPoolSyncSummary sync={record.webPoolSync} compact /> : null}
                <Tag color={authMeta.color}>{authMeta.label}</Tag>
                <Tag color={codexMeta.color}>Codex {codexMeta.label}</Tag>
                {record.webPoolOnly ? <Tag>{hasRefreshToken ? '有 RT' : '无 RT'}</Tag> : null}
              </div>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 3 }}>
                {record.webPoolOnly ? <Tag color={smsMeta.color}>{smsMeta.label}</Tag> : null}
                <Tag color={cpaMeta.color} title={uploadSyncTitle('CPA', cpaSync)}>
                  CPA {cpaMeta.label}
                </Tag>
                <Tag color={sub2apiMeta.color} title={uploadSyncTitle('Sub2API', sub2apiSync)}>
                  Sub2API {sub2apiMeta.label}
                </Tag>
                {record.twoFactorBound && record.totpSecret ? (
                  <Tag
                    color="purple"
                    title="点击复制 TOTP 密钥，可直接导入验证器"
                    style={{ cursor: 'pointer', marginInlineEnd: 0 }}
                    onClick={() => copySecret('2FA 密钥', record.totpSecret)}
                  >
                    <Space size={4}>
                      2FA 已绑
                      <CopyOutlined />
                    </Space>
                  </Tag>
                ) : record.twoFactorBound ? (
                  <Tag color="purple">2FA 已绑</Tag>
                ) : record.totpSecret ? (
                  <Tag color="orange" title="已保存 TOTP 密钥，启用状态未确认">2FA 未确认</Tag>
                ) : (
                  <Tag color="default">2FA 未绑</Tag>
                )}
                {rotationStatus === 'completed' ? (
                  <Tag color="success">2FA 已换绑</Tag>
                ) : null}
                {rotationStatus === 'pending_activation' && candidateSecret ? (
                  <Tag
                    color="warning"
                    title="点击复制候选新密钥；激活结果需要用 ChatGPT 登录核验"
                    style={{ cursor: 'pointer', marginInlineEnd: 0 }}
                    onClick={() => copySecret('候选 2FA 密钥', candidateSecret)}
                  >
                    <Space size={4}>
                      2FA 换绑待确认
                      <CopyOutlined />
                    </Space>
                  </Tag>
                ) : null}
                {rotationStatus === 'failed_before_activation' ? (
                  <Tag color="error" title={String(rotation.message || '')}>2FA 换绑失败</Tag>
                ) : null}
              </div>
            </div>
          )
        },
      },
    )
  } else {
    if (hasUploadCpaAction) {
      columns.push({
        title: 'CPA',
        key: 'cpa_sync',
        width: 120,
        render: (_: any, record: any) => {
          const cpaMeta = uploadSyncMeta(record.cpaSync || {})
          return (
            <Tag color={cpaMeta.color} title={uploadSyncTitle('CPA', record.cpaSync || {})}>
              {cpaMeta.label}
            </Tag>
          )
        },
      })
    }

    columns.push(
      {
        title: '地区',
        dataIndex: 'region',
        key: 'region',
        width: 100,
        render: (text: string) => text || '-',
      },
      {
        title: '试用链接',
        dataIndex: 'cashier_url',
        key: 'cashier_url',
        width: 120,
        render: (url: string) =>
          url ? (
            <Space size={0}>
              <Button type="text" size="small" icon={<CopyOutlined />} onClick={() => copyText(url)} />
              <Button type="text" size="small" icon={<LinkOutlined />} onClick={() => window.open(url, '_blank')} />
            </Space>
          ) : (
            '-'
          ),
      },
    )
  }

  columns.push(
    {
      title: '注册时间',
      dataIndex: 'created_at',
      key: 'created_at',
      width: 132,
      render: (text: string) => {
        const formatted = formatCreatedAt(text)
        return (
          <div style={cellStackStyle}>
            <Text style={{ fontSize: 13 }}>{formatted.date}</Text>
            {formatted.time ? <Text type="secondary" style={secondaryTextStyle}>{formatted.time}</Text> : null}
          </div>
        )
      },
    },
    {
      title: '操作',
      key: 'action',
      width: 120,
      fixed: isChatgptPlatform ? 'right' : undefined,
      render: (_: any, record: any) => (
        <Space size={4} wrap>
          <Button type="link" size="small" onClick={() => { setCurrentAccount(record); setDetailModalOpen(true); }}>
            详情
          </Button>
          <Popconfirm
            title="确认删除该账号吗？"
            onConfirm={() => handleDelete(record.id)}
            okText="删除"
            cancelText="取消"
            okButtonProps={{ danger: true }}
          >
            <Button type="link" size="small" danger>
              删除
            </Button>
          </Popconfirm>
          <ActionMenu acc={record} onRefresh={load} actions={platformActions} />
        </Space>
      ),
    },
  )

  const statusSyncMenuItems: MenuProps['items'] = [
    {
      key: `probe:${getStatusSyncScope()}`,
      label:
        getStatusSyncScope() === 'selected'
          ? `同步所选本地状态 (${selectedRowKeys.length})`
          : `同步当前筛选本地状态 (${total})`,
      disabled: getStatusSyncScope() === 'selected' ? selectedRowKeys.length === 0 : total === 0,
    },
    {
      key: `plus:${getStatusSyncScope()}`,
      label:
        getStatusSyncScope() === 'selected'
          ? `检测所选 Plus 试用资格 (${selectedRowKeys.length})`
          : `检测当前筛选 Plus 试用资格 (${total})`,
      disabled: getStatusSyncScope() === 'selected' ? selectedRowKeys.length === 0 : total === 0,
    },
    {
      key: `remote:${getStatusSyncScope()}`,
      label:
        getStatusSyncScope() === 'selected'
          ? `同步所选 CLIProxyAPI 状态 (${selectedRowKeys.length})`
          : `同步当前筛选 CLIProxyAPI 状态 (${total})`,
      disabled: getStatusSyncScope() === 'selected' ? selectedRowKeys.length === 0 : total === 0,
    },
  ]

  const batchUploadScope = getBatchUploadScope()
  const batchUploadCount = batchUploadScope === 'selected' ? selectedRowKeys.length : total
  const batchUploadMenuItems: MenuProps['items'] = batchUploadActions.map((action) => ({
    key: action.id,
    label: action.label,
    disabled: batchUploadCount === 0 || batchUploadLoading !== '',
  }))

  const teamInviteSelectedWorkspace = teamInviteWorkspaces.find(
    (item) => item.workspace_id === teamInviteWorkspaceId,
  )
  const teamInviteCapacity = (
    teamInviteSnapshot?.capacity
    || teamInviteSelectedWorkspace?.capacity
  )
  const teamInviteCapacityState = teamCapacityMeta(teamInviteCapacity)
  const teamInviteMemberCount = (
    teamInviteSnapshot?.counts.members
    ?? teamInviteSelectedWorkspace?.member_count
  )
  const teamInvitePendingCount = (
    teamInviteSnapshot?.counts.pending_invites
    ?? teamInviteSelectedWorkspace?.pending_count
  )
  const teamInviteOwnerRole = (
    teamInviteSnapshot?.owner.role
    || teamInviteSnapshot?.workspace.role
    || teamInviteSelectedWorkspace?.role
    || ''
  )
  const teamInviteCanStart = Boolean(
    teamInviteSelectedWorkspace?.workspace_id
    && teamRoleCanInvite(teamInviteOwnerRole)
    && teamInviteInviteeIds.length > 0,
  )

  return (
    <div className="admin-page admin-list-page accounts-compact-page">
      <Card className="admin-panel admin-list-controls accounts-controls">
      <div className="admin-compact-toolbar">
        <div className="admin-filter-group accounts-filter-bar">
          <Input.Search
            placeholder="搜索邮箱..."
            allowClear
            onSearch={(v) => { setPage(1); setSearch(v) }}
            style={{ width: 220 }}
          />
          <AccountFilterBar key={currentPlatform} state={filterState} onChange={changeFilters} />
        </div>
        <Space size={6} className="accounts-count">
          <Text type="secondary" style={{ fontSize: 11 }}>共 {total} 个账号</Text>
          <Button
            size="small"
            icon={<ReloadOutlined spin={loading} />}
            onClick={load}
            aria-label="刷新账号"
            title="刷新账号"
          />
        </Space>
      </div>
      <div className="admin-save-bar">
        {selectedRowKeys.length > 0 ? (
          <Text type="success" style={{ fontSize: 11 }}>已选 {selectedRowKeys.length} 个账号</Text>
        ) : createdAtStart || createdAtEnd ? (
          <Text type="warning" style={{ fontSize: 11 }}>注册时间仅用于列表和导出，批量操作请先勾选账号</Text>
        ) : (
          <Text type="secondary" style={{ fontSize: 11 }}>未勾选时按当前筛选范围</Text>
        )}
        <Space wrap className="admin-action-group">
          {isChatgptPlatform ? (
            <Button
              type="primary"
              ghost
              icon={<TeamOutlined />}
              onClick={openTeamInviteModal}
              title="选择 Team，查看人数与席位并邀请成员"
            >
              协议邀请入 Team
            </Button>
          ) : null}
          {currentPlatform === 'chatgpt' && (
            <Dropdown
              trigger={['click']}
              menu={{
                items: statusSyncMenuItems,
                onClick: ({ key }) => {
                  const [kind, scope] = String(key).split(':') as [
                    'probe' | 'remote' | 'plus',
                    'selected' | 'all',
                  ]
                  handleBatchStatusSync(kind, scope)
                },
              }}
            >
              <Button
                icon={<SyncOutlined />}
                loading={statusSyncLoading !== ''}
                disabled={total === 0}
              >
                状态同步
              </Button>
            </Dropdown>
          )}
          {currentPlatform === 'chatgpt' && (
            // 备注：把常用的 RT 测活直接露出，范围沿用当前勾选或筛选结果。
            <Button
              icon={<SyncOutlined />}
              loading={statusSyncLoading === `probe_${getStatusSyncScope()}`}
              disabled={total === 0}
              onClick={() => handleBatchStatusSync('probe', getStatusSyncScope())}
            >
              RT 测活
            </Button>
          )}
          {currentPlatform === 'chatgpt' && (
            <Button
              icon={<KeyOutlined />}
              onClick={() => {
                setLoginTaskId(null)
                setLoginModalOpen(true)
              }}
              disabled={total === 0}
            >
              {selectedRowKeys.length > 0 ? `密码 + 2FA 登录 (${selectedRowKeys.length})` : '密码 + 2FA 登录'}
            </Button>
          )}
          {currentPlatform === 'chatgpt' && (
            <Button
              icon={<KeyOutlined />}
              onClick={() => setBackfillRtModalOpen(true)}
              disabled={total === 0}
            >
              {selectedRowKeys.length > 0 ? `补 RT (${selectedRowKeys.length})` : '补 RT'}
            </Button>
          )}
          {currentPlatform === 'chatgpt' && (
            <Button
              icon={<KeyOutlined />}
              onClick={() => {
                setBind2faTaskId(null)
                setBind2faModalOpen(true)
              }}
              disabled={selectedRowKeys.length === 0}
            >
              {selectedRowKeys.length > 0 ? `绑定 2FA (${selectedRowKeys.length})` : '绑定 2FA'}
            </Button>
          )}
          {currentPlatform === 'chatgpt' && (
            <Button
              icon={<SafetyCertificateOutlined />}
              onClick={openRotate2faModal}
              disabled={selectedRotatableCount === 0}
              title="仅处理当前勾选中已有旧 TOTP 密钥的账号"
            >
              换绑 2FA{selectedRotatableCount > 0 ? ` (${selectedRotatableCount})` : ''}
            </Button>
          )}
          {isChatgptPlatform && batchUploadMenuItems.length > 0 && (
            <Dropdown
              trigger={['click']}
              menu={{
                items: batchUploadMenuItems,
                onClick: ({ key }) => {
                  const action = BATCH_UPLOAD_ACTIONS.find((item) => item.id === key)
                  if (!action) return
                  const scopeLabel = batchUploadScope === 'selected' ? `所选 ${batchUploadCount} 个账号` : `当前筛选 ${batchUploadCount} 个账号`
                  Modal.confirm({
                    title: `确认${scopeLabel}${action.label}？`,
                    content: '批量操作将逐个执行，并在完成后显示失败明细。',
                    okText: '确认',
                    cancelText: '取消',
                    onOk: () => handleBatchUpload(action.id, batchUploadScope),
                  })
                },
              }}
            >
              <Button
                icon={<UploadOutlined />}
                loading={batchUploadLoading !== ''}
                disabled={batchUploadCount === 0}
              >
                {batchUploadScope === 'selected' ? `上传 (${batchUploadCount})` : '上传'}
              </Button>
            </Dropdown>
          )}
          {!isChatgptPlatform && hasUploadCpaAction && (
            <Popconfirm
              title={
                getBatchUploadScope() === 'selected'
                  ? `确认上传所选 ${selectedRowKeys.length} 个账号到 CPA？`
                  : `确认上传当前筛选范围内 ${total} 个账号到 CPA？`
              }
              onConfirm={() => handleBatchUpload('upload_cpa', getBatchUploadScope())}
              okText="确认"
              cancelText="取消"
            >
              <Button
                loading={batchUploadLoading === 'upload_cpa_selected' || batchUploadLoading === 'upload_cpa_all'}
                icon={<UploadOutlined />}
                disabled={getBatchUploadScope() === 'selected' ? selectedRowKeys.length === 0 : total === 0}
              >
                {getBatchUploadScope() === 'selected' ? `上传所选 CPA (${selectedRowKeys.length})` : `上传筛选 CPA (${total})`}
              </Button>
            </Popconfirm>
          )}
          {currentPlatform === 'chatgpt' && (
            <Dropdown
              trigger={['click']}
              menu={{
                items: QUALITY_MARK_ACTIONS,
                onClick: ({ key }) => handleQualityMark(key),
              }}
            >
              <Button
                icon={<FilterOutlined />}
                loading={qualityMarkLoading}
                disabled={total === 0 && selectedRowKeys.length === 0}
                title="勾选后标记所选账号；未勾选时标记当前筛选范围"
              >
                质量标记{selectedRowKeys.length > 0 ? ` (${selectedRowKeys.length})` : ''}
              </Button>
            </Dropdown>
          )}
          {currentPlatform === 'chatgpt' && (
            <Dropdown
              trigger={['click']}
              menu={{
                items: SMS_VERIFICATION_ACTIONS.map((action) => ({
                  key: action.key,
                  label: selectedRowKeys.length > 0
                    ? `${action.label}（所选 ${selectedRowKeys.length} 个）`
                    : `${action.label}（当前筛选 ${total} 个）`,
                  disabled: selectedRowKeys.length === 0 && total === 0,
                })),
                onClick: ({ key }) => {
                  const verified = key === 'verified'
                  const scopeLabel = selectedRowKeys.length > 0
                    ? `所选 ${selectedRowKeys.length} 个账号`
                    : `当前筛选范围内 ${total} 个账号`
                  if (!verified) {
                    Modal.confirm({
                      title: `确认清除${scopeLabel}的接码记录？`,
                      content: '清除后这些账号会显示为「无接码记录」，原有真实接码记录也会一并清除。',
                      okText: '清除',
                      cancelText: '取消',
                      okButtonProps: { danger: true },
                      onOk: () => handleSmsVerificationMark(false),
                    })
                    return
                  }
                  handleSmsVerificationMark(true)
                },
              }}
            >
              <Button
                icon={<CheckCircleOutlined />}
                loading={smsMarkLoading}
                disabled={total === 0 && selectedRowKeys.length === 0}
                title="勾选后标记所选账号；未勾选时标记当前筛选范围"
              >
                接码标记{selectedRowKeys.length > 0 ? ` (${selectedRowKeys.length})` : ''}
              </Button>
            </Dropdown>
          )}
          {currentPlatform === 'chatgpt' && (
            <Button
              icon={<ExperimentOutlined />}
              onClick={() => {
                setCcfpTaskId(null)
                setCcfpModalOpen(true)
              }}
              disabled={total === 0 && selectedRowKeys.length === 0}
              title="用 ccfingerprint 逐账号检测 Codex 推理能力，并按结论自动写降智标记"
            >
              CCFP 降智检测{selectedRowKeys.length > 0 ? ` (${selectedRowKeys.length})` : ''}
            </Button>
          )}
          {currentPlatform === 'chatgpt' && (
            <Button
              icon={<SafetyCertificateOutlined />}
              loading={unrecoverableLoading}
              disabled={total === 0}
              onClick={handleMarkUnrecoverable}
              title="标记 OpenAI 已停用，或邮箱失效且无 TOTP、无法重登的账号"
            >
              {selectedRowKeys.length > 0
                ? `标记可清理 (${selectedRowKeys.length})`
                : '标记可清理'}
            </Button>
          )}
          {currentPlatform === 'chatgpt' && (
            <Button
              danger
              icon={<DeleteOutlined />}
              loading={cleanupDeleteLoading}
              disabled={
                total === 0
                || (selectedRowKeys.length === 0 && !filterCleanupStatus.some((value) => CLEANUP_DELETABLE_FILTERS.has(value)))
              }
              onClick={handleDeleteUnrecoverable}
              title="只永久删除有明确证据的账号；未勾选时需先筛选“可删除”"
            >
              {selectedRowKeys.length > 0
                ? `删除可清理 (${selectedRowKeys.length})`
                : '删除当前可清理'}
            </Button>
          )}
          {selectedRowKeys.length > 0 && (
            <Popconfirm
              title={`确认删除选中的 ${selectedRowKeys.length} 个账号？`}
              onConfirm={handleBatchDelete}
              okText="删除"
              cancelText="取消"
              okButtonProps={{ danger: true }}
            >
              <Button danger icon={<DeleteOutlined />}>删除 {selectedRowKeys.length} 个</Button>
            </Popconfirm>
          )}
          <Button icon={<UploadOutlined />} onClick={() => setImportModalOpen(true)}>导入</Button>
          <Button
            icon={<DownloadOutlined />}
            onClick={() => setExportModalOpen(true)}
            disabled={total === 0}
          >
            {selectedRowKeys.length > 0 ? `导出 (${selectedRowKeys.length})` : '导出'}
          </Button>
          <Button icon={<PlusOutlined />} onClick={() => setAddModalOpen(true)}>新增</Button>
          <Button type="primary" icon={<PlusOutlined />} onClick={() => setRegisterModalOpen(true)}>注册</Button>
        </Space>
      </div>
      </Card>

      <div ref={viewportRef} className="admin-table-viewport">
      <Table className="admin-table accounts-table"
        rowKey="id"
        columns={columns}
        dataSource={accounts}
        loading={loading}
        size="small"
        rowSelection={{
          selectedRowKeys,
          onChange: setSelectedRowKeys,
          fixed: true,
        }}
        pagination={{ size: 'small', total, current: page, pageSize, showSizeChanger: true, pageSizeOptions: ['20', '50', '100'], onChange: (p, ps) => { setPage(p); setPageSize(ps) } }}
        scroll={{ x: isChatgptPlatform ? 1900 : 980, y: bodyHeight }}
        onRow={(record) => ({
          onDoubleClick: () => {
            setCurrentAccount(record)
            setDetailModalOpen(true)
          },
        })}
      />
      </div>

      <Modal
        title="协议邀请入 Team"
        open={teamInviteModalOpen}
        onCancel={closeTeamInviteModal}
        onOk={startTeamInviteTask}
        okText="开始自动入组"
        cancelText="关闭"
        confirmLoading={teamInviteStarting}
        okButtonProps={{
          disabled: (
            Boolean(teamInviteTaskId)
            || teamInviteSnapshotLoading
            || !teamInviteCanStart
          ),
        }}
        maskClosable={false}
        width={820}
        footer={teamInviteTaskId ? null : undefined}
      >
        {teamInviteTaskId ? (
          <TaskLogPanel
            taskId={teamInviteTaskId}
            kind="team_invite"
            onDone={load}
            fitHeight
          />
        ) : (
          <Space direction="vertical" size={14} style={{ display: 'flex' }}>
            <div>
              <Space align="center" size={8} wrap>
                <Text strong>选择 Team</Text>
                <Tag color={teamInviteCapacityState.color}>
                  {teamInviteSnapshotLoading ? '同步中' : teamInviteCapacityState.label}
                </Tag>
              </Space>
              <Select
                showSearch
                optionFilterProp="label"
                loading={teamInviteCandidatesLoading}
                value={teamInviteWorkspaceId}
                onChange={selectTeamInviteWorkspace}
                style={{ width: '100%', marginTop: 6 }}
                placeholder="选择要邀请加入的 Team"
                options={teamInviteWorkspaces.map((item) => ({
                  value: item.workspace_id,
                  label: teamWorkspaceOptionLabel(item),
                }))}
                notFoundContent={
                  teamInviteCandidatesLoading
                    ? '加载中'
                    : '没有已确认的 Team 工作区，请先到 Team 页面同步'
                }
              />
            </div>

            {teamInviteSelectedWorkspace ? (
              <div className="team-stat-strip">
                <div className="team-stat">
                  <span className="team-stat-label">团队人数</span>
                  <span className="team-stat-value">{teamInviteMemberCount ?? '-'}</span>
                  <span className="team-stat-hint">远端成员</span>
                </div>
                <div className="team-stat">
                  <span className="team-stat-label">席位已用</span>
                  <span className="team-stat-value">
                    {teamInviteCapacity?.status === 'known'
                      ? `${teamInviteCapacity.used_seats ?? '-'} / ${teamInviteCapacity.total_seats ?? '-'}`
                      : '-'}
                  </span>
                  <span className="team-stat-hint">已分配 / 已购</span>
                </div>
                <div className="team-stat">
                  <span className="team-stat-label">待接受邀请</span>
                  <span className="team-stat-value">{teamInvitePendingCount ?? '-'}</span>
                  <span className="team-stat-hint">尚未加入成员</span>
                </div>
                <div className="team-stat">
                  <span className="team-stat-label">可再邀请</span>
                  <span className="team-stat-value">
                    {teamInviteCapacity?.status === 'known'
                      ? teamInviteCapacity.invitable_seats ?? '-'
                      : '-'}
                  </span>
                  <span className="team-stat-hint">已扣除待邀请</span>
                </div>
              </div>
            ) : null}

            {teamInviteSnapshotLoading ? (
              <Alert
                type="info"
                showIcon
                message="正在同步团队人数、待邀请和席位容量"
              />
            ) : null}

            {teamInviteSnapshotError ? (
              <Alert
                type="error"
                showIcon
                message="Team 同步失败"
                description={teamInviteSnapshotError}
                action={teamInviteSelectedWorkspace ? (
                  <Button
                    size="small"
                    onClick={() => void syncTeamInviteWorkspace(teamInviteSelectedWorkspace)}
                  >
                    重试
                  </Button>
                ) : null}
              />
            ) : null}

            {!teamInviteSnapshotLoading
              && teamInviteSelectedWorkspace
              && teamInviteCapacity?.status !== 'known' ? (
                <Alert
                  type="info"
                  showIcon
                  message="席位数未同步"
                  description="当前只能看到成员与待邀请数量，无法判断是否还能邀请。请点击“刷新团队”重试。"
                />
              ) : null}

            {teamInviteCapacity?.status === 'known'
              && teamInviteSeatType === 'default'
              && teamInviteCapacity.is_full ? (
                <Alert
                  type="warning"
                  showIcon
                  message="默认席位已满"
                  description={`当前已分配 ${teamInviteCapacity.used_seats ?? '-'} / ${teamInviteCapacity.total_seats ?? '-'} 席，待接受邀请已占住剩余名额。仍可发送邀请，但成员接受前需要先释放席位或增加席位。`}
                />
              ) : teamInviteCapacity?.status === 'known'
                && teamInviteCapacity.invitable_seats != null
                && teamInviteInviteeIds.length > teamInviteCapacity.invitable_seats ? (
                <Alert
                  type="warning"
                  showIcon
                  message={`当前还可再邀请 ${teamInviteCapacity.invitable_seats} 人，已选择 ${teamInviteInviteeIds.length} 人`}
                  description="邀请会发送成功，但成员接受前需要确保 Team 有空余席位。"
                />
              ) : null}

            {teamInviteSnapshot?.warnings?.length ? (
              <Alert
                type="warning"
                showIcon
                message="部分 Team 信息未同步"
                description={teamInviteSnapshot.warnings.join('；')}
              />
            ) : null}

            {teamInviteSelectedWorkspace ? (
              <div>
                <Space align="center" wrap size={8}>
                  <Text strong>管理员</Text>
                  <Tag color="processing">
                    {teamInviteOwnerRole || '管理员'}
                  </Tag>
                  <Text type="secondary">
                    {teamInviteSnapshot?.owner.email || teamInviteSelectedWorkspace.owner_email}
                  </Text>
                  <Button
                    size="small"
                    icon={<SyncOutlined />}
                    loading={teamInviteSnapshotLoading}
                    onClick={() => void syncTeamInviteWorkspace(teamInviteSelectedWorkspace)}
                  >
                    刷新团队
                  </Button>
                </Space>
                <div style={{ marginTop: 4 }}>
                  <Text type="secondary" style={{ fontSize: 11 }}>
                    工作区 ID：{teamInviteSelectedWorkspace.workspace_id}
                    {teamInviteSnapshot?.checked_at
                      ? ` · 同步于 ${formatSyncTime(teamInviteSnapshot.checked_at)}`
                      : ''}
                  </Text>
                </div>
              </div>
            ) : null}

            <div>
              <Space align="center" wrap size={8}>
                <Text strong>待邀请成员</Text>
                <Tag color={teamInviteInviteeIds.length > 0 ? 'blue' : 'default'}>
                  已选 {teamInviteInviteeIds.length} 人
                </Tag>
                {selectedRowKeys.length > 0 ? (
                  <Text type="secondary" style={{ fontSize: 11 }}>
                    已带入账号表格中勾选的账号
                  </Text>
                ) : null}
              </Space>
              <Select
                mode="multiple"
                showSearch
                maxTagCount="responsive"
                optionFilterProp="label"
                value={teamInviteInviteeIds}
                onChange={setTeamInviteInviteeIds}
                options={teamInviteMemberOptions}
                placeholder="搜索账号池成员；已在 Team、待邀请或无接码记录的账号不可选"
                style={{ width: '100%', marginTop: 6 }}
                notFoundContent="没有可邀请的账号"
              />
              <Text type="secondary" style={{ fontSize: 11 }}>
                这里只选择要邀请的成员，Team 由上方下拉框决定。
              </Text>
            </div>

            <div>
              <Text strong>席位类型</Text>
              <Select
                value={teamInviteSeatType}
                onChange={setTeamInviteSeatType}
                style={{ width: '100%', marginTop: 6 }}
                options={[
                  { value: 'default', label: 'Default seat（固定席位）' },
                  { value: 'usage_based', label: 'Usage-based seat（按量席位）' },
                ]}
              />
            </div>

            <Alert
              type="info"
              showIcon
              message={`将邀请 ${teamInviteInviteeIds.length} 个成员加入 ${teamInviteSnapshot?.workspace.workspace_name || teamInviteSelectedWorkspace?.workspace_name || teamInviteSelectedWorkspace?.workspace_id || 'Team'}`}
              description="管理员账号会根据所选 Team 自动绑定，无需再选主号。邀请会占用可邀请名额，但成员接受邀请前仍需有空余席位。"
            />
            <div>
              <Space wrap>
                <Button
                  onClick={() => openTeamInviteList(teamInviteInviteeIds)}
                  loading={teamInviteLoading}
                  disabled={teamInviteInviteeIds.length === 0}
                >
                  查看/复制邀请邮箱
                </Button>
                <Text type="secondary" style={{ fontSize: 11 }}>
                  成员需已在账号池中登记为已接码
                </Text>
              </Space>
            </div>
          </Space>
        )}
      </Modal>

      <Modal
        title={`Team 邀请清单 · ${teamInviteEmails.length} 个邮箱`}
        open={teamInviteEmails.length > 0}
        onCancel={() => setTeamInviteEmails([])}
        footer={[
          <Button key="chatgpt" icon={<LinkOutlined />} href="https://chatgpt.com/" target="_blank" rel="noopener noreferrer">
            打开 ChatGPT
          </Button>,
          <Button
            key="copy"
            icon={<CopyOutlined />}
            type="primary"
            onClick={async () => {
              try {
                await navigator.clipboard.writeText(teamInviteEmails.join('\n'))
                message.success('邀请邮箱已复制')
              } catch {
                message.error('复制失败，请在清单中手动复制邮箱')
              }
            }}
          >
            复制邮箱
          </Button>,
        ]}
      >
        <Space direction="vertical" style={{ display: 'flex' }}>
          <Text>用主号切换到目标工作区，在「工作区设置 → 成员」发送邀请。成员接受后，选中账号并运行「状态同步 → 同步所选本地状态」。</Text>
          <Input.TextArea aria-label="邀请邮箱" readOnly autoSize={{ minRows: 3, maxRows: 8 }} value={teamInviteEmails.join('\n')} />
        </Space>
      </Modal>

      <Modal
        title={`注册 ${currentPlatform}`}
        open={registerModalOpen}
        onCancel={() => { setRegisterModalOpen(false); setTaskId(null); registerForm.resetFields(); }}
        footer={null}
        width={500}
        maskClosable={false}
      >
        {!taskId ? (
          <Form form={registerForm} layout="vertical" onFinish={handleRegister}>
            {currentPlatform === 'chatgpt' && (
              <div style={{ marginBottom: 18 }}>
                <ChatGPTBind2faSwitch
                  enabled={chatgptBind2fa}
                  onChange={setChatgptBind2fa}
                />
              </div>
            )}
            <Form.Item name="count" label="注册数量" initialValue={1} rules={[{ required: true }]}>
              <Input type="number" min={1} />
            </Form.Item>
            <Form.Item name="concurrency" label="并发数" initialValue={1} rules={[{ required: true }]}>
              <Input type="number" min={1} />
            </Form.Item>
            <Form.Item name="register_delay_seconds" label="每个注册延迟(秒)" initialValue={0}>
              <InputNumber min={0} precision={1} step={0.5} style={{ width: '100%' }} placeholder="0 = 不延迟" />
            </Form.Item>
            <Form.Item
              name="register_retry_times"
              label="失败重试轮数"
              initialValue={DEFAULT_REGISTER_RETRY_TIMES}
              tooltip="整条注册流程失败后自动重开一轮：换新邮箱 / 新号码 / 新会话。0 表示失败即止。手机注册连续两轮都「建出了号却一条短信都没收到」时会提前收手，不再多造孤号。"
            >
              <InputNumber min={0} max={10} precision={0} style={{ width: '100%' }} placeholder="1" />
            </Form.Item>
            {currentPlatform === 'chatgpt' && (
              <>
                <Form.Item label="注册方式">
                  <ChatGPTRegisterFlowSelect
                    flow={chatgptRegisterFlow}
                    onChange={setChatgptRegisterFlow}
                  />
                </Form.Item>
                <Form.Item label="ChatGPT Token 方案">
                  <ChatGPTRegistrationModeSwitch
                    mode={chatgptRegistrationMode}
                    onChange={setChatgptRegistrationMode}
                  />
                </Form.Item>
              </>
            )}
            <Form.Item>
              <Button type="primary" htmlType="submit" block loading={registerLoading}>
                开始注册
              </Button>
            </Form.Item>
          </Form>
        ) : (
          <TaskLogPanel taskId={taskId} onDone={() => { load(); }} />
        )}
      </Modal>

      <Modal
        title="批量补 RT"
        open={backfillRtModalOpen}
        onCancel={closeBackfillRtModal}
        footer={null}
        width={backfillRtTaskId ? 720 : 520}
        maskClosable={false}
      >
        {!backfillRtTaskId ? (
          <>
            <Alert
              type="info"
              showIcon
              style={{ marginBottom: 16 }}
              message={
                selectedRowKeys.length > 0
                  ? `处理所选 ${selectedRowKeys.length} 个账号`
                  : `处理当前筛选的 ${total} 个账号（本页缺 RT ${missingRtCount} 个）`
              }
              description="先用库里的会话直接换 refresh_token；会话失效时再用邮箱密码重新登录，可能需要收一封验证码。"
            />
            <Form form={backfillRtForm} layout="vertical" onFinish={handleBackfillRt}>
              <Form.Item
                name="only_missing_rt"
                label="只补缺 RT 的账号"
                initialValue={true}
                valuePropName="checked"
                extra="关掉会给已有 RT 的账号也重新换一次，没必要时别开"
              >
                <Switch />
              </Form.Item>
              <Form.Item
                name="allow_login"
                label="会话失效时用邮箱密码重登"
                initialValue={true}
                valuePropName="checked"
                extra="关掉则只尝试复用会话，快但成功率低"
              >
                <Switch />
              </Form.Item>
              <Form.Item name="concurrency" label="并发数" initialValue={1}>
                <InputNumber min={1} max={10} style={{ width: '100%' }} />
              </Form.Item>
              <Form.Item
                name="delay_seconds"
                label="每个账号间隔(秒)"
                initialValue={5}
                extra="连续打授权链容易触发风控，建议留几秒"
              >
                <InputNumber min={0} precision={1} step={1} style={{ width: '100%' }} />
              </Form.Item>
              <Form.Item>
                <Button type="primary" htmlType="submit" block loading={backfillRtLoading}>
                  开始补 RT
                </Button>
              </Form.Item>
            </Form>
          </>
        ) : (
          <TaskLogPanel taskId={backfillRtTaskId} kind="backfill_rt" onDone={() => { load() }} />
        )}
      </Modal>

      <Modal
        title="CCFP 降智检测"
        open={ccfpModalOpen}
        onCancel={closeCcfpModal}
        footer={null}
        width={ccfpTaskId ? 760 : 560}
        maskClosable={false}
      >
        {!ccfpTaskId ? (
          <>
            <Alert
              type="info"
              showIcon
              style={{ marginBottom: 16 }}
              message={
                selectedRowKeys.length > 0
                  ? `逐个检测所选 ${selectedRowKeys.length} 个账号`
                  : `逐个检测当前筛选的 ${total} 个账号`
              }
              description="ccfingerprint 会生成随机推理题单，用该账号自己的 Codex 凭据发送并本地评分。每个账号消耗一次 Codex 调用；明确降智会自动写质量标记，疑似降智默认只记录不标记。"
            />
            <Form form={ccfpForm} layout="vertical" onFinish={handleCcfpCheck}>
              <Form.Item
                name="model"
                label="Codex 模型"
                initialValue="gpt-5.5"
                rules={[{ required: true, message: '请填写账号可用的 Codex 模型名' }]}
                extra="填该账号实际可用的模型，例如 gpt-5.5；模型不可用会在任务日志里按账号报错。"
              >
                <Input placeholder="gpt-5.5" autoComplete="off" />
              </Form.Item>
              <Form.Item
                name="level"
                label="题量"
                initialValue="quick"
                extra="quick 12 题，standard 23 题，full 46 题。题越多越准，也越慢。"
              >
                <Select
                  options={[
                    { value: 'quick', label: '快速 · 12 题' },
                    { value: 'standard', label: '标准 · 23 题' },
                    { value: 'full', label: '完整 · 46 题' },
                  ]}
                />
              </Form.Item>
              <Form.Item
                name="auto_mark_questionable"
                label="疑似降智也自动标记"
                initialValue={false}
                valuePropName="checked"
                extra="关闭时只有 ccfingerprint 明确判定降智才写标记；打开后疑似降智也会写成降智。"
              >
                <Switch />
              </Form.Item>
              <Form.Item
                name="concurrency"
                label="并发数"
                initialValue={1}
                extra="每个账号一次 Codex 调用，建议 1-2，避免触发限流。"
              >
                <InputNumber min={1} max={4} style={{ width: '100%' }} />
              </Form.Item>
              <Form.Item name="delay_seconds" label="账号间隔（秒）" initialValue={0}>
                <InputNumber min={0} precision={1} step={1} style={{ width: '100%' }} />
              </Form.Item>
              <Form.Item>
                <Button type="primary" htmlType="submit" block loading={ccfpLoading}>
                  开始检测
                </Button>
              </Form.Item>
            </Form>
          </>
        ) : (
          <TaskLogPanel taskId={ccfpTaskId} kind="ccfp_check" onDone={() => { load() }} />
        )}
      </Modal>

      <Modal
        title="登录并获取凭证"
        open={loginModalOpen}
        onCancel={closeLoginModal}
        footer={null}
        width={loginTaskId ? 720 : 540}
        maskClosable={false}
      >
        {!loginTaskId ? (
          <>
            <Alert
              type="info"
              showIcon
              style={{ marginBottom: 16 }}
              message={
                selectedRowKeys.length > 0
                  ? `处理所选 ${selectedRowKeys.length} 个账号`
                  : `处理当前筛选的 ${total} 个账号`
              }
              description="使用邮箱和密码登录，遇到 2FA 时自动使用导入的 TOTP 密钥，不会主动读取邮箱；只有 OpenAI 强制要求邮箱验证码时才需要收件通道。成功后回填 AccessToken、RefreshToken 和 SessionToken，再运行状态同步即可识别 Team 工作区。"
            />
            <Form form={loginForm} layout="vertical" onFinish={handleChatGPTLogin}>
              <Form.Item
                name="only_missing_login"
                label="只登录缺凭证的账号"
                initialValue={true}
                valuePropName="checked"
                extra="关掉会给已有 AT/Session 的账号也重新登录一遍"
              >
                <Switch />
              </Form.Item>
              <Form.Item name="concurrency" label="并发数" initialValue={1}>
                <InputNumber min={1} max={10} style={{ width: '100%' }} />
              </Form.Item>
              <Form.Item
                name="delay_seconds"
                label="每个账号间隔(秒)"
                initialValue={5}
                extra="登录会连续访问授权接口，建议保持串行并留出间隔"
              >
                <InputNumber min={0} precision={1} step={1} style={{ width: '100%' }} />
              </Form.Item>
              <Form.Item>
                <Button type="primary" htmlType="submit" block loading={loginLoading}>
                  开始登录
                </Button>
              </Form.Item>
            </Form>
          </>
        ) : (
          <TaskLogPanel taskId={loginTaskId} kind="chatgpt_login" onDone={() => { load() }} />
        )}
      </Modal>

      <Modal
        title="批量绑定 2FA"
        open={bind2faModalOpen}
        onCancel={closeBind2faModal}
        footer={null}
        width={bind2faTaskId ? 720 : 540}
        maskClosable={false}
      >
        {!bind2faTaskId ? (
          <>
            <Alert
              type="info"
              showIcon
              style={{ marginBottom: 16 }}
              message={`处理所选 ${selectedRowKeys.length} 个账号`}
              description={`只会处理其中没有 TOTP 密钥的账号。当前页还有 ${missing2faCount} 个未绑定，可先用上方“2FA 状态”筛选为“2FA 未绑定”再勾选。`}
            />
            <Form form={bind2faForm} layout="vertical" onFinish={handleBind2fa}>
              <Form.Item
                name="allow_login"
                label="会话失效时用邮箱密码重登"
                initialValue={true}
                valuePropName="checked"
                extra="复用现有会话失败后会重新登录，可能需要读取一封邮箱验证码"
              >
                <Switch />
              </Form.Item>
              <Form.Item name="concurrency" label="并发数" initialValue={1}>
                <InputNumber min={1} max={10} style={{ width: '100%' }} />
              </Form.Item>
              <Form.Item
                name="delay_seconds"
                label="每个账号间隔(秒)"
                initialValue={3}
                extra="2FA enroll 会连续访问授权接口，建议保持串行并留出间隔"
              >
                <InputNumber min={0} precision={1} step={1} style={{ width: '100%' }} />
              </Form.Item>
              <Form.Item>
                <Button type="primary" htmlType="submit" block loading={bind2faLoading}>
                  开始绑定所选账号
                </Button>
              </Form.Item>
            </Form>
          </>
        ) : (
          <TaskLogPanel taskId={bind2faTaskId} kind="bind_2fa" onDone={() => { load() }} />
        )}
      </Modal>

      <Modal
        title="批量换绑 2FA"
        open={rotate2faModalOpen}
        onCancel={closeRotate2faModal}
        footer={null}
        width={rotate2faTaskId ? 720 : 560}
        maskClosable={false}
      >
        {!rotate2faTaskId ? (
          <>
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 12 }}
              message={`将替换 ${rotate2faAccountIds.length} 个账号现有的 TOTP 密钥`}
              description="只有新因子激活并通过服务端复核后才会覆盖旧密钥。若激活结果不确定，系统会保留旧密钥，并在账号详情里单独显示候选新密钥供核验。"
            />
            {rotate2faIgnoredCount > 0 ? (
              <Alert
                type="info"
                showIcon
                style={{ marginBottom: 16 }}
                message={`已自动忽略 ${rotate2faIgnoredCount} 个没有旧 TOTP 密钥的账号`}
                description="这些账号应使用“绑定 2FA”，不能执行换绑。"
              />
            ) : null}
            <Form form={rotate2faForm} layout="vertical" onFinish={handleRotate2fa}>
              <Form.Item
                name="allow_login"
                label="现有会话失效时，用密码 + 旧 TOTP 重登"
                initialValue={true}
                valuePropName="checked"
                extra="换绑流程不读取邮箱验证码，登录时只使用账号密码和当前仍有效的旧 TOTP。"
              >
                <Switch />
              </Form.Item>
              <Form.Item name="concurrency" label="并发数" initialValue={1}>
                <InputNumber min={1} max={10} style={{ width: '100%' }} />
              </Form.Item>
              <Form.Item
                name="delay_seconds"
                label="每个账号间隔(秒)"
                initialValue={3}
                extra="MFA 激活接口容易触发 429，建议保持串行并留出间隔。"
              >
                <InputNumber min={0} precision={1} step={1} style={{ width: '100%' }} />
              </Form.Item>
              <Form.Item
                name="confirm_replace"
                valuePropName="checked"
                rules={[
                  {
                    validator: (_, checked) =>
                      checked
                        ? Promise.resolve()
                        : Promise.reject(new Error('请确认替换旧 TOTP 密钥')),
                  },
                ]}
              >
                <Checkbox>
                  我确认替换上述账号的现有 TOTP，旧密钥可能在换绑后失效
                </Checkbox>
              </Form.Item>
              <Form.Item>
                <Button type="primary" danger htmlType="submit" block loading={rotate2faLoading}>
                  确认换绑所选账号
                </Button>
              </Form.Item>
            </Form>
          </>
        ) : (
          <TaskLogPanel
            taskId={rotate2faTaskId}
            kind="rotate_2fa"
            onDone={() => { load() }}
          />
        )}
      </Modal>

      <Modal
        title="手动新增账号"
        open={addModalOpen}
        onCancel={() => { setAddModalOpen(false); addForm.resetFields(); }}
        onOk={handleAdd}
        okText="确定"
        cancelText="取消"
        maskClosable={false}
      >
        <Form form={addForm} layout="vertical">
          <Form.Item name="email" label="邮箱" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          <Form.Item name="password" label="密码" rules={[{ required: true }]}>
            <Input.Password />
          </Form.Item>
          <Form.Item name="token" label="Token">
            <Input />
          </Form.Item>
          <Form.Item name="cashier_url" label="试用链接">
            <Input />
          </Form.Item>
          <Form.Item name="status" label="状态" initialValue="registered">
            <Select
              options={[
                { value: 'registered', label: '已注册' },
                { value: 'trial', label: '试用中' },
                { value: 'subscribed', label: '已订阅' },
              ]}
            />
          </Form.Item>
        </Form>
      </Modal>

      <AccountExportModal
        open={exportModalOpen}
        onClose={() => setExportModalOpen(false)}
        filters={{
          platform: currentPlatform,
          email: search,
          status: joinFilterValues(filterStatus),
          plus_status: joinFilterValues(filterPlusStatus),
          sms_verified: joinFilterValues(filterSmsVerified),
          two_factor_status: joinFilterValues(filterTwoFactorStatus),
          quality_status: joinFilterValues(filterQualityStatus),
          cleanup_status: joinFilterValues(filterCleanupStatus),
          created_at_start: createdAtStart,
          created_at_end: createdAtEnd,
        }}
        selectedIds={Array.from(selectedRowKeys)
          .map((value) => Number(value))
          .filter((value) => Number.isInteger(value) && value > 0)}
        filteredTotal={total}
      />

      <Modal
        title="批量导入"
        open={importModalOpen}
        onCancel={() => { setImportModalOpen(false); setImportText(''); }}
        onOk={handleImport}
        okText="确定"
        cancelText="取消"
        confirmLoading={importLoading}
        maskClosable={false}
      >
        <div style={{ marginBottom: 8, fontSize: 12, color: 'var(--text-muted)', lineHeight: 1.8 }}>
          每行一个账号，支持多行粘贴。
          {isChatgptPlatform && (
            <>
              <br />
              单行 JSON 对象必填 <code>email</code> 和 <code>password</code>，可带 <code>2fa</code>、<code>phone</code> 和 Token 等字段。
            </>
          )}
          <br />
          <code style={{ background: 'var(--bg-subtle)', padding: '2px 4px', borderRadius: 4 }}>邮箱----密码</code>
          {' '}或{' '}
          <code style={{ background: 'var(--bg-subtle)', padding: '2px 4px', borderRadius: 4 }}>邮箱----密码----2FA密钥</code>
          <br />
          ChatGPT 还兼容导出格式：<code>邮箱----密码----2FA----RefreshToken</code>、<code>邮箱----密码----2FA----AccessToken----RefreshToken</code>。
          只有邮箱、密码和 2FA 密钥时使用<code>邮箱----密码----2FA密钥</code>导入，不需要先提供 AT、RT 或邮箱读取权限；2FA 可填 Base32 密钥或完整的 <code>otpauth://totp/...</code> 链接。
        </div>
        <Input.TextArea
          value={importText}
          onChange={(e) => setImportText(e.target.value)}
          rows={8}
          style={{ fontFamily: 'monospace' }}
        />
      </Modal>

      <Modal
        title="账号详情"
        open={detailModalOpen}
        onCancel={() => setDetailModalOpen(false)}
        onOk={handleDetailSave}
        okText="保存"
        cancelText="取消"
        maskClosable={false}
        width={760}
        styles={{ body: { maxHeight: '72vh', overflowY: 'auto' } }}
      >
        {currentAccount && (
          <>
            {currentPlatform === 'chatgpt' && verificationEmail.includes('@') ? (
              <DetailSection title="邮箱验证码">
                <Space direction="vertical" size={8} style={{ display: 'flex' }}>
                  <Space wrap>
                    <Text copyable>{verificationEmail}</Text>
                    <Button
                      size="small"
                      onClick={fetchLatestEmailCode}
                      loading={emailCodeLoading}
                    >
                      查询最新验证码
                    </Button>
                    {isOutlookMailbox ? (
                      <Button
                        size="small"
                        icon={<LinkOutlined />}
                        href="https://outlook.live.com/mail/"
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        打开 Outlook 收件箱
                      </Button>
                    ) : null}
                  </Space>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    只查询现有邮件，不会触发发送新验证码。
                  </Text>
                  {latestEmailCode ? (
                    <Alert
                      type="success"
                      showIcon
                      message={(
                        <Space wrap>
                          <Text strong copyable={{ text: latestEmailCode.code }}>
                            {latestEmailCode.code}
                          </Text>
                          <Text type="secondary">
                            {latestEmailCode.provider || latestEmailCode.email}
                          </Text>
                        </Space>
                      )}
                    />
                  ) : null}
                </Space>
              </DetailSection>
            ) : null}
            <Form form={detailForm} layout="vertical" initialValues={currentAccount}>
              <Form.Item name="status" label="状态">
                <Select
                  options={[
                    { value: 'registered', label: '已注册' },
                    { value: 'trial', label: '试用中' },
                    { value: 'subscribed', label: '已订阅' },
                    { value: 'expired', label: '已过期' },
                    { value: 'invalid', label: '已失效' },
                    { value: 'deleted', label: '已删除/停用' },
                  ]}
                />
              </Form.Item>
              <Form.Item name="token" label="Access Token">
                <Input.TextArea rows={2} style={{ fontFamily: 'monospace' }} />
              </Form.Item>
              {isChatgptPlatform ? (
                <Form.Item
                  name="sms_verified"
                  valuePropName="checked"
                  extra="手动勾选后该账号会显示为已接码，并参与已接码筛选；取消勾选会清除接码记录。"
                  style={{ marginBottom: 8 }}
                >
                  <Checkbox>已接码（手动标记）</Checkbox>
                </Form.Item>
              ) : null}
            </Form>
            {(() => {
              const rt = getRefreshToken(currentAccount)
              if (!rt) return null
              return (
                <div style={{ marginTop: 8 }}>
                  <div style={{ marginBottom: 4, fontWeight: 500, fontSize: 13 }}>Refresh Token</div>
                  <div
                    style={{
                      display: 'flex',
                      alignItems: 'flex-start',
                      gap: 8,
                      background: token.colorFillAlter,
                      border: `1px solid ${token.colorBorder}`,
                      borderRadius: token.borderRadius,
                      padding: '8px 10px',
                    }}
                  >
                    <Text
                      style={{ fontFamily: 'monospace', fontSize: 11, wordBreak: 'break-all', flex: 1, userSelect: 'text' }}
                      copyable={{ text: rt, tooltips: ['复制 RT', '已复制'] }}
                    >
                      {rt}
                    </Text>
                  </div>
                </div>
              )
            })()}
            {currentAccount.twoFactorRotation
              && Object.keys(currentAccount.twoFactorRotation).length > 0 ? (
                <div style={{ marginTop: 12 }}>
                  <TwoFactorRotationAlert
                    rotation={currentAccount.twoFactorRotation}
                    email={currentAccount.email}
                  />
                </div>
              ) : null}
            {currentAccount.totpSecret ? (
              <div style={{ marginTop: 8 }}>
                <div style={{ marginBottom: 4, fontWeight: 500, fontSize: 13 }}>
                  {currentAccount.twoFactorRotation?.status === 'pending_activation'
                    ? '当前保留的旧 TOTP 2FA 密钥'
                    : 'TOTP 2FA 密钥'}
                </div>
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'flex-start',
                    gap: 8,
                    background: token.colorFillAlter,
                    border: `1px solid ${token.colorBorder}`,
                    borderRadius: token.borderRadius,
                    padding: '8px 10px',
                  }}
                >
                  <Text
                    style={{ fontFamily: 'monospace', fontSize: 12, wordBreak: 'break-all', flex: 1, userSelect: 'text' }}
                    copyable={{ text: currentAccount.totpSecret, tooltips: ['复制密钥', '已复制'] }}
                  >
                    {currentAccount.totpSecret}
                  </Text>
                </div>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  在验证器 App 里选「手动输入密钥」，账户名填 {currentAccount.email}。
                </Text>
              </div>
            ) : null}
            {currentPlatform === 'chatgpt' ? (
              <DetailSection title="本地真实状态">
                {currentAccount.chatgptLocal && Object.keys(currentAccount.chatgptLocal).length > 0 ? (
                  <LocalProbeSummary probe={currentAccount.chatgptLocal} />
                ) : (
                  <Text type="secondary">尚未探测。可在操作菜单中点击“探测本地状态”。</Text>
                )}
              </DetailSection>
            ) : null}
            {currentPlatform === 'chatgpt' ? (
              <DetailSection title="CLIProxyAPI 状态">
                {currentAccount.cliproxySync && Object.keys(currentAccount.cliproxySync).length > 0 ? (
                  <CliproxySyncSummary sync={currentAccount.cliproxySync} />
                ) : (
                  <Text type="secondary">尚未同步。可在操作菜单中点击“同步 CLIProxyAPI 状态”。</Text>
                )}
              </DetailSection>
            ) : null}
          </>
        )}
      </Modal>
    </div>
  )
}

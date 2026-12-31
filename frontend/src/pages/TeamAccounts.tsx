import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import {
  Alert,
  Button,
  Card,
  Descriptions,
  Dropdown,
  Empty,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Select,
  Space,
  Spin,
  Switch,
  Table,
  Tag,
  Typography,
  message,
} from 'antd'
import type { MenuProps, TableColumnsType } from 'antd'
import {
  CrownOutlined,
  DeleteOutlined,
  DownloadOutlined,
  FilterOutlined,
  KeyOutlined,
  LoginOutlined,
  LogoutOutlined,
  ReloadOutlined,
  SafetyCertificateOutlined,
  SyncOutlined,
  TeamOutlined,
  UploadOutlined,
  UserDeleteOutlined,
  UserAddOutlined,
  UserSwitchOutlined,
} from '@ant-design/icons'
import { AccountExportModal } from '@/components/AccountExportModal'
import { TaskLogPanel } from '@/components/TaskLogPanel'
import type { TaskKind } from '@/components/TaskLogPanel'
import { apiFetch } from '@/lib/utils'

const { Text } = Typography

const BATCH_UPLOAD_ACTIONS = [
  { id: 'upload_cpa', label: '上传 CPA' },
  { id: 'upload_sub2api', label: '上传 Sub2API' },
  { id: 'upload_tm', label: '上传 Team Manager' },
  { id: 'upload_codex_proxy', label: '上传 CodexProxy' },
] as const

const STATUS_SYNC_ACTIONS = [
  { id: 'probe_local_status', label: '同步本地状态' },
  { id: 'check_plus_trial', label: '检测 Plus 试用' },
  { id: 'sync_cliproxyapi_status', label: '同步 CLIProxyAPI 状态' },
] as const

type BatchActionResult = {
  total?: number
  success?: number
  failed?: number
  items?: Array<{ id?: number; email?: string; ok?: boolean; message?: string }>
}

type TeamTaskModal = {
  open: boolean
  title: string
  kind: TaskKind
  taskId: string | null
}

type AccountRef = {
  account_id: number
  email: string
  status: string
  plan: string
  two_factor: string
  sms_verified: boolean
  role: string
  workspace_id: string
  workspace_name: string
  login_sources: string[]
  has_refresh_token: boolean
  can_password_login: boolean
  quality_status?: string
  quality_note?: string
  quality_marked_at?: string
  cleanup_status?: string
  cleanup_reason?: string
  cleanup_deletable?: boolean
}

type TeamCandidate = AccountRef & {
  team_hint: boolean
  owner_hint: boolean
}

type WorkspaceSummary = {
  status?: string
  reason?: string
  workspace_id: string
  workspace_name: string
  plan: string
  plan_type: string
  role: string
  owner_account_id: number
  owner_email: string
  owners: AccountRef[]
  member_count: number
  member_emails?: string[]
  pending_count: number
  checked_at: string
  has_cache: boolean
}

type TeamOverview = {
  workspaces: WorkspaceSummary[]
  candidates: TeamCandidate[]
  workspace_count: number
  candidate_count: number
  checked_at: string
}

type RemoteMember = {
  user_id: string
  email: string
  name: string
  role: string
  status: string
  seat_type: string
  joined_at: string
  local_account: AccountRef | null
}

type RemoteInvite = {
  invite_id: string
  email: string
  role: string
  status: string
  seat_type: string
  invited_at: string
  expires_at: string
  inviter_email: string
  local_account: AccountRef | null
}

type TeamWorkspaceSnapshot = {
  owner: AccountRef
  workspace: {
    workspace_id: string
    status?: string
    reason?: string
    workspace_name?: string
    plan?: string
    plan_type?: string
    role?: string
    subscription_active_until?: string
  }
  checked_at: string
  cache_stale: boolean
  cache_age_seconds: number | null
  local_mark_checked_at: string
  warnings: string[]
  members: RemoteMember[]
  invites: RemoteInvite[]
  local_only_members: AccountRef[]
  counts: {
    members: number
    pending_invites: number
    pool_members: number
    external_members: number
    local_only_members: number
  }
}

function formatTime(value?: string) {
  if (!value) return '-'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

function inviteRowKey(record: RemoteInvite) {
  return `${record.invite_id}:${record.email}`
}

const INVITE_EMAIL_PATTERN = /^[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+$/

function parseInviteEmails(value: string) {
  const emails: string[] = []
  const invalid: string[] = []
  const seen = new Set<string>()
  for (const item of value.split(/[\s,;，；]+/)) {
    const email = item.trim()
    if (!email) continue
    if (!INVITE_EMAIL_PATTERN.test(email)) {
      invalid.push(email)
      continue
    }
    const key = email.toLowerCase()
    if (seen.has(key)) continue
    seen.add(key)
    emails.push(email)
  }
  return { emails, invalid }
}

function roleMeta(role?: string) {
  const normalized = String(role || '').toLowerCase().replaceAll('_', '-')
  if (['owner', 'account-owner', 'workspace-owner'].includes(normalized)) {
    return { color: 'gold', label: '所有者' }
  }
  if (['admin', 'account-admin', 'workspace-admin'].includes(normalized)) {
    return { color: 'blue', label: '管理员' }
  }
  if (['standard-user', 'member', 'user'].includes(normalized)) {
    return { color: 'default', label: '成员' }
  }
  return { color: 'default', label: role || '未知' }
}

function roleCanInvite(role?: string) {
  return ['owner', 'admin', 'account-owner', 'account-admin', 'workspace-owner', 'workspace-admin']
    .includes(String(role || '').toLowerCase().replaceAll('_', '-'))
}

function roleIsOwner(role?: string) {
  return ['owner', 'account-owner', 'workspace-owner']
    .includes(String(role || '').toLowerCase().replaceAll('_', '-'))
}

function planTag(plan?: string, status?: string, reason?: string) {
  const normalized = String(plan || '').toLowerCase()
  if (status === 'inactive' || ['team 已停用', 'enterprise 已停用'].includes(normalized)) {
    return <Tag color="warning" title={reason}>{normalized.includes('enterprise') ? 'Enterprise' : 'Team'} 已停用</Tag>
  }
  const label =
    ['team', 'business', 'chatgptbusinessplan'].includes(normalized)
      ? 'Team'
      : normalized === 'enterprise'
        ? 'Enterprise'
        : normalized === 'plus'
          ? 'Plus'
          : normalized === 'free'
            ? 'Free'
            : plan || '未检测'
  const color =
    ['team', 'business', 'chatgptbusinessplan'].includes(normalized)
      ? 'processing'
      : normalized === 'enterprise'
        ? 'purple'
        : normalized === 'plus'
          ? 'success'
          : 'default'
  return <Tag color={color}>{label}</Tag>
}

function twoFactorTag(state?: string) {
  if (state === 'bound') return <Tag color="success">已绑定</Tag>
  if (state === 'pending') return <Tag color="warning">待确认</Tag>
  return <Tag>未绑定</Tag>
}

const QUALITY_MARK_ACTIONS = [
  { key: 'normal', label: '标记为正常' },
  { key: 'degraded', label: '标记为降智' },
  { key: 'rate_limited', label: '标记为限流' },
  { key: 'both', label: '标记为降智 + 限流' },
  { type: 'divider' as const },
  { key: 'unmarked', label: '清除质量标记' },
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
      return { color: 'error', label: '可删·已停用' }
    case 'mailbox_locked':
      return { color: 'volcano', label: '可删·无2FA' }
    case 'marked':
      return { color: 'warning', label: '可删·已标记' }
    case 'recoverable':
      return { color: 'success', label: '不可删·可恢复' }
    case 'review':
      return { color: 'gold', label: '待确认' }
    default:
      return { color: 'default', label: '未判断' }
  }
}

function accountStatusTag(status?: string) {
  const normalized = String(status || '').toLowerCase()
  const color =
    ['registered', 'trial', 'subscribed'].includes(normalized)
      ? 'success'
      : normalized === 'invalid'
        ? 'error'
        : normalized === 'deleted'
          ? 'volcano'
          : 'default'
  return <Tag color={color}>{status || '未知'}</Tag>
}

function PoolAccountCell({ account }: { account: AccountRef | null }) {
  if (!account) return <Tag>未入池</Tag>
  return (
    <Space size={4} wrap title={account.email}>
      <Tag color="blue">池内 #{account.account_id}</Tag>
      {accountStatusTag(account.status)}
    </Space>
  )
}

export default function TeamAccounts() {
  const navigate = useNavigate()
  const [overview, setOverview] = useState<TeamOverview | null>(null)
  const [selectedAccountId, setSelectedAccountId] = useState<number>()
  const [selectedWorkspaceId, setSelectedWorkspaceId] = useState<string>()
  const [snapshot, setSnapshot] = useState<TeamWorkspaceSnapshot | null>(null)
  const [snapshotError, setSnapshotError] = useState('')
  const [loadingOverview, setLoadingOverview] = useState(true)
  const [loadingSnapshot, setLoadingSnapshot] = useState(false)
  const [syncing, setSyncing] = useState(false)
  const [loginOpen, setLoginOpen] = useState(false)
  const [loginStarting, setLoginStarting] = useState(false)
  const [loginTaskId, setLoginTaskId] = useState<string | null>(null)
  const [inviteOpen, setInviteOpen] = useState(false)
  const [inviteAccountIds, setInviteAccountIds] = useState<number[]>([])
  const [inviteEmailsText, setInviteEmailsText] = useState('')
  const [inviteSeatType, setInviteSeatType] = useState('default')
  const [inviteStarting, setInviteStarting] = useState(false)
  const [acceptingInviteAccountId, setAcceptingInviteAccountId] = useState<number | null>(null)
  const [removingMemberId, setRemovingMemberId] = useState('')
  const [settingOwnerId, setSettingOwnerId] = useState('')
  const [demotingOwnerId, setDemotingOwnerId] = useState('')
  const [inviteTaskId, setInviteTaskId] = useState<string | null>(null)
  const [acceptOpen, setAcceptOpen] = useState(false)
  const [acceptTaskId, setAcceptTaskId] = useState<string | null>(null)
  const [selectedMemberKeys, setSelectedMemberKeys] = useState<string[]>([])
  const [selectedInviteKeys, setSelectedInviteKeys] = useState<string[]>([])
  const [acceptingInviteBulk, setAcceptingInviteBulk] = useState(false)
  const [decliningInviteKey, setDecliningInviteKey] = useState('')
  const [decliningInviteBulk, setDecliningInviteBulk] = useState(false)
  const [leavingMembers, setLeavingMembers] = useState(false)
  const [deletingTeam, setDeletingTeam] = useState(false)
  const [batchLoading, setBatchLoading] = useState('')
  const [qualityMarkLoading, setQualityMarkLoading] = useState(false)
  const [taskStarting, setTaskStarting] = useState('')
  const [taskModal, setTaskModal] = useState<TeamTaskModal>({
    open: false,
    title: '',
    kind: 'chatgpt_login',
    taskId: null,
  })
  const [backfillRtOpen, setBackfillRtOpen] = useState(false)
  const [backfillRtStarting, setBackfillRtStarting] = useState(false)
  const [backfillRtTaskId, setBackfillRtTaskId] = useState<string | null>(null)
  const [backfillRtForm] = Form.useForm()
  const [importOpen, setImportOpen] = useState(false)
  const [importText, setImportText] = useState('')
  const [importLoading, setImportLoading] = useState(false)
  const [exportOpen, setExportOpen] = useState(false)
  const snapshotRequestRef = useRef(0)

  const loadOverview = useCallback(async () => {
    setLoadingOverview(true)
    try {
      const data = await apiFetch('/team/workspaces') as TeamOverview
      setOverview(data)
      setSelectedAccountId((current) => {
        const available = new Set([
          ...data.workspaces.map((item) => item.owner_account_id),
          ...data.candidates.map((item) => item.account_id),
        ])
        if (current && available.has(current)) return current
        return data.workspaces[0]?.owner_account_id || data.candidates[0]?.account_id
      })
      return data
    } catch (error) {
      message.error(error instanceof Error ? error.message : '加载 Team 工作区失败')
      return null
    } finally {
      setLoadingOverview(false)
    }
  }, [])

  const loadSnapshot = useCallback(async (accountId: number) => {
    const requestId = ++snapshotRequestRef.current
    setSnapshot(null)
    setSnapshotError('')
    setLoadingSnapshot(true)
    try {
      const data = await apiFetch(`/team/workspaces/${accountId}`) as TeamWorkspaceSnapshot
      if (requestId !== snapshotRequestRef.current) return
      setSnapshot(data)
    } catch (error) {
      if (requestId !== snapshotRequestRef.current) return
      setSnapshot(null)
      const detail = error instanceof Error ? error.message : '读取 Team 工作区缓存失败'
      setSnapshotError(detail)
    } finally {
      if (requestId === snapshotRequestRef.current) setLoadingSnapshot(false)
    }
  }, [])

  useEffect(() => {
    void loadOverview()
  }, [loadOverview])

  const selectedWorkspace = useMemo(
    () => overview?.workspaces.find(
      (item) => item.workspace_id === selectedWorkspaceId,
    ),
    [overview, selectedWorkspaceId],
  )
  const selectedCandidate = useMemo(
    () => overview?.candidates.find(
      (item) => item.account_id === selectedAccountId,
    ),
    [overview, selectedAccountId],
  )
  const selectedMemberAccountIds = useMemo(
    () => selectedMemberKeys
      .map((key) => key.startsWith('acc:') ? Number(key.slice(4)) : NaN)
      .filter((value) => Number.isInteger(value) && value > 0),
    [selectedMemberKeys],
  )
  const selectedRotatableIds = useMemo(() => {
    const selected = new Set(selectedMemberAccountIds)
    return (snapshot?.members || [])
      .map((member) => member.local_account)
      .filter((account): account is AccountRef => (
        account !== null && selected.has(account.account_id) && account.two_factor === 'bound'
      ))
      .map((account) => account.account_id)
  }, [selectedMemberAccountIds, snapshot])
  const selectedMemberAccounts = useMemo(() => {
    const selected = new Set(selectedMemberAccountIds)
    return (snapshot?.members || [])
      .map((member) => member.local_account)
      .filter((account): account is AccountRef => (
        account !== null && selected.has(account.account_id)
      ))
  }, [selectedMemberAccountIds, snapshot])
  const selectedMissingRtCount = useMemo(
    () => selectedMemberAccounts.filter((account) => !account.has_refresh_token).length,
    [selectedMemberAccounts],
  )
  const workspacePoolAccountIds = useMemo(() => {
    const ids = new Set<number>()
    for (const member of snapshot?.members || []) {
      const accountId = Number(member.local_account?.account_id)
      if (Number.isInteger(accountId) && accountId > 0) ids.add(accountId)
    }
    return Array.from(ids)
  }, [snapshot])

  useEffect(() => {
    setSelectedMemberKeys([])
  }, [selectedAccountId, snapshot?.checked_at])

  const selectAccount = (accountId?: number, workspaceId?: string) => {
    setSnapshot(null)
    setSnapshotError('')
    setSelectedAccountId(accountId)
    setSelectedWorkspaceId(
      workspaceId
      || overview?.workspaces.find(
        (item) => item.owner_account_id === accountId,
      )?.workspace_id,
    )
  }

  useEffect(() => {
    if (!selectedAccountId) {
      setSelectedWorkspaceId(undefined)
      return
    }
    const workspaceIds = new Set(
      (overview?.workspaces || []).map((item) => item.workspace_id),
    )
    if (selectedWorkspaceId && workspaceIds.has(selectedWorkspaceId)) return
    setSelectedWorkspaceId(
      overview?.workspaces.find(
        (item) => item.owner_account_id === selectedAccountId,
      )?.workspace_id,
    )
  }, [overview?.workspaces, selectedAccountId, selectedWorkspaceId])

  useEffect(() => {
    if (!selectedAccountId) {
      snapshotRequestRef.current += 1
      setSnapshot(null)
      setSnapshotError('')
      setLoadingSnapshot(false)
      return
    }
    if (selectedWorkspace) {
      void loadSnapshot(selectedAccountId)
    } else {
      snapshotRequestRef.current += 1
      setSnapshot(null)
      setSnapshotError('')
      setLoadingSnapshot(false)
    }
  }, [loadSnapshot, selectedAccountId, selectedWorkspace])

  const syncSelected = useCallback(async (options: {
    silent?: boolean
    keepSnapshot?: boolean
  } = {}) => {
    const accountId = selectedAccountId
    if (!accountId) {
      if (!options.silent) {
        message.warning('请先选择 Team owner/admin 主号')
      }
      return
    }
    if (selectedCandidate && selectedCandidate.login_sources.length === 0) {
      if (!options.silent) {
        message.warning('该主号还没有登录凭证，请先完成“登录此主号”')
      }
      return
    }
    const requestId = ++snapshotRequestRef.current
    if (!options.keepSnapshot) setSnapshot(null)
    setSnapshotError('')
    setSyncing(true)
    try {
      const workspaceQuery = selectedWorkspace?.workspace_id
        ? `?workspace_id=${encodeURIComponent(selectedWorkspace.workspace_id)}`
        : ''
      const data = await apiFetch(
        `/team/workspaces/${accountId}/sync${workspaceQuery}`,
        { method: 'POST' },
      ) as TeamWorkspaceSnapshot
      if (requestId !== snapshotRequestRef.current) return
      setSnapshot(data)
      await loadOverview()
      if (requestId !== snapshotRequestRef.current) return
      if (!options.silent) {
        message.success('Team 成员和待邀请列表已同步')
      }
    } catch (error) {
      if (requestId !== snapshotRequestRef.current) return
      const detail = error instanceof Error ? error.message : 'Team 同步失败'
      setSnapshotError(detail)
      await loadOverview()
      if (options.silent) {
        message.warning(`远端同步失败，当前显示缓存：${detail}`)
      } else {
        message.error(detail)
      }
    } finally {
      setSyncing(false)
    }
  }, [loadOverview, selectedAccountId, selectedCandidate, selectedWorkspace])

  const autoSyncedSnapshotRef = useRef('')
  useEffect(() => {
    if (!snapshot || !selectedAccountId || !snapshot.cache_stale) return
    const key = `${selectedAccountId}:${snapshot.checked_at}`
    if (autoSyncedSnapshotRef.current === key) return
    autoSyncedSnapshotRef.current = key
    void syncSelected({ silent: true, keepSnapshot: true })
  }, [selectedAccountId, snapshot, syncSelected])

  const startSelectedLogin = async () => {
    if (!selectedAccountId || !selectedCandidate) {
      message.warning('请先选择 Team owner/admin 主号')
      return
    }
    if (selectedCandidate.login_sources.length > 0) {
      message.info('该主号已经有登录凭证，可以直接检测并同步')
      return
    }
    if (!selectedCandidate.can_password_login) {
      message.warning('该账号没有邮箱或密码，无法先登录')
      return
    }

    setLoginStarting(true)
    setLoginTaskId(null)
    setLoginOpen(true)
    try {
      const result = await apiFetch('/tasks/chatgpt-login', {
        method: 'POST',
        body: JSON.stringify({
          account_ids: [selectedAccountId],
          only_missing_login: false,
          concurrency: 1,
          delay_seconds: 0,
        }),
      }) as { task_id: string }
      setLoginTaskId(result.task_id)
      message.success('已开始登录此主号')
    } catch (error) {
      message.error(error instanceof Error ? error.message : 'Team 主号登录启动失败')
    } finally {
      setLoginStarting(false)
    }
  }

  const closeLoginModal = () => {
    setLoginOpen(false)
    setLoginTaskId(null)
  }

  const closeInviteModal = () => {
    setInviteOpen(false)
    setInviteAccountIds([])
    setInviteEmailsText('')
    setInviteTaskId(null)
    setInviteSeatType('default')
  }

  const closeAcceptModal = () => {
    setAcceptOpen(false)
    setAcceptTaskId(null)
  }

  const startInviteTask = async () => {
    if (!selectedAccountId) {
      message.warning('请先选择 Team owner/admin 主号')
      return
    }
    if (!selectedWorkspace?.workspace_id) {
      message.warning('请先选择并同步一个具体 Team 工作区')
      return
    }
    const { emails, invalid } = parseInviteEmails(inviteEmailsText)
    if (invalid.length > 0) {
      message.warning(`邮箱格式不正确：${invalid.join('、')}`)
      return
    }
    if (inviteAccountIds.length === 0 && emails.length === 0) {
      message.warning('请选择池内账号或输入至少一个外部邮箱')
      return
    }

    setInviteStarting(true)
    try {
      const result = await apiFetch('/tasks/team-invite', {
        method: 'POST',
        body: JSON.stringify({
          admin_account_id: selectedAccountId,
          workspace_id: selectedWorkspace.workspace_id,
          account_ids: inviteAccountIds,
          emails,
          seat_type: inviteSeatType,
          login_missing_credentials: true,
          accept_attempts: 3,
          accept_delay_seconds: 2,
        }),
      }) as { task_id: string; total: number }
      setInviteTaskId(result.task_id)
      message.success(`已开始发送 ${result.total} 个 Team 邀请`)
    } catch (error) {
      message.error(error instanceof Error ? error.message : 'Team 协议邀请启动失败')
    } finally {
      setInviteStarting(false)
    }
  }

  const startAcceptInvites = async (accountIds: number[], bulk = false) => {
    if (!selectedAccountId) {
      message.warning('请先选择 Team owner/admin 主号')
      return
    }
    if (accountIds.length === 0) {
      message.warning('没有可接受的邀请')
      return
    }
    const workspaceId = snapshot?.workspace.workspace_id || selectedWorkspace?.workspace_id
    if (!workspaceId) {
      message.warning('当前 Team 工作区 ID 不可用，请重新同步后再接受邀请')
      return
    }
    setAcceptingInviteBulk(bulk)
    setAcceptingInviteAccountId(bulk ? null : accountIds[0])
    setAcceptTaskId(null)
    setAcceptOpen(true)
    try {
      const result = await apiFetch('/tasks/team-invite', {
        method: 'POST',
        body: JSON.stringify({
          admin_account_id: selectedAccountId,
          workspace_id: workspaceId,
          account_ids: accountIds,
          accept_only: true,
          resend_emails: false,
          login_missing_credentials: true,
          accept_attempts: 3,
          accept_delay_seconds: 2,
        }),
      }) as { task_id: string; total: number }
      setAcceptTaskId(result.task_id)
      setSelectedInviteKeys([])
      message.success(`已开始接受 ${accountIds.length} 个邀请，完成后会自动刷新远端成员`)
    } catch (error) {
      closeAcceptModal()
      message.error(error instanceof Error ? error.message : '接受邀请启动失败')
    } finally {
      setAcceptingInviteBulk(false)
      setAcceptingInviteAccountId(null)
    }
  }

  const acceptPendingInvite = (accountId: number) => startAcceptInvites([accountId])

  const declineInvites = async (invites: RemoteInvite[], bulk = false) => {
    const workspaceId = snapshot?.workspace.workspace_id || selectedWorkspace?.workspace_id
    if (!workspaceId) {
      message.warning('当前 Team 工作区 ID 不可用，请重新同步后再操作')
      return
    }
    const targets = invites.filter((invite) => Boolean(invite.local_account?.account_id))
    if (targets.length === 0) {
      message.warning('没有可拒绝的邀请')
      return
    }
    if (bulk) {
      setDecliningInviteBulk(true)
    } else {
      setDecliningInviteKey(inviteRowKey(targets[0]))
    }
    const failed: string[] = []
    try {
      for (const invite of targets) {
        try {
          await apiFetch('/team/invites/decline', {
            method: 'POST',
            body: JSON.stringify({
              account_id: Number(invite.local_account?.account_id),
              workspace_id: workspaceId,
              invite_id: invite.invite_id,
            }),
          })
        } catch (error) {
          failed.push(
            `${invite.email || invite.invite_id}: `
            + (error instanceof Error ? error.message : '拒绝失败'),
          )
        }
      }
      const targetKeys = new Set(targets.map((invite) => inviteRowKey(invite)))
      setSelectedInviteKeys((keys) => keys.filter((key) => !targetKeys.has(key)))
      await syncSelected({ silent: true })
      if (failed.length > 0) {
        message.warning(`已拒绝 ${targets.length - failed.length} 个，失败 ${failed.length} 个：${failed.join('；')}`)
      } else {
        message.success(`已拒绝 ${targets.length} 个邀请`)
      }
    } finally {
      setDecliningInviteBulk(false)
      setDecliningInviteKey('')
    }
  }

  const removeTeamMember = async (member: RemoteMember) => {
    if (!selectedAccountId) {
      message.warning('请先选择 Team owner/admin 主号')
      return
    }
    if (!member.user_id) {
      message.warning('该成员缺少远端 user_id，无法移除')
      return
    }
    setRemovingMemberId(member.user_id)
    try {
      const data = await apiFetch(
        `/team/workspaces/${selectedAccountId}/members/${encodeURIComponent(member.user_id)}`,
        { method: 'DELETE' },
      ) as TeamWorkspaceSnapshot
      setSnapshot(data)
      await loadOverview()
      message.success(`已将 ${member.email || member.user_id} 踢出团队`)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '踢出团队失败')
    } finally {
      setRemovingMemberId('')
    }
  }

  const leaveTeamMembers = async (accountIds: number[], scope: string) => {
    if (!selectedAccountId) {
      message.warning('请先选择 Team 主号')
      return
    }
    const ids = Array.from(new Set(
      accountIds
        .map(Number)
        .filter((value) => Number.isInteger(value) && value > 0),
    ))
    if (ids.length === 0) {
      message.warning('没有可退出的账号')
      return
    }
    setLeavingMembers(true)
    try {
      const result = await apiFetch(
        `/team/workspaces/${selectedAccountId}/leave-members`,
        {
          method: 'POST',
          body: JSON.stringify({ account_ids: ids }),
        },
      ) as { cleared: number; total: number }
      message.success(
        `${scope}完成：已解除 ${result.cleared}/${result.total} 个账号的本地 Team 绑定`,
      )
      setSelectedMemberKeys([])
      await loadOverview()
      await loadSnapshot(selectedAccountId)
    } catch (error) {
      message.error(error instanceof Error ? error.message : `${scope}失败`)
    } finally {
      setLeavingMembers(false)
    }
  }

  const deleteTeam = async () => {
    if (!selectedAccountId) return
    setDeletingTeam(true)
    try {
      const result = await apiFetch(
        `/team/workspaces/${selectedAccountId}/delete`,
        { method: 'POST' },
      ) as { cleared: number; total: number }
      message.success(
        `团队已删除：已清理 ${result.cleared}/${result.total} 个账号的本地绑定`,
      )
      setSnapshot(null)
      setSelectedMemberKeys([])
      setSelectedInviteKeys([])
      setSelectedAccountId(undefined)
      setSelectedWorkspaceId(undefined)
      await loadOverview()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '删除团队失败')
    } finally {
      setDeletingTeam(false)
    }
  }

  const confirmDeleteTeam = () => {
    Modal.confirm({
      title: '删除这个团队？',
      content: '会删除本地工作区记录并解除所有账号的 Team 绑定；账号本身不会被删除。封禁团队的远端已无法操作。',
      okText: '删除团队',
      okButtonProps: { danger: true },
      cancelText: '取消',
      onOk: () => void deleteTeam(),
    })
  }

  const setTeamMemberOwner = (member: RemoteMember) => {
    if (!selectedAccountId) {
      message.warning('请先选择 Team 主号')
      return
    }
    if (!member.user_id) {
      message.warning('该成员缺少远端 user_id，无法设置所有者')
      return
    }
    const ownerRole =
      snapshot?.owner.role
      || selectedWorkspace?.role
      || selectedCandidate?.role
      || ''
    if (!roleIsOwner(ownerRole)) {
      message.warning('只有 Team 所有者可以设置其他成员为所有者')
      return
    }

    Modal.confirm({
      title: `将 ${member.email || member.user_id} 设为 Team 所有者？`,
      content: (
        <div>
          <p style={{ marginTop: 0 }}>
            会立即修改 ChatGPT Team 的远端角色，作用范围是整个工作区。
          </p>
          <p style={{ marginBottom: 0 }}>
            如果当前主号只是管理员，或 OpenAI 要求走所有权转移流程，接口会拒绝；失败时本地角色不会被伪造成所有者。
          </p>
        </div>
      ),
      okText: '设为所有者',
      cancelText: '取消',
      okButtonProps: { danger: true },
      onOk: async () => {
        setSettingOwnerId(member.user_id)
        try {
          const data = await apiFetch(
            `/team/workspaces/${selectedAccountId}/members/${encodeURIComponent(member.user_id)}/role`,
            {
              method: 'PATCH',
              body: JSON.stringify({ role: 'owner' }),
            },
          ) as TeamWorkspaceSnapshot
          setSnapshot(data)
          await loadOverview()
          message.success(`已将 ${member.email || member.user_id} 设为 Team 所有者`)
        } catch (error) {
          message.error(`设置所有者失败：${error instanceof Error ? error.message : String(error)}`)
          throw error
        } finally {
          setSettingOwnerId('')
        }
      },
    })
  }

  const setTeamMemberAsMember = (member: RemoteMember) => {
    if (!selectedAccountId) {
      message.warning('请先选择 Team 主号')
      return
    }
    if (!member.user_id) {
      message.warning('该成员缺少远端 user_id，无法设为成员')
      return
    }
    const actorRole =
      snapshot?.owner.role
      || selectedWorkspace?.role
      || selectedCandidate?.role
      || ''
    if (!roleIsOwner(actorRole)) {
      message.warning('只有 Team 所有者可以修改成员角色')
      return
    }

    Modal.confirm({
      title: `将 ${member.email || member.user_id} 设为普通成员？`,
      content: (
        <div>
          <p style={{ marginTop: 0 }}>
            会立即修改 ChatGPT Team 的远端角色。降级成功后，该成员可以继续被踢出团队。
          </p>
          <p style={{ marginBottom: 0 }}>
            不能修改当前操作主号自己的角色。
          </p>
        </div>
      ),
      okText: '设为成员',
      cancelText: '取消',
      okButtonProps: { danger: true },
      onOk: async () => {
        setDemotingOwnerId(member.user_id)
        try {
          const data = await apiFetch(
            `/team/workspaces/${selectedAccountId}/members/${encodeURIComponent(member.user_id)}/role`,
            {
              method: 'PATCH',
              body: JSON.stringify({ role: 'member' }),
            },
          ) as TeamWorkspaceSnapshot
          setSnapshot(data)
          await loadOverview()
          message.success(`已将 ${member.email || member.user_id} 设为普通成员`)
        } catch (error) {
          message.error(`设为成员失败：${error instanceof Error ? error.message : String(error)}`)
          throw error
        } finally {
          setDemotingOwnerId('')
        }
      },
    })
  }

  const refreshPage = async () => {
    await loadOverview()
    if (selectedAccountId && selectedWorkspace) {
      await loadSnapshot(selectedAccountId)
    }
  }

  const showBatchResult = (title: string, result: BatchActionResult) => {
    const failures = (result.items || [])
      .filter((item) => item.ok === false)
      .map((item) => `[${item.id || '-'}] ${item.email || '-'}: ${item.message || '失败'}`)
    if (failures.length === 0) return
    Modal.info({
      title: `${title}失败明细`,
      width: 720,
      content: (
        <pre
          style={{
            margin: 0,
            maxHeight: 320,
            overflow: 'auto',
            whiteSpace: 'pre-wrap',
            wordBreak: 'break-word',
            fontSize: 12,
            lineHeight: 1.5,
          }}
        >
          {failures.join('\n')}
        </pre>
      ),
    })
  }

  const requireSelectedMembers = () => {
    if (selectedMemberAccountIds.length === 0) {
      message.warning('请先勾选池内成员')
      return null
    }
    return selectedMemberAccountIds
  }

  const handleQualityMark = async (markStatus: string, accountIds?: number[]) => {
    const ids = (accountIds || selectedMemberAccountIds)
      .map(Number)
      .filter((value) => Number.isInteger(value) && value > 0)
    if (ids.length === 0) {
      message.warning('请先勾选池内成员')
      return
    }

    setQualityMarkLoading(true)
    try {
      const result = await apiFetch('/accounts/quality-mark', {
        method: 'POST',
        body: JSON.stringify({
          account_ids: ids,
          mark_status: markStatus,
        }),
      }) as { updated: number }
      const actionLabel = markStatus === 'unmarked'
        ? '已清除质量标记'
        : `已标记为${QUALITY_MARK_LABELS[markStatus] || markStatus}`
      message.success(`${actionLabel}：${result.updated} 个账号`)
      setSelectedMemberKeys([])
      await refreshPage()
    } catch (error) {
      message.error(`质量标记失败：${error instanceof Error ? error.message : String(error)}`)
    } finally {
      setQualityMarkLoading(false)
    }
  }

  const runBatchAction = (
    actionId: string,
    label: string,
    confirmText?: string,
    loadingKey = actionId,
  ) => {
    const accountIds = requireSelectedMembers()
    if (!accountIds) return

    const execute = async () => {
      setBatchLoading(loadingKey)
      try {
        const result = await apiFetch(`/actions/chatgpt/${actionId}/batch`, {
          method: 'POST',
          body: JSON.stringify({ account_ids: accountIds, params: {} }),
        }) as BatchActionResult
        const total = Number(result.total || accountIds.length)
        const success = Number(result.success || 0)
        const summary = `成功 ${success} / ${total}`
        if (Number(result.failed || 0) > 0) {
          message.warning(`${label}：${summary}`)
        } else {
          message.success(`${label}：${summary}`)
        }
        showBatchResult(label, result)
        await refreshPage()
      } catch (error) {
        message.error(`${label}失败：${error instanceof Error ? error.message : String(error)}`)
      } finally {
        setBatchLoading('')
      }
    }

    if (confirmText) {
      Modal.confirm({
        title: confirmText,
        content: `将处理 ${accountIds.length} 个池内成员。`,
        okText: '开始',
        cancelText: '取消',
        onOk: execute,
      })
      return
    }
    void execute()
  }

  const runTaskAction = (
    kind: TaskKind,
    title: string,
    endpoint: string,
    body: Record<string, unknown>,
    accountIds = selectedMemberAccountIds,
    confirmText?: string,
  ) => {
    if (accountIds.length === 0) {
      message.warning('请先勾选池内成员')
      return
    }

    const start = async () => {
      setTaskStarting(title)
      try {
        const result = await apiFetch(endpoint, {
          method: 'POST',
          body: JSON.stringify({ ...body, account_ids: accountIds }),
        }) as { task_id: string; total?: number }
        setTaskModal({ open: true, title, kind, taskId: result.task_id })
        message.success(`${title}已开始，共 ${result.total ?? accountIds.length} 个账号`)
      } catch (error) {
        message.error(`${title}启动失败：${error instanceof Error ? error.message : String(error)}`)
      } finally {
        setTaskStarting('')
      }
    }

    Modal.confirm({
      title: confirmText || title,
      content: `将处理 ${accountIds.length} 个池内成员，任务在后台执行，可在日志中查看进度。`,
      okText: '开始',
      cancelText: '取消',
      onOk: start,
    })
  }

  const closeTaskModal = () => {
    setTaskModal((current) => ({ ...current, open: false, taskId: null }))
  }

  const openBackfillRt = () => {
    if (selectedMemberAccountIds.length === 0) {
      message.warning('请先勾选池内成员')
      return
    }
    backfillRtForm.setFieldsValue({
      only_missing_rt: true,
      allow_login: true,
      concurrency: 1,
      delay_seconds: 5,
    })
    setBackfillRtOpen(true)
  }

  const handleBackfillRt = async () => {
    const values = await backfillRtForm.validateFields()
    const accountIds = [...selectedMemberAccountIds]
    if (accountIds.length === 0) {
      message.warning('请先勾选池内成员')
      return
    }

    setBackfillRtStarting(true)
    try {
      const result = await apiFetch('/tasks/backfill-rt', {
        method: 'POST',
        body: JSON.stringify({
          only_missing_rt: values.only_missing_rt !== false,
          allow_login: values.allow_login !== false,
          concurrency: Number(values.concurrency) || 1,
          delay_seconds: Number(values.delay_seconds) || 0,
          account_ids: accountIds,
        }),
      }) as { task_id: string; total?: number }
      setBackfillRtTaskId(result.task_id)
      message.success(`已开始给 ${result.total ?? accountIds.length} 个账号补 RT`)
    } catch (error) {
      message.error(`补 RT 启动失败: ${error instanceof Error ? error.message : String(error)}`)
    } finally {
      setBackfillRtStarting(false)
    }
  }

  const closeBackfillRt = () => {
    setBackfillRtOpen(false)
    setBackfillRtTaskId(null)
    backfillRtForm.resetFields()
  }

  const handleImport = async () => {
    if (!importText.trim()) {
      message.warning('请先粘贴要导入的账号')
      return
    }
    setImportLoading(true)
    try {
      const result = await apiFetch('/accounts/import', {
        method: 'POST',
        body: JSON.stringify({
          platform: 'chatgpt',
          lines: importText.split('\n'),
        }),
      }) as {
        created?: number
        failed?: number
        errors?: Array<{ line: number; message: string }>
        skipped?: Array<{ line: number; email: string; message: string }>
      }
      const created = Number(result.created || 0)
      const failed = Number(result.failed || 0)
      const skipped = result.skipped?.length || 0
      const summary = `新增 ${created} 个，跳过 ${skipped} 个，失败 ${failed} 个`
      if (created > 0) {
        message.success(`导入完成：${summary}`)
        setImportOpen(false)
        setImportText('')
        await loadOverview()
      } else {
        message.warning(`未导入账号：${summary}`)
      }
      const details = [
        ...(result.errors || []).slice(0, 20).map((item) => `第 ${item.line} 行：${item.message}`),
        ...(result.skipped || []).slice(0, 20).map((item) => `第 ${item.line} 行 ${item.email}：${item.message}`),
      ]
      if (details.length > 0) {
        Modal.info({
          title: '导入结果',
          width: 640,
          content: (
            <pre style={{ margin: 0, maxHeight: 300, overflow: 'auto', whiteSpace: 'pre-wrap', fontSize: 12 }}>
              {details.join('\n')}
            </pre>
          ),
        })
      }
    } catch (error) {
      message.error(`导入失败：${error instanceof Error ? error.message : String(error)}`)
    } finally {
      setImportLoading(false)
    }
  }

  const startRotate2fa = () => {
    if (selectedMemberAccountIds.length === 0) {
      message.warning('请先勾选池内成员')
      return
    }
    if (selectedRotatableIds.length === 0) {
      message.warning('所选成员都没有已绑定的旧 2FA 密钥')
      return
    }
    if (selectedRotatableIds.length < selectedMemberAccountIds.length) {
      message.info(`其中 ${selectedMemberAccountIds.length - selectedRotatableIds.length} 个没有旧 TOTP，将跳过`)
    }
    runTaskAction(
      'rotate_2fa',
      '换绑 2FA',
      '/tasks/bind-2fa',
      {
        replace_existing: true,
        only_missing_2fa: false,
        allow_login: true,
        concurrency: 1,
        delay_seconds: 3,
      },
      selectedRotatableIds,
      '确认换绑所选成员的 2FA？',
    )
  }

  const statusSyncMenuItems: MenuProps['items'] = STATUS_SYNC_ACTIONS.map((action) => ({
    key: action.id,
    label: action.label,
  }))

  const uploadMenuItems: MenuProps['items'] = BATCH_UPLOAD_ACTIONS.map((action) => ({
    key: action.id,
    label: action.label,
  }))

  const memberColumns: TableColumnsType<RemoteMember> = [
    {
      title: '成员邮箱',
      dataIndex: 'email',
      key: 'email',
      width: 260,
      fixed: 'left',
      render: (email: string) => (
        <Text strong copyable={email ? { text: email } : false}>
          {email || '-'}
        </Text>
      ),
    },
    {
      title: '工作区角色',
      dataIndex: 'role',
      key: 'role',
      width: 120,
      render: (role: string) => {
        const meta = roleMeta(role)
        return <Tag color={meta.color}>{meta.label}</Tag>
      },
    },
    {
      title: '远端状态',
      dataIndex: 'status',
      key: 'status',
      width: 110,
      render: (status: string) => <Tag>{status || 'active'}</Tag>,
    },
    {
      title: '账号池',
      dataIndex: 'local_account',
      key: 'local_account',
      width: 220,
      render: (account: AccountRef | null) => <PoolAccountCell account={account} />,
    },
    {
      title: '套餐',
      key: 'plan',
      width: 100,
      render: (_, record) => planTag(record.local_account?.plan),
    },
    {
      title: '标记',
      key: 'account_marks',
      width: 190,
      render: (_, record) => {
        const account = record.local_account
        if (!account) return <Tag>未入池</Tag>
        const quality = qualityMarkMeta(account.quality_status)
        const cleanup = cleanupStatusMeta(account.cleanup_status)
        const qualityTitle = [
          account.quality_note || '',
          account.quality_marked_at ? `标记时间：${formatTime(account.quality_marked_at)}` : '',
          '点击可修改质量标记',
        ].filter(Boolean).join('\n')
        return (
          <Space size={[4, 2]} wrap>
            <Dropdown
              trigger={['click']}
              menu={{
                items: QUALITY_MARK_ACTIONS,
                onClick: ({ key }) => void handleQualityMark(key, [account.account_id]),
              }}
            >
              <Tag
                color={quality.color}
                style={{ cursor: 'pointer', marginInlineEnd: 0 }}
                title={qualityTitle}
              >
                {quality.label}
              </Tag>
            </Dropdown>
            <Tag
              color={cleanup.color}
              style={{ marginInlineEnd: 0 }}
              title={account.cleanup_reason || cleanup.label}
            >
              {cleanup.label}
            </Tag>
          </Space>
        )
      },
    },
    {
      title: '2FA',
      key: 'two_factor',
      width: 95,
      render: (_, record) => twoFactorTag(record.local_account?.two_factor),
    },
    {
      title: '接码',
      key: 'sms',
      width: 90,
      render: (_, record) => (
        record.local_account?.sms_verified
          ? <Tag color="success">已接码</Tag>
          : <Tag>无记录</Tag>
      ),
    },
    {
      title: 'RT',
      key: 'refresh_token',
      width: 90,
      render: (_, record) => (
        record.local_account?.has_refresh_token
          ? <Tag color="success">已补</Tag>
          : <Tag color="warning">缺失</Tag>
      ),
    },
    {
      title: '操作',
      key: 'actions',
      width: 220,
      fixed: 'right',
      render: (_, record) => {
        const actorIsOwner = roleIsOwner(
          snapshot?.owner.role
          || selectedWorkspace?.role
          || selectedCandidate?.role
          || '',
        )
        const isCurrentOwner = Boolean(
          snapshot?.owner.email
          && record.email
          && snapshot.owner.email.toLowerCase() === record.email.toLowerCase()
        )
        const memberIsOwner = roleIsOwner(record.role)
          || isCurrentOwner
        if (memberIsOwner) {
          if (isCurrentOwner || !record.user_id || !actorIsOwner) {
            return <Tag color="gold">主号</Tag>
          }
          return (
            <Button
              type="link"
              size="small"
              icon={<UserSwitchOutlined />}
              loading={demotingOwnerId === record.user_id}
              disabled={Boolean(demotingOwnerId) && demotingOwnerId !== record.user_id}
              style={{ paddingInline: 0 }}
              onClick={() => setTeamMemberAsMember(record)}
            >
              设为成员
            </Button>
          )
        }
        if (!record.user_id) return <Tag>缺少 ID</Tag>
        return (
          <Space size={0} wrap>
            <Button
              type="link"
              size="small"
              icon={<CrownOutlined />}
              loading={settingOwnerId === record.user_id}
              disabled={
                !actorIsOwner
                || (Boolean(settingOwnerId) && settingOwnerId !== record.user_id)
              }
              title={
                actorIsOwner
                  ? '修改 ChatGPT Team 的远端所有者角色'
                  : '只有 Team 所有者可以设置所有者'
              }
              style={{ paddingInline: 0 }}
              onClick={() => setTeamMemberOwner(record)}
            >
              设置所有者
            </Button>
            <Popconfirm
              title={`将 ${record.email || record.user_id} 踢出团队？`}
              description="会立即移除远端 Team 成员，本地账号不会被删除。"
              okText="踢出"
              cancelText="取消"
              okButtonProps={{ danger: true }}
              onConfirm={() => void removeTeamMember(record)}
            >
              <Button
                danger
                type="link"
                size="small"
                icon={<UserDeleteOutlined />}
                loading={removingMemberId === record.user_id}
                disabled={Boolean(removingMemberId) && removingMemberId !== record.user_id}
                style={{ paddingInline: 0 }}
              >
                踢出团队
              </Button>
            </Popconfirm>
          </Space>
        )
      },
    },
  ]

  const inviteColumns: TableColumnsType<RemoteInvite> = [
    {
      title: '待邀请邮箱',
      dataIndex: 'email',
      key: 'email',
      width: 260,
      render: (email: string) => (
        <Text strong copyable={email ? { text: email } : false}>
          {email || '-'}
        </Text>
      ),
    },
    {
      title: '角色',
      dataIndex: 'role',
      key: 'role',
      width: 120,
      render: (role: string) => {
        const meta = roleMeta(role)
        return <Tag color={meta.color}>{meta.label}</Tag>
      },
    },
    {
      title: '席位',
      dataIndex: 'seat_type',
      key: 'seat_type',
      width: 120,
      render: (seatType: string) => seatType || 'default',
    },
    {
      title: '账号池',
      dataIndex: 'local_account',
      key: 'local_account',
      width: 220,
      render: (account: AccountRef | null) => <PoolAccountCell account={account} />,
    },
    {
      title: '邀请时间',
      dataIndex: 'invited_at',
      key: 'invited_at',
      width: 180,
      render: (value: string) => formatTime(value),
    },
    {
      title: '操作',
      key: 'actions',
      width: 210,
      render: (_, record) => {
        const accountId = record.local_account?.account_id
        if (!accountId) return <Tag>未入池</Tag>
        return (
          <Space size={4}>
            <Button
              size="small"
              type="primary"
              ghost
              loading={acceptingInviteAccountId === accountId}
              disabled={decliningInviteBulk}
              onClick={() => void acceptPendingInvite(accountId)}
            >
              接受邀请
            </Button>
            <Popconfirm
              title="拒绝这个邀请？"
              description="拒绝后该邮箱需要重新邀请才能加入。"
              okText="拒绝"
              cancelText="取消"
              okButtonProps={{ danger: true }}
              onConfirm={() => void declineInvites([record])}
            >
              <Button
                size="small"
                danger
                loading={decliningInviteKey === inviteRowKey(record)}
                disabled={decliningInviteBulk}
              >
                拒绝邀请
              </Button>
            </Popconfirm>
          </Space>
        )
      },
    },
  ]

  const counts = snapshot?.counts
  const selectableInvites = (snapshot?.invites || []).filter(
    (item) => Boolean(item.local_account?.account_id),
  )
  const selectedInvites = selectableInvites.filter(
    (item) => selectedInviteKeys.includes(inviteRowKey(item)),
  )
  const selectedInviteAccountIds = selectedInvites.map(
    (item) => Number(item.local_account?.account_id),
  )
  const pendingCandidates = useMemo(() => {
    const workspaceOwnerIds = new Set(
      (overview?.workspaces || []).map((item) => item.owner_account_id),
    )
    const workspaceMemberEmails = new Set(
      (overview?.workspaces || []).flatMap((item) => (
        (item.member_emails || []).map((email) => email.toLowerCase())
      )),
    )
    return (overview?.candidates || []).filter(
      (item) => (
        !workspaceOwnerIds.has(item.account_id)
        && !workspaceMemberEmails.has(item.email.toLowerCase())
        && (item.team_hint || item.owner_hint)
      ),
    )
  }, [overview])
  const cachedMemberTotal = (overview?.workspaces || [])
    .reduce((sum, item) => sum + Number(item.member_count || 0), 0)
  const cachedPendingTotal = (overview?.workspaces || [])
    .reduce((sum, item) => sum + Number(item.pending_count || 0), 0)
  const selectedOwnerRole =
    snapshot?.owner.role
    || selectedWorkspace?.role
    || selectedCandidate?.role
    || ''
  const inviteCandidateOptions = useMemo(() => {
    const existingEmails = new Set([
      ...(snapshot?.members || []).map((item) => item.email.toLowerCase()),
      ...(snapshot?.invites || []).map((item) => item.email.toLowerCase()),
    ])
    return (overview?.candidates || [])
      .filter((item) => item.account_id !== selectedAccountId)
      .map((item) => {
        const existing = existingEmails.has(item.email.toLowerCase())
        const missingSms = !item.sms_verified
        return {
          value: item.account_id,
          disabled: existing || missingSms,
          label: [
            item.email,
            item.plan,
            existing ? '已在 Team/待邀请' : '',
            missingSms ? '无接码记录' : '',
          ].filter(Boolean).join(' · '),
        }
      })
  }, [overview, selectedAccountId, snapshot])

  return (
    <div className="admin-page team-accounts-page">
      <div className="team-page-bar">
        <div className="team-page-bar-title">主号与工作区</div>
        <Space size={6} wrap>
          <Button
            size="small"
            icon={<ReloadOutlined />}
            loading={loadingOverview}
            onClick={() => void refreshPage()}
          >
            刷新
          </Button>
          <Button
            size="small"
            type="primary"
            icon={<UserAddOutlined />}
            disabled={
              !selectedAccountId
              || !selectedWorkspace?.workspace_id
              || !roleCanInvite(selectedOwnerRole)
            }
            onClick={() => {
              setInviteAccountIds([])
              setInviteEmailsText('')
              setInviteTaskId(null)
              setInviteOpen(true)
            }}
          >
            协议邀请入组
          </Button>
          <Button
            size="small"
            icon={<TeamOutlined />}
            onClick={() => navigate('/accounts/chatgpt')}
          >
            账号池
          </Button>
        </Space>
      </div>

      <div className="team-stat-strip">
        <div className="team-stat">
          <span className="team-stat-label">已同步工作区</span>
          <span className="team-stat-value">{overview?.workspace_count ?? '-'}</span>
          <span className="team-stat-hint">{overview?.candidate_count ?? 0} 个可检测</span>
        </div>
        <div className="team-stat">
          <span className="team-stat-label">远端成员</span>
          <span className="team-stat-value">{counts?.members ?? cachedMemberTotal}</span>
          <span className="team-stat-hint">{counts?.pool_members ?? 0} 个已在池</span>
        </div>
        <div className="team-stat">
          <span className="team-stat-label">待接受邀请</span>
          <span className="team-stat-value">{counts?.pending_invites ?? cachedPendingTotal}</span>
          <span className="team-stat-hint">按工作区接口</span>
        </div>
        <div className="team-stat">
          <span className="team-stat-label">未入池成员</span>
          <span className="team-stat-value">{counts?.external_members ?? '-'}</span>
          <span className="team-stat-hint">远端有、池内无</span>
        </div>
      </div>

      {loadingOverview && !overview ? (
        <Card className="admin-panel">
          <div className="team-loading"><Spin /></div>
        </Card>
      ) : (
        <div className="team-account-layout">
          <Card
            className="admin-panel team-workspace-panel"
            title="主号与工作区"
            extra={(
              <Text type="secondary">
                {(overview?.workspaces.length || 0)} 个工作区
                {pendingCandidates.length ? ` · ${pendingCandidates.length} 个待检测` : ''}
              </Text>
            )}
          >
            {(overview?.workspaces.length || pendingCandidates.length) ? (
              <div className="team-workspace-list">
                {(overview?.workspaces || []).map((workspace) => (
                  <button
                    key={workspace.workspace_id}
                    type="button"
                    className={`team-workspace-option${
                      workspace.workspace_id === selectedWorkspaceId ? ' is-active' : ''
                    }`}
                    aria-pressed={workspace.workspace_id === selectedWorkspaceId}
                    onClick={() => selectAccount(
                      workspace.owner_account_id,
                      workspace.workspace_id,
                    )}
                  >
                    <span className="team-workspace-option-head">
                      <strong>{workspace.workspace_name || workspace.workspace_id}</strong>
                      {planTag(workspace.plan_type || workspace.plan, workspace.status, workspace.reason)}
                    </span>
                    {workspace.reason && <span>{workspace.reason}</span>}
                    <span>{workspace.owner_email}</span>
                    <span className="team-workspace-option-meta">
                      {workspace.member_count} 名成员 · {workspace.pending_count} 个待邀请
                    </span>
                    <span className="team-workspace-option-time">
                      同步于 {formatTime(workspace.checked_at)}
                    </span>
                  </button>
                ))}
                {pendingCandidates.length ? (
                  <>
                    <div className="team-source-help" style={{ marginTop: 6 }}>
                      待检测主号
                    </div>
                    {pendingCandidates.map((candidate) => (
                      <button
                        key={`candidate-${candidate.account_id}`}
                        type="button"
                        className={`team-workspace-option${
                          selectedAccountId === candidate.account_id ? ' is-active' : ''
                        }`}
                        aria-pressed={selectedAccountId === candidate.account_id}
                        onClick={() => selectAccount(candidate.account_id)}
                      >
                        <span className="team-workspace-option-head">
                          <strong>{candidate.email}</strong>
                          {planTag(candidate.plan)}
                        </span>
                        <span>
                          {candidate.owner_hint ? 'Team owner/admin 候选' : 'Team 候选'}
                          {' · '}
                          {candidate.login_sources.length ? '已有登录凭据' : '待登录'}
                        </span>
                      </button>
                    ))}
                  </>
                ) : null}
              </div>
            ) : (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description="没有可检测的 Team 主号"
              />
            )}
          </Card>

          <div className="team-detail-column">
            {!selectedCandidate && !snapshot ? (
              <Card className="admin-panel">
                <Empty
                  image={Empty.PRESENTED_IMAGE_SIMPLE}
                  description="账号池中没有带登录凭据的 ChatGPT 账号"
                />
              </Card>
            ) : loadingSnapshot ? (
              <Card className="admin-panel">
                <div className="team-loading"><Spin /></div>
              </Card>
            ) : !snapshot ? (
              <Card className="admin-panel" title="检测 Team 主号">
                {snapshotError ? (
                  <Alert
                    type="error"
                    showIcon
                    style={{ marginBottom: 14 }}
                    message="读取工作区缓存失败"
                    description={snapshotError}
                  />
                ) : null}
                <Alert
                  type="info"
                  showIcon
                  message="这个账号还没有同步记录"
                  description={(
                    <Space direction="vertical" size={4}>
                      <Text>{selectedCandidate?.email || '-'}</Text>
                      <Text type="secondary">
                        点击下方“开始同步”。系统会调用 ChatGPT accounts/check、/users 和 /invites。
                      </Text>
                    </Space>
                  )}
                />
                <div className="team-empty-actions">
                  {selectedCandidate
                    && selectedCandidate.login_sources.length === 0
                    && selectedCandidate.can_password_login ? (
                      <Button
                        icon={<LoginOutlined />}
                        loading={loginStarting}
                        onClick={() => void startSelectedLogin()}
                      >
                        登录此主号
                      </Button>
                    ) : null}
                  <Button
                    type="primary"
                    icon={<SyncOutlined />}
                    loading={syncing}
                    onClick={() => void syncSelected()}
                  >
                    开始同步
                  </Button>
                  {selectedWorkspace ? (
                    <Button
                      danger
                      icon={<DeleteOutlined />}
                      loading={deletingTeam}
                      onClick={confirmDeleteTeam}
                    >
                      删除团队
                    </Button>
                  ) : null}
                </div>
              </Card>
            ) : (
              <>
                <Card
                  className="admin-panel"
                  title={(
                    <Space wrap>
                      <UserSwitchOutlined />
                      <span>{snapshot.workspace.workspace_name || snapshot.workspace.workspace_id}</span>
                      {planTag(
                        snapshot.workspace.plan_type || snapshot.workspace.plan,
                        selectedWorkspace?.status || snapshot.workspace.status,
                        selectedWorkspace?.reason || snapshot.workspace.reason,
                      )}
                    </Space>
                  )}
                  extra={(
                    <Space>
                      {selectedCandidate
                        && selectedCandidate.login_sources.length === 0
                        && selectedCandidate.can_password_login ? (
                          <Button
                            icon={<LoginOutlined />}
                            loading={loginStarting}
                            onClick={() => void startSelectedLogin()}
                          >
                            登录
                          </Button>
                        ) : null}
                      <Button
                        danger
                        icon={<DeleteOutlined />}
                        loading={deletingTeam}
                        onClick={confirmDeleteTeam}
                      >
                        删除团队
                      </Button>
                      <Button
                        icon={<SyncOutlined />}
                        loading={syncing}
                        onClick={() => void syncSelected()}
                      >
                        重新同步
                      </Button>
                    </Space>
                  )}
                >
                  <Descriptions column={{ xs: 1, sm: 2, lg: 3 }} size="small">
                    <Descriptions.Item label="Team 主号">
                      <Text copyable style={{ wordBreak: 'break-all' }}>{snapshot.owner.email}</Text>
                    </Descriptions.Item>
                    <Descriptions.Item label="主号角色">
                      {(() => {
                        const meta = roleMeta(snapshot.owner.role || snapshot.workspace.role)
                        return <Tag color={meta.color}>{meta.label}</Tag>
                      })()}
                    </Descriptions.Item>
                    <Descriptions.Item label="工作区 ID">
                      <Text copyable>{snapshot.workspace.workspace_id}</Text>
                    </Descriptions.Item>
                    <Descriptions.Item label="上次同步">
                      {formatTime(snapshot.checked_at)}
                    </Descriptions.Item>
                    <Descriptions.Item label="订阅有效期">
                      {snapshot.workspace.subscription_active_until
                        ? formatTime(snapshot.workspace.subscription_active_until)
                        : '-'}
                    </Descriptions.Item>
                    <Descriptions.Item label="账号池匹配">
                      {snapshot.counts.pool_members}/{snapshot.counts.members}
                    </Descriptions.Item>
                    <Descriptions.Item label="主号登录态">
                      <Space size={[4, 4]} wrap>
                        {snapshot.owner.login_sources.length
                          ? snapshot.owner.login_sources.map((source) => (
                            <Tag key={source}>{source}</Tag>
                          ))
                          : <Tag color="error">无可用凭据</Tag>}
                      </Space>
                    </Descriptions.Item>
                    <Descriptions.Item label="本地待校正账号">
                      {snapshot.counts.local_only_members}
                    </Descriptions.Item>
                  </Descriptions>
                  {snapshot.warnings.length ? (
                    <Alert
                      type="warning"
                      showIcon
                      message="部分数据未完整读取"
                      description={snapshot.warnings.join('；')}
                    />
                  ) : null}
                </Card>

                {snapshotError ? (
                  <Alert
                    type="warning"
                    showIcon
                    message="远端同步失败，当前显示缓存"
                    description={snapshotError}
                  />
                ) : null}

                <Card
                  className="admin-panel"
                  title={(
                    <Space>
                      <span>远端成员</span>
                      <Tag>{snapshot.members.length}</Tag>
                    </Space>
                  )}
                >
                  <div className="team-member-toolbar">
                    <Text type="secondary" className="team-member-selection">
                      {selectedMemberAccountIds.length
                        ? `已选 ${selectedMemberAccountIds.length} 个池内成员`
                        : '勾选池内成员后可批量操作'}
                    </Text>
                    <Space size={4} wrap>
                      <Dropdown
                        trigger={['click']}
                        disabled={selectedMemberAccountIds.length === 0}
                        menu={{
                          items: statusSyncMenuItems,
                          onClick: ({ key }) => {
                            const action = STATUS_SYNC_ACTIONS.find((item) => item.id === key)
                            if (action) runBatchAction(action.id, action.label)
                          },
                        }}
                      >
                        <Button
                          size="small"
                          icon={<SyncOutlined />}
                          loading={batchLoading === 'probe_local_status'}
                          disabled={selectedMemberAccountIds.length === 0}
                        >
                          状态同步
                        </Button>
                      </Dropdown>
                      <Button
                        size="small"
                        icon={<SyncOutlined />}
                        loading={batchLoading === 'rt_probe'}
                        disabled={selectedMemberAccountIds.length === 0}
                        onClick={() => runBatchAction('probe_local_status', 'RT 测活', undefined, 'rt_probe')}
                      >
                        RT 测活
                      </Button>
                      <Button
                        size="small"
                        icon={<KeyOutlined />}
                        loading={taskStarting === '密码 + 2FA 登录'}
                        disabled={selectedMemberAccountIds.length === 0}
                        onClick={() => runTaskAction(
                          'chatgpt_login',
                          '密码 + 2FA 登录',
                          '/tasks/chatgpt-login',
                          { only_missing_login: true, concurrency: 1, delay_seconds: 3 },
                        )}
                      >
                        密码 + 2FA 登录
                      </Button>
                      <Button
                        size="small"
                        icon={<KeyOutlined />}
                        loading={backfillRtStarting}
                        disabled={selectedMemberAccountIds.length === 0}
                        onClick={openBackfillRt}
                      >
                        补 RT
                      </Button>
                      <Button
                        size="small"
                        icon={<KeyOutlined />}
                        loading={taskStarting === '绑定 2FA'}
                        disabled={selectedMemberAccountIds.length === 0}
                        onClick={() => runTaskAction(
                          'bind_2fa',
                          '绑定 2FA',
                          '/tasks/bind-2fa',
                          { only_missing_2fa: true, allow_login: true, concurrency: 1, delay_seconds: 3 },
                        )}
                      >
                        绑定 2FA
                      </Button>
                      <Button
                        size="small"
                        icon={<SafetyCertificateOutlined />}
                        loading={taskStarting === '换绑 2FA'}
                        disabled={selectedRotatableIds.length === 0}
                        onClick={startRotate2fa}
                      >
                        换绑 2FA
                      </Button>
                      <Dropdown
                        trigger={['click']}
                        disabled={selectedMemberAccountIds.length === 0}
                        menu={{
                          items: QUALITY_MARK_ACTIONS,
                          onClick: ({ key }) => void handleQualityMark(key),
                        }}
                      >
                        <Button
                          size="small"
                          icon={<FilterOutlined />}
                          loading={qualityMarkLoading}
                          disabled={selectedMemberAccountIds.length === 0}
                        >
                          标记
                        </Button>
                      </Dropdown>
                      <Dropdown
                        trigger={['click']}
                        disabled={selectedMemberAccountIds.length === 0}
                        menu={{
                          items: uploadMenuItems,
                          onClick: ({ key }) => {
                            const action = BATCH_UPLOAD_ACTIONS.find((item) => item.id === key)
                            if (action) runBatchAction(action.id, action.label, `确认${action.label}？`)
                          },
                        }}
                      >
                        <Button
                          size="small"
                          icon={<UploadOutlined />}
                          loading={batchLoading.startsWith('upload_')}
                          disabled={selectedMemberAccountIds.length === 0}
                        >
                          上传
                        </Button>
                      </Dropdown>
                      <Button
                        size="small"
                        icon={<UploadOutlined />}
                        onClick={() => setImportOpen(true)}
                      >
                        导入
                      </Button>
                      <Button
                        size="small"
                        icon={<DownloadOutlined />}
                        disabled={selectedMemberAccountIds.length === 0}
                        onClick={() => setExportOpen(true)}
                      >
                        导出
                      </Button>
                      <Button
                        size="small"
                        danger
                        icon={<LogoutOutlined />}
                        loading={leavingMembers}
                        disabled={selectedMemberAccountIds.length === 0}
                        onClick={() => {
                          Modal.confirm({
                            title: `让所选 ${selectedMemberAccountIds.length} 个账号退出这个 Team？`,
                            content: '只清除本地 Team 绑定，账号本身不会被删除；远端已封禁时无法再请求退出。',
                            okText: '退出所选',
                            okButtonProps: { danger: true },
                            cancelText: '取消',
                            onOk: () => void leaveTeamMembers(selectedMemberAccountIds, '退出所选'),
                          })
                        }}
                      >
                        退出所选
                      </Button>
                      <Button
                        size="small"
                        danger
                        icon={<LogoutOutlined />}
                        loading={leavingMembers}
                        disabled={workspacePoolAccountIds.length === 0}
                        onClick={() => {
                          Modal.confirm({
                            title: `让全部 ${workspacePoolAccountIds.length} 个池内成员退出这个 Team？`,
                            content: '逐个清除本地 Team 绑定，账号本身不会被删除。',
                            okText: '全部退出',
                            okButtonProps: { danger: true },
                            cancelText: '取消',
                            onOk: () => void leaveTeamMembers(workspacePoolAccountIds, '全部退出'),
                          })
                        }}
                      >
                        全部退出
                      </Button>
                    </Space>
                  </div>
                  <Table
                    className="admin-table team-member-table"
                    rowKey={(record) => (
                      record.local_account
                        ? `acc:${record.local_account.account_id}`
                        : `ext:${record.user_id}:${record.email}`
                    )}
                    size="small"
                    columns={memberColumns}
                    dataSource={snapshot.members}
                    pagination={false}
                    rowSelection={{
                      selectedRowKeys: selectedMemberKeys,
                      onChange: (keys) => setSelectedMemberKeys(keys.map(String)),
                      getCheckboxProps: (record) => ({
                        disabled: !record.local_account,
                      }),
                    }}
                    scroll={{ x: 1540 }}
                    locale={{ emptyText: '远端成员列表为空' }}
                  />
                </Card>

                <Card
                  className="admin-panel"
                  title={(
                    <Space>
                      <span>待接受邀请</span>
                      <Tag color={snapshot.invites.length ? 'warning' : 'default'}>
                        {snapshot.invites.length}
                      </Tag>
                    </Space>
                  )}
                  extra={snapshot.invites.length ? (
                    <Space>
                      <Button
                        size="small"
                        loading={acceptingInviteBulk}
                        disabled={!selectableInvites.length || acceptingInviteBulk || decliningInviteBulk}
                        onClick={() => void startAcceptInvites(
                          selectableInvites.map((item) => Number(item.local_account?.account_id)),
                          true,
                        )}
                      >
                        全部接受
                      </Button>
                      <Button
                        size="small"
                        type="primary"
                        loading={acceptingInviteBulk}
                        disabled={!selectedInviteAccountIds.length || acceptingInviteBulk || decliningInviteBulk}
                        onClick={() => void startAcceptInvites(selectedInviteAccountIds, true)}
                      >
                        接受所选 ({selectedInviteAccountIds.length})
                      </Button>
                      <Button
                        size="small"
                        danger
                        loading={decliningInviteBulk}
                        disabled={!selectedInvites.length || decliningInviteBulk || acceptingInviteBulk}
                        onClick={() => void declineInvites(selectedInvites, true)}
                      >
                        拒绝所选 ({selectedInvites.length})
                      </Button>
                    </Space>
                  ) : null}
                >
                  {snapshot.invites.length ? (
                    <Alert
                      type="info"
                      showIcon
                      style={{ marginBottom: 12 }}
                      message="待接受邀请需要成员账号有可用登录态"
                      description="行尾“接受邀请”会先用 refresh_token 或 session_token 刷新过期登录态；两者都不可用时才用邮箱密码 + TOTP/邮箱验证码补登录。"
                    />
                  ) : null}
                  <Table
                    className="admin-table"
                    rowKey={inviteRowKey}
                    size="small"
                    columns={inviteColumns}
                    dataSource={snapshot.invites}
                    pagination={false}
                    rowSelection={{
                      selectedRowKeys: selectedInviteKeys,
                      onChange: (keys) => setSelectedInviteKeys(keys.map(String)),
                      getCheckboxProps: (record) => ({
                        disabled: !record.local_account?.account_id,
                      }),
                    }}
                    scroll={{ x: 1200 }}
                    locale={{ emptyText: '没有待接受邀请' }}
                  />
                </Card>

                {snapshot.local_only_members.length && !snapshot.cache_stale ? (
                  <Alert
                    type="warning"
                    showIcon
                    message="本地记录与远端成员不一致"
                    description={
                      `${snapshot.local_only_members.length} 个账号本地仍标记了该工作区，但当前远端快照没有返回它们。`
                      + ' 若刚完成入组，请重新同步；同步后仍存在时，说明这些账号可能已被移出工作区，不能当作远端成员。'
                    }
                    action={(
                      <Button
                        size="small"
                        icon={<SyncOutlined />}
                        loading={syncing}
                        onClick={() => void syncSelected()}
                      >
                        同步远端
                      </Button>
                    )}
                  />
                ) : null}
              </>
            )}
          </div>
        </div>
      )}

      <Modal
        title="登录 Team 主号"
        open={loginOpen}
        onCancel={closeLoginModal}
        footer={null}
        width={loginTaskId ? 720 : 520}
        maskClosable={false}
      >
        {loginTaskId ? (
          <TaskLogPanel
            taskId={loginTaskId}
            kind="chatgpt_login"
            onDone={() => {
              void loadOverview()
            }}
            fitHeight
          />
        ) : (
          <Space direction="vertical" size={12} style={{ display: 'flex' }}>
            <Alert
              type="info"
              showIcon
              message="正在创建主号登录任务"
              description="登录成功后会回填 AT、RT 和 Session Token。关闭日志不会停止后台任务。"
            />
            <Spin />
          </Space>
        )}
      </Modal>

      <Modal
        title="邀请账号池成员或外部邮箱入 Team"
        open={inviteOpen}
        onCancel={closeInviteModal}
        onOk={() => void startInviteTask()}
        okText="发送邀请"
        cancelText="关闭"
        confirmLoading={inviteStarting}
        okButtonProps={{
          disabled:
            Boolean(inviteTaskId)
            || !selectedWorkspace?.workspace_id
            || (inviteAccountIds.length === 0 && !inviteEmailsText.trim()),
        }}
        footer={inviteTaskId ? null : undefined}
        maskClosable={false}
        width={760}
      >
        {inviteTaskId ? (
          <TaskLogPanel
            taskId={inviteTaskId}
            kind="team_invite"
            onDone={() => {
              void syncSelected({ silent: true })
            }}
            fitHeight
          />
        ) : (
          <Space direction="vertical" size={14} style={{ display: 'flex' }}>
            <Alert
              type="info"
              showIcon
              message="邀请优先使用主号已保存的登录态"
              description={
                [
                  snapshot?.owner.email
                    || selectedWorkspace?.owner_email
                    || selectedCandidate?.email
                    || '当前未选择主号',
                  selectedWorkspace
                    ? `工作区：${selectedWorkspace.workspace_name || selectedWorkspace.workspace_id}`
                    : '',
                ].filter(Boolean).join(' · ')
              }
            />
            <div>
              <Text strong>选择要邀请的已接码账号</Text>
              <Select
                mode="multiple"
                showSearch
                maxTagCount="responsive"
                optionFilterProp="label"
                value={inviteAccountIds}
                onChange={setInviteAccountIds}
                options={inviteCandidateOptions}
                placeholder="只显示账号池内可邀请账号；已在 Team 或无接码记录的账号不可选"
                style={{ width: '100%', marginTop: 6 }}
              />
            </div>
            <div>
              <Text strong>外部邮箱</Text>
              <Input.TextArea
                value={inviteEmailsText}
                onChange={(event) => setInviteEmailsText(event.target.value)}
                rows={3}
                placeholder="输入不在账号池里的邮箱，可一次输入多个，例如：friend@example.com"
                style={{ marginTop: 6 }}
              />
              <Text type="secondary">
                外部邮箱只会收到邀请，不会加入本地账号池。对方接受后可点击“重新同步”在待接受或远端成员列表中查看。
              </Text>
            </div>
            <div>
              <Text strong>席位类型</Text>
              <Select
                value={inviteSeatType}
                onChange={setInviteSeatType}
                style={{ width: '100%', marginTop: 6 }}
                options={[
                  { value: 'default', label: 'Default seat（固定席位）' },
                  { value: 'usage_based', label: 'Usage-based seat（按量席位）' },
                ]}
              />
            </div>
            <Alert
              type="warning"
              showIcon
              message="缺少登录态的成员会先用邮箱密码登录"
              description="已绑 TOTP 的账号使用密码 + TOTP。没有 TOTP 时会尝试账号池里的收件通道获取邮箱验证码。每个成员随后用自己的登录态接受邀请。"
            />
            <Alert
              type="info"
              showIcon
              message="外部邮箱不需要账号池登录态"
              description="填入外部邮箱后，主号会直接发送邀请。外部邮箱不会自动接受，也不需要保存在账号池中。"
            />
          </Space>
        )}
      </Modal>

      <Modal
        title="接受 Team 邀请"
        open={acceptOpen}
        onCancel={closeAcceptModal}
        footer={null}
        width={acceptTaskId ? 760 : 520}
        maskClosable={false}
      >
        {acceptTaskId ? (
          <TaskLogPanel
            taskId={acceptTaskId}
            kind="team_invite"
            onDone={() => {
              void syncSelected({ silent: true })
            }}
            fitHeight
          />
        ) : (
          <Space direction="vertical" size={12} style={{ display: 'flex' }}>
            <Alert
              type="info"
              showIcon
              message="正在创建接受邀请任务"
              description="只调用工作区的接受邀请接口，不会重新发送邀请。关闭日志不会停止后台任务。"
            />
            <Spin />
          </Space>
        )}
      </Modal>

      <Modal
        title="批量补 RT"
        open={backfillRtOpen}
        onCancel={closeBackfillRt}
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
                `处理所选 ${selectedMemberAccountIds.length} 个池内成员`
                + (selectedMissingRtCount > 0 ? `（其中缺 RT ${selectedMissingRtCount} 个）` : '')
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
                <Button type="primary" htmlType="submit" block loading={backfillRtStarting}>
                  开始补 RT
                </Button>
              </Form.Item>
            </Form>
          </>
        ) : (
          <TaskLogPanel
            taskId={backfillRtTaskId}
            kind="backfill_rt"
            onDone={() => { void refreshPage() }}
            fitHeight
          />
        )}
      </Modal>

      <Modal
        title={taskModal.title}
        open={taskModal.open}
        onCancel={closeTaskModal}
        footer={null}
        width={760}
        maskClosable={false}
      >
        {taskModal.taskId ? (
          <TaskLogPanel
            taskId={taskModal.taskId}
            kind={taskModal.kind}
            onDone={() => { void refreshPage() }}
            fitHeight
          />
        ) : null}
      </Modal>

      <Modal
        title="导入账号到 ChatGPT 账号池"
        open={importOpen}
        onCancel={() => {
          setImportOpen(false)
          setImportText('')
        }}
        onOk={() => void handleImport()}
        okText="开始导入"
        cancelText="取消"
        confirmLoading={importLoading}
        width={620}
        maskClosable={false}
      >
        <div className="team-import-help">
          每行一个账号，支持 <code>邮箱----密码</code>、<code>邮箱----密码----2FA密钥</code>，
          也兼容项目导出的完整格式。导入后刷新页面即可在账号池中检测。
          <br />
          单行 JSON 对象必填 <code>email</code> 和 <code>password</code>，可带 <code>2fa</code>、<code>phone</code> 和 Token 等字段。
        </div>
        <Input.TextArea
          value={importText}
          onChange={(event) => setImportText(event.target.value)}
          rows={9}
          placeholder="粘贴多行账号..."
          style={{ fontFamily: 'monospace', fontSize: 12 }}
        />
      </Modal>

      <AccountExportModal
        open={exportOpen}
        onClose={() => setExportOpen(false)}
        filters={{ platform: 'chatgpt' }}
        selectedIds={selectedMemberAccountIds}
        filteredTotal={0}
        allowFilteredScope={false}
      />
    </div>
  )
}

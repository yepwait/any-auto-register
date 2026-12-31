import { useCallback, useState } from 'react'
import { ReloadOutlined } from '@ant-design/icons'
import { Alert, Button, Card, Input, Select, Space, Table, Tag } from 'antd'
import type { TableColumnsType } from 'antd'
import { getMailImportSnapshot, type MailImportSnapshot, type MailImportSnapshotItem } from '@/api/mailImports'
import { AdminPageHeader } from '@/components/admin/AdminPage'
import MailPoolStats from '@/components/MailPoolStats'
import { usePollingRequest } from '@/hooks/usePollingRequest'
import { MAIL_IMPORT_SOURCE_OPTIONS, type MailImportSource } from '@/lib/mailImport'

type PoolSelection = 'microsoft' | MailImportSource

const PREVIEW_LIMIT = 500
const POOL_OPTIONS = [{ value: 'microsoft' as const, label: '全部微软号池（含 MailAPI）' }, ...MAIL_IMPORT_SOURCE_OPTIONS]
const MICROSOFT_STATUS_TAGS = {
  available: { label: '可用', color: 'success' },
  in_use: { label: '使用中', color: 'processing' },
  used: { label: '已使用', color: 'blue' },
  failed: { label: '失败', color: 'error' },
  disabled: { label: '禁用', color: 'default' },
  other: { label: '其他状态', color: 'default' },
}
const APPLEMAIL_STATUS_TAGS = {
  used: { label: '已注册', color: 'blue' },
  available: { label: '尚未注册', color: 'default' },
}
type MailPoolStatus = keyof typeof MICROSOFT_STATUS_TAGS
type StatusFilter = 'all' | MailPoolStatus

function statusOptions(tags: Record<string, { label: string }>) {
  return [
    { value: 'all', label: '全部状态' },
    ...Object.entries(tags).map(([value, tag]) => ({ value, label: tag.label })),
  ]
}

const MICROSOFT_STATUS_OPTIONS = statusOptions(MICROSOFT_STATUS_TAGS)
const APPLEMAIL_STATUS_OPTIONS = statusOptions(APPLEMAIL_STATUS_TAGS)

function getMicrosoftStatus(item: MailImportSnapshotItem): MailPoolStatus {
  if (item.status === 'used') return 'used'
  if (item.enabled === false) return 'disabled'
  switch (item.status) {
    case 'available':
    case 'in_use':
    case 'failed':
      return item.status
    default:
      return 'other'
  }
}

function getAppleMailStatus(item: MailImportSnapshotItem) {
  return item.status === 'used' ? 'used' : 'available'
}

const EMAIL_COLUMN = { title: '邮箱地址', dataIndex: 'email', key: 'email' }
const MICROSOFT_COLUMNS: TableColumnsType<MailImportSnapshotItem> = [
  EMAIL_COLUMN,
  {
    title: '类型', key: 'account_type', width: 120,
    render: (_, item) => item.account_type === 'mailapi_url' ? <Tag color="purple">MailAPI URL</Tag> : <Tag color="blue">微软 OAuth</Tag>,
  },
  {
    title: '状态', key: 'status', width: 100,
    render: (_, item) => {
      const tag = MICROSOFT_STATUS_TAGS[getMicrosoftStatus(item)]
      return <Tag color={tag.color}>{tag.label}</Tag>
    },
  },
]
const APPLEMAIL_COLUMNS: TableColumnsType<MailImportSnapshotItem> = [
  EMAIL_COLUMN,
  { title: '文件夹', dataIndex: 'mailbox', key: 'mailbox', width: 120 },
  {
    title: '状态', key: 'status', width: 100,
    render: (_, item) => {
      const tag = APPLEMAIL_STATUS_TAGS[getAppleMailStatus(item)]
      return <Tag color={tag.color}>{tag.label}</Tag>
    },
  },
]

function MailPoolList({ selection }: { selection: PoolSelection }) {
  const [snapshot, setSnapshot] = useState<MailImportSnapshot | null>(null)
  const [error, setError] = useState('')
  const [query, setQuery] = useState('')
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all')
  const [page, setPage] = useState(1)
  const isAppleMail = selection === 'applemail'
  const request = useCallback((signal: AbortSignal) => getMailImportSnapshot({
    type: isAppleMail ? 'applemail' : 'microsoft',
    source: selection === 'microsoft' ? undefined : selection,
    previewLimit: PREVIEW_LIMIT,
    signal,
  }), [isAppleMail, selection])
  const { loading, refresh } = usePollingRequest({
    request,
    onSuccess: next => {
      setSnapshot(next)
      setError('')
    },
    onError: failure => {
      setSnapshot(null)
      setError(failure instanceof Error ? failure.message : '读取邮箱池失败，请稍后刷新。')
    },
  })

  const unavailable = error || snapshot?.error
  const keyword = query.trim().toLowerCase()
  const items = unavailable ? [] : snapshot?.items ?? []
  const getStatus = isAppleMail ? getAppleMailStatus : getMicrosoftStatus
  const hasFilters = Boolean(keyword) || statusFilter !== 'all'
  const rows = hasFilters ? items.filter(item => (
    (statusFilter === 'all' || getStatus(item) === statusFilter) &&
    (!keyword || item.email.toLowerCase().includes(keyword))
  )) : items
  const emptyText = loading ? '正在加载邮箱列表…' : unavailable ? '邮箱列表暂不可用' : hasFilters ? '没有匹配的邮箱' : '当前来源没有邮箱'

  return (
    <Card className="admin-panel" title="邮箱列表">
      <Space direction="vertical" size={16} style={{ width: '100%' }}>
        <MailPoolStats snapshot={snapshot} loading={loading} error={error} />
        <div className="admin-section-header">
          <div className="admin-filter-group" style={{ maxWidth: '100%' }}>
            <Input
              aria-label="搜索邮箱地址"
              placeholder="搜索邮箱地址"
              allowClear
              value={query}
              onChange={event => { setQuery(event.target.value); setPage(1) }}
              style={{ width: 240, maxWidth: '100%' }}
            />
            <Select<StatusFilter>
              aria-label="邮箱状态"
              value={statusFilter}
              onChange={value => { setStatusFilter(value); setPage(1) }}
              options={isAppleMail ? APPLEMAIL_STATUS_OPTIONS : MICROSOFT_STATUS_OPTIONS}
              style={{ width: 128 }}
            />
          </div>
          <Button aria-label="刷新邮箱列表" icon={<ReloadOutlined />} loading={loading} onClick={() => void refresh()}>刷新</Button>
        </div>
        {!unavailable && snapshot?.truncated ? (
          <Alert type="info" showIcon message={`当前来源共 ${snapshot.count} 条，列表、筛选和搜索仅覆盖前 ${items.length} 条。`} />
        ) : null}
        <Table<MailImportSnapshotItem>
          className="admin-table"
          rowKey="index"
          size="small"
          columns={isAppleMail ? APPLEMAIL_COLUMNS : MICROSOFT_COLUMNS}
          dataSource={rows}
          loading={loading}
          locale={{ emptyText }}
          scroll={{ x: 480 }}
          pagination={{ current: page, pageSize: 20, showSizeChanger: false, onChange: setPage, showTotal: count => `共 ${count} 条` }}
        />
      </Space>
    </Card>
  )
}

export default function MailPoolPage() {
  const [selection, setSelection] = useState<PoolSelection>('microsoft')

  return (
    <div className="admin-page">
      <AdminPageHeader
        title="邮箱池"
        kicker="MAIL POOL"
        description="查看已导入的邮箱及使用状态。导入和删除请到「全局配置 → 邮箱」。"
        extra={(
          <Select<PoolSelection>
            aria-label="邮箱来源"
            value={selection}
            onChange={setSelection}
            options={POOL_OPTIONS}
            style={{ width: 240, maxWidth: '100%' }}
          />
        )}
      />
      <MailPoolList key={selection} selection={selection} />
    </div>
  )
}

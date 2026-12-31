import { useCallback, useState } from 'react'
import { Button, Card, Select, Space } from 'antd'
import { ReloadOutlined } from '@ant-design/icons'
import { getMailImportSnapshot, type MailImportSnapshot } from '@/api/mailImports'
import MailPoolStats from '@/components/MailPoolStats'
import { usePollingRequest } from '@/hooks/usePollingRequest'
import { MAIL_IMPORT_SOURCE_OPTIONS, type MailImportSource } from '@/lib/mailImport'

type PoolSelection = 'microsoft' | MailImportSource

export default function MailPoolOverview() {
  const [selection, setSelection] = useState<PoolSelection>('microsoft')
  const [result, setResult] = useState<{ selection: PoolSelection; snapshot: MailImportSnapshot } | null>(null)
  const [failure, setFailure] = useState<{ selection: PoolSelection; message: string } | null>(null)
  const request = useCallback((signal: AbortSignal) => getMailImportSnapshot({
    type: selection === 'applemail' ? 'applemail' : 'microsoft',
    source: selection === 'microsoft' ? undefined : selection,
    // 总览只用统计；不为显示三个数字传输整张预览表。
    previewLimit: 1,
    signal,
  }), [selection])
  const { loading, refresh } = usePollingRequest({
    request,
    intervalMs: 10_000,
    onSuccess: snapshot => {
      setResult({ selection, snapshot })
      setFailure(null)
    },
    onError: error => {
      setFailure({ selection, message: error instanceof Error ? error.message : '读取邮箱池失败，请稍后刷新。' })
    },
  })
  const snapshot = result?.selection === selection ? result.snapshot : null
  const error = failure?.selection === selection ? failure.message : ''

  return <Card
    className="admin-panel"
    title="邮箱池用量"
    extra={<Button aria-label="刷新邮箱池统计" icon={<ReloadOutlined />} loading={loading} onClick={() => void refresh()}>刷新</Button>}
  >
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <Select<PoolSelection>
        aria-label="邮箱池统计范围"
        value={selection}
        onChange={setSelection}
        style={{ width: '100%', maxWidth: 300 }}
        options={[{ value: 'microsoft', label: '全部微软号池（含 MailAPI）' }, ...MAIL_IMPORT_SOURCE_OPTIONS]}
      />
      <MailPoolStats snapshot={snapshot} loading={loading || (!snapshot && !error)} error={error} />
    </Space>
  </Card>
}

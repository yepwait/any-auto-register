import { Alert, Col, Row, Space, Statistic, Tag, Typography } from 'antd'
import type { MailImportSnapshot } from '@/api/mailImports'

export default function MailPoolStats({ snapshot, loading = false, error = '' }: {
  snapshot: MailImportSnapshot | null
  loading?: boolean
  error?: string
}) {
  const stats = snapshot?.stats
  const isAppleMail = snapshot?.type === 'applemail'
  const failure = error || snapshot?.error || (!loading && !stats ? '当前服务未返回邮箱池统计，请确认后端已更新后重试。' : '')
  const count = (value: number | undefined) => value === undefined || failure ? '—' : value.toLocaleString('zh-CN')

  return <Space direction="vertical" size={12} style={{ width: '100%' }} aria-busy={loading}>
    <Row gutter={[12, 12]}>
      <Col xs={24} sm={8}><Statistic title="邮箱总数" value={count(stats?.total)} /></Col>
      <Col xs={24} sm={8}><Statistic title={isAppleMail ? '已注册' : '已使用'} value={count(stats?.used)} /></Col>
      <Col xs={24} sm={8}><Statistic title={isAppleMail ? '尚未注册' : '剩余可用'} value={count(stats?.available)} /></Col>
    </Row>
    {!isAppleMail && stats && !failure ? <Space size={[8, 8]} wrap>
      <Tag color="processing">使用中 {count(stats.in_use)}</Tag>
      <Tag color={stats.failed > 0 ? 'error' : 'default'}>失败 {count(stats.failed)}</Tag>
      <Tag>禁用（未计入已使用）{count(stats.disabled)}</Tag>
      {stats.other > 0 ? <Tag color="warning">其他状态 {count(stats.other)}</Tag> : null}
    </Space> : null}
    {failure ? <Alert type="warning" showIcon message="邮箱池统计暂不可用" description={failure} /> : null}
    {snapshot?.filename ? <Typography.Text type="secondary">当前池文件：{snapshot.filename}</Typography.Text> : null}
    {snapshot?.usage_note ? <Typography.Text type="secondary" style={{ fontSize: 12 }}>{snapshot.usage_note}</Typography.Text> : null}
  </Space>
}

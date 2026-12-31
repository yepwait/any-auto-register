import { apiFetch } from '@/lib/utils'
import type { MailImportSource } from '@/lib/mailImport'

export type MailImportProviderType = 'applemail' | 'microsoft'

export interface MailPoolStats {
  total: number
  used: number
  available: number
  in_use: number
  failed: number
  disabled: number
  other: number
}

export interface MailImportSnapshotItem {
  index: number
  email: string
  mailbox: string
  enabled?: boolean | null
  status?: string
  has_oauth?: boolean | null
  account_type?: 'microsoft_oauth' | 'mailapi_url' | null
}

export interface MailImportSnapshot {
  type: MailImportProviderType
  source?: MailImportSource | ''
  label: string
  count: number
  stats?: MailPoolStats | null
  usage_note?: string
  error?: string
  items: MailImportSnapshotItem[]
  truncated: boolean
  filename: string
  path: string
  pool_dir: string
}

export function getMailImportSnapshot({ type, source, poolDir, poolFile, previewLimit = 100, signal }: {
  type: MailImportProviderType
  source?: MailImportSource
  poolDir?: string
  poolFile?: string
  previewLimit?: number
  signal?: AbortSignal
}): Promise<MailImportSnapshot> {
  const params = new URLSearchParams({ type, preview_limit: String(previewLimit) })
  if (source) params.set('source', source)
  if (poolDir?.trim()) params.set('pool_dir', poolDir.trim())
  if (poolFile?.trim()) params.set('pool_file', poolFile.trim())
  return apiFetch(`/mail-imports/snapshot?${params}`, { signal })
}

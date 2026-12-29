import {
  Alert,
  Button,
  Checkbox,
  Dropdown,
  Empty,
  Form,
  Grid,
  Input,
  InputNumber,
  Space,
  Table,
  Tag,
  Typography,
  message,
  Modal,
  Card,
  Select,
  Switch,
  Tooltip,
} from 'antd'
import { ReloadOutlined, SearchOutlined } from '@ant-design/icons'
import { useCallback, useEffect, useRef, useState } from 'react'
import axios from 'axios'
import type { Key } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import api, { CredentialItem, CredentialOut, Instance, getErrorMessage } from '../api/client'
import { useAuth } from '../auth/AuthContext'
import InstanceTagFields, { serializeInstanceTags } from '../components/InstanceTagFields'
import InstanceStateTag, { instanceStateLabel } from '../components/InstanceStateTag'
import PageHeading from '../components/PageHeading'

type InstanceTarget = Pick<Instance, 'credential_id' | 'region' | 'name'> & { instance_arn?: string | null }

function instanceRowKey(r: InstanceTarget & Pick<Instance, 'arn'>): string {
  return `${r.credential_id}/${r.region}/${r.name}/${r.arn ?? r.instance_arn ?? ''}`
}

function instanceTarget(row: Instance): InstanceTarget {
  return { credential_id: row.credential_id, region: row.region, name: row.name, instance_arn: row.arn }
}

function credentialLabel(row: Instance): string {
  const suffix = row.credential_id == null ? '' : ` #${row.credential_id}`
  return `${row.account_label || (suffix ? '凭证' : '默认凭证')}${suffix}`
}

function downloadBlob(filename: string, content: BlobPart, mime: string) {
  const blob = new Blob([content], { type: mime })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
  URL.revokeObjectURL(url)
}

const tagText = ({ key, value }: { key: string; value: string }) => value ? `${key}=${value}` : key
const changeIpNote = '切换地址时连接可能中断。静态 IP 配额不足时无法换 IP。'
const deleteNote = '删除实例也会删除其自动快照。确认删除后会清理关联静态 IP。'

interface BatchActionResultItem {
  credential_id?: number | null
  instance_arn?: string | null
  region: string
  name: string
  status: string
  message: string
  warning?: string | null
  old_ip?: string | null
  new_ip?: string | null
}

interface BatchActionResponse {
  action: string
  total: number
  succeeded: number
  failed: number
  items: BatchActionResultItem[]
}

const batchActionLabels: Record<string, string> = {
  start: '批量开机',
  stop: '批量关机',
  reboot: '批量重启',
  'change-ip': '批量换 IP',
  delete: '批量删除',
  'set-limit': '批量设置限额',
  'set-tags': '批量添加标签',
  'set-password': '批量改密码',
}

type LifecycleAction = 'start' | 'stop' | 'reboot' | 'change-ip' | 'delete'
type ExportFormat = 'zip' | 'csv' | 'txt' | 'json'
type SettingsDialog =
  | { kind: 'instance'; row: Instance }
  | { kind: 'limit' | 'tags' | 'password'; rows: Instance[] }

function settingsTitle(dialog: SettingsDialog): string {
  if (dialog.kind === 'instance') return `${dialog.row.name} 的限额与设置`
  if (dialog.kind === 'tags' && dialog.rows.length === 1) return `为 ${dialog.rows[0].name} 添加标签`
  return `${batchActionLabels[`set-${dialog.kind}`]}（${dialog.rows.length} 台）`
}

export default function InstancesPage() {
  const { user } = useAuth()
  const navigate = useNavigate()
  const screens = Grid.useBreakpoint()
  const [notice, noticeHolder] = message.useMessage()
  const [confirm, confirmHolder] = Modal.useModal()
  const [data, setData] = useState<Instance[]>([])
  const [creds, setCreds] = useState<CredentialItem[]>([])
  const [filterCred, setFilterCred] = useState<number | 'all'>('all')
  const [searchText, setSearchText] = useState('')
  const [filterRegion, setFilterRegion] = useState<string>()
  const [filterState, setFilterState] = useState<string>()
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string>()
  const [scanErrors, setScanErrors] = useState(0)
  const [exporting, setExporting] = useState(false)
  const [exportDialog, setExportDialog] = useState<{ format: 'zip' | 'json'; rows: Instance[] } | null>(null)
  const [exportError, setExportError] = useState<string>()
  const [batchResult, setBatchResult] = useState<BatchActionResponse | null>(null)
  const [acting, setActing] = useState<string | null>(null)
  const [selectedKeys, setSelectedKeys] = useState<Key[]>([])
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  const [dialog, setDialog] = useState<SettingsDialog | null>(null)
  const mutationInFlight = useRef(false)
  const mounted = useRef(false)
  const activeRequest = useRef<AbortController | null>(null)
  const refreshTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)

  const searchTerms = searchText.trim().toLowerCase().split(/\s+/).filter(Boolean)
  const filtered = data.filter((row) => {
    if (filterRegion && row.region !== filterRegion) return false
    if (filterState && row.state !== filterState) return false
    if (searchTerms.length === 0) return true
    const fields = [
      row.name, row.public_ip, row.private_ip, row.region, row.account_label,
      row.state, instanceStateLabel[row.state], row.note, ...(row.tags || []).map(tagText),
    ].filter(Boolean).join('\n').toLowerCase()
    return searchTerms.every((term) => fields.includes(term))
  })
  const selectedKeySet = new Set(selectedKeys)
  const selected = filtered.filter((row) => selectedKeySet.has(instanceRowKey(row)))
  const visibleSelectedKeys = selected.map(instanceRowKey)
  const exportRows = selected.length ? selected : filtered
  const hasLocalFilters = Boolean(searchTerms.length || filterRegion || filterState)
  const hasFilters = hasLocalFilters || filterCred !== 'all'
  const busy = Boolean(acting)
  const canOperate = !loading && !loadError && !busy

  const clearSelection = () => {
    setSelectedKeys([])
    setPage(1)
  }

  const mutate = async (key: string, action: () => Promise<void>, reconcile = false) => {
    if (mutationInFlight.current) return
    mutationInFlight.current = true
    setActing(key)
    try {
      await action()
    } catch (err) {
      if (reconcile && axios.isAxiosError(err) && (
        !err.response || err.response.status >= 500 || err.response.headers['x-instance-operation-state'] === 'unknown'
      )) {
        setSelectedKeys([])
        notice.warning('操作结果待确认。请核对刷新后的实例状态再重试。')
        void load()
      } else {
        notice.error(getErrorMessage(err))
      }
    } finally {
      mutationInFlight.current = false
      setActing(null)
    }
  }

  const showBatchResult = (result: BatchActionResponse) => {
    const label = batchActionLabels[result.action] || '批量操作'
    const hasWarnings = result.items.some((item) => item.warning)
    const failures = result.items.filter((item) => item.status === 'error').length
    const unknown = result.items.filter((item) => item.status === 'unknown').length
    if (failures || unknown) {
      notice.warning(`${label}：成功 ${result.succeeded} 台，失败 ${failures} 台${unknown ? `，待确认 ${unknown} 台` : ''}`)
    } else if (hasWarnings) {
      notice.warning(`${label}有待检查项`)
    } else if (result.action === 'delete') {
      notice.success(`已提交 ${result.succeeded} 台实例的删除请求`)
    } else {
      notice.success(`${label}成功，共 ${result.succeeded} 台`)
    }
    if (result.action === 'change-ip' || result.action === 'delete' || hasWarnings || failures || unknown) {
      setBatchResult(result)
    }
  }

  const runBatchAction = (action: LifecycleAction) => {
    const rows = selected
    if (!rows.length || !canOperate) return
    const contentMap: Record<LifecycleAction, string> = {
      start: `确认对选中的 ${rows.length} 台实例执行开机？`,
      stop: `确认对选中的 ${rows.length} 台实例执行关机？`,
      reboot: `确认对选中的 ${rows.length} 台实例执行重启？`,
      'change-ip': `将为选中的 ${rows.length} 台实例更换公网 IP。${changeIpNote}`,
      delete: `选中 ${rows.length} 台。${deleteNote}`,
    }
    confirm.confirm({
      title: batchActionLabels[action],
      content: (
        <>
          {contentMap[action]}
          {(action === 'delete' || action === 'change-ip') && (
            <ul className="instance-targets">
              {rows.slice(0, 4).map((row) => (
                <li key={instanceRowKey(row)}>{row.name} · {credentialLabel(row)} · {row.region}</li>
              ))}
              {rows.length > 4 && <li>另有 {rows.length - 4} 台</li>}
            </ul>
          )}
        </>
      ),
      okText: '确认执行',
      cancelText: '取消',
      okButtonProps: action === 'delete' ? { danger: true } : undefined,
      onOk: () => mutate(`batch-${action}`, async () => {
        const res = await api.post<BatchActionResponse>(
          '/instances/batch-action',
          { action, targets: rows.map(instanceTarget) },
          { timeout: 600000 },
        )
        showBatchResult(res.data)
        setSelectedKeys(res.data.items.filter((item) => item.status === 'error').map(instanceRowKey))
        if (action === 'delete') {
          const deletedKeys = new Set(res.data.items.filter((item) => item.status === 'success').map(instanceRowKey))
          setData((current) => current.filter((row) => !deletedKeys.has(instanceRowKey(row))))
        }
        scheduleRefresh()
      }, true),
    })
  }

  const downloadInstances = async (format: ExportFormat, rows: Instance[], password?: string) => {
    setExporting(true)
    setExportError(undefined)
    try {
      const res = await api.post<Blob>('/instances/export/bundle', {
        targets: rows.map(instanceTarget),
        format,
        ...(password ? { include_secrets: true, password } : {}),
      }, { responseType: 'blob', timeout: 180000 })
      const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-')
      downloadBlob(`lightsail-instances-${stamp}.${format}`, res.data, res.data.type)
      setExportDialog(null)
      if (Number(res.headers['x-export-missing-keys'])) {
        notice.warning('已导出实例资料。部分默认私钥无法下载。')
      } else {
        notice.success(`已导出 ${rows.length} 台实例`)
      }
    } catch (err) {
      let error = getErrorMessage(err, '导出失败')
      const payload = axios.isAxiosError(err) ? err.response?.data : undefined
      if (payload instanceof Blob) {
        try {
          const { detail } = JSON.parse(await payload.text())
          if (typeof detail === 'string') error = detail
        } catch {
          // 网络或网关错误可能没有 JSON 正文。
        }
      }
      if (password) setExportError(error)
      else notice.error(error)
    } finally {
      setExporting(false)
    }
  }

  const handleExport = async (mode: ExportFormat | 'copy-ips') => {
    const rows = exportRows
    if (!rows.length || exporting) return
    if (mode === 'copy-ips') {
      const ips = rows.flatMap((row) => row.public_ip ? [row.public_ip] : [])
      if (!ips.length) {
        notice.warning('所选实例暂无公网 IP')
        return
      }
      try {
        await navigator.clipboard.writeText(ips.join('\n'))
        notice.success(`已复制 ${ips.length} 个公网 IP`)
      } catch {
        downloadBlob('lightsail-ips.txt', ips.join('\n'), 'text/plain;charset=utf-8')
        notice.success(`已下载 ${ips.length} 个公网 IP`)
      }
      return
    }
    if (rows.length > 500 || rows.some((row) => !row.arn || row.credential_id == null)) {
      notice.warning('请选择最多 500 台已确认身份的实例')
      return
    }
    if (mode === 'zip' || mode === 'json') {
      setExportError(undefined)
      setExportDialog({ format: mode, rows })
    } else {
      await downloadInstances(mode, rows)
    }
  }

  const load = useCallback(async (forceRefresh = false) => {
    if (!mounted.current) return
    clearTimeout(refreshTimer.current)
    activeRequest.current?.abort()
    const request = new AbortController()
    activeRequest.current = request
    setLoading(true)
    setLoadError(undefined)
    try {
      const params: Record<string, string | number | boolean> = {}
      if (filterCred !== 'all') params.credential_id = filterCred
      if (forceRefresh) params.refresh = true
      const res = await api.get<Instance[]>('/instances', { params, signal: request.signal })
      if (request.signal.aborted) return
      setData(res.data)
      setScanErrors(Number(res.headers['x-instance-scan-errors']) || 0)
      const keys = new Set(res.data.map(instanceRowKey))
      setSelectedKeys((current) => current.filter((key) => keys.has(String(key))))
    } catch (err) {
      if (!request.signal.aborted) setLoadError(getErrorMessage(err, '加载实例失败'))
    } finally {
      if (!request.signal.aborted) setLoading(false)
    }
  }, [filterCred])

  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  useEffect(() => {
    if (!user?.has_credentials) return
    const request = new AbortController()
    void api.get<CredentialOut>('/credentials', { signal: request.signal }).then((res) => {
      if (!request.signal.aborted) setCreds(res.data.items || [])
    }).catch(() => {
      // 实例仍可通过其他条件筛选。
    })
    return () => request.abort()
  }, [user?.has_credentials])

  useEffect(() => {
    if (!user?.has_credentials) return
    void load()
    return () => {
      activeRequest.current?.abort()
      clearTimeout(refreshTimer.current)
    }
  }, [user?.has_credentials, load])

  const scheduleRefresh = () => {
    if (!mounted.current) return
    clearTimeout(refreshTimer.current)
    refreshTimer.current = setTimeout(() => void load(true), 1500)
  }

  const refreshSingleInstance = (inst: Instance) => {
    if (!mounted.current || !inst.arn) return
    const key = instanceRowKey(inst)
    const params = { credential_id: inst.credential_id ?? undefined, instance_arn: inst.arn }
    clearTimeout(refreshTimer.current)
    refreshTimer.current = setTimeout(() => {
      void api.get<Instance>(`/instances/${inst.region}/${inst.name}`, { params }).then((res) => {
        if (!mounted.current) return
        setData((current) => current.map((row) => (instanceRowKey(row) === key ? res.data : row)))
      }).catch(() => {
        // 保持当前列表，用户可手动点击刷新
      })
    }, 1500)
  }

  const runAction = (inst: Instance, action: LifecycleAction) => {
    if (!canOperate || !inst.arn) return
    return mutate(`${instanceRowKey(inst)}:${action}`, async () => {
      const params = { credential_id: inst.credential_id ?? undefined, instance_arn: inst.arn }
      const url = `/instances/${inst.region}/${inst.name}`
      if (action === 'delete') {
        const res = await api.delete(url, { params, timeout: 180000 })
        notice.success(res.data.message || '已提交删除请求')
        if (res.data.warning) {
          confirm.warning({ title: '检查静态 IP', content: res.data.warning, okText: '关闭' })
        }
        const removedKey = instanceRowKey(inst)
        setData((current) => current.filter((row) => instanceRowKey(row) !== removedKey))
        setSelectedKeys((keys) => keys.filter((key) => key !== removedKey))
        return
      } else if (action === 'change-ip') {
        const res = await api.post(`${url}/change-ip`, null, { params, timeout: 180000 })
        notice.success(
          res.data.new_ip
            ? `${res.data.message || '公网 IP 已更换'}（新 IP ${res.data.new_ip}）`
            : `${res.data.message || '公网 IP 更换请求已提交'}。请刷新查看新 IP。`,
        )
        if (res.data.warning) notice.warning(res.data.warning)
      } else {
        const res = await api.post(`${url}/${action}`, null, { params })
        notice.success(res.data.message || '操作已提交')
      }
      refreshSingleInstance(inst)
    }, true)
  }

  const openBatchSettings = (kind: 'limit' | 'tags' | 'password') => {
    if (!selected.length || !canOperate) return
    if (kind !== 'password' && selected.length > 500) {
      notice.warning('单次最多选择 500 台实例')
      return
    }
    setDialog({ kind, rows: selected })
  }

  const saveBatchSettings = (path: 'batch-settings' | 'batch-tags', values: object, rows: Instance[]) => {
    void mutate(path, async () => {
      const { data: result } = await api.post<BatchActionResponse>(
        `/instances/${path}`,
        { ...values, targets: rows.map(instanceTarget) },
        { timeout: 600000 },
      )
      setDialog(null)
      showBatchResult(result)
      if (result.succeeded) void load()
    })
  }

  const setCredentialFilter = (value: number | 'all') => {
    if (value === filterCred) return
    activeRequest.current?.abort()
    clearTimeout(refreshTimer.current)
    setLoading(true)
    setData([])
    setScanErrors(0)
    setFilterCred(value)
    setFilterRegion(undefined)
    setFilterState(undefined)
    clearSelection()
  }

  const clearFilters = () => {
    setCredentialFilter('all')
    setSearchText('')
    setFilterRegion(undefined)
    setFilterState(undefined)
    clearSelection()
  }

  const setSingleSettings = (row: Instance) => {
    setDialog({ kind: 'instance', row })
  }

  const addSingleTags = (row: Instance) => {
    setDialog({ kind: 'tags', rows: [row] })
  }

  const confirmRowAction = (row: Instance, action: 'change-ip' | 'delete') => {
    const deleting = action === 'delete'
    confirm.confirm({
      title: deleting ? `删除 ${row.name}？` : `更换 ${row.name} 的公网 IP？`,
      content: (
        <>
          <Typography.Paragraph type="secondary">{credentialLabel(row)} · {row.region}</Typography.Paragraph>
          {deleting ? deleteNote : changeIpNote}
        </>
      ),
      okText: deleting ? '删除实例' : '更换 IP',
      cancelText: '取消',
      okButtonProps: { danger: deleting },
      onOk: () => runAction(row, action),
    })
  }

  if (!user?.has_credentials) {
    return (
      <Alert
        type="info"
        showIcon
        message="请先绑定 AWS 凭证"
        description={<Link to="/credentials">前往绑定</Link>}
      />
    )
  }

  return (
    <div className="page-stack">
      {noticeHolder}
      {confirmHolder}
      <PageHeading title="实例" actions={(
        <>
          <Button icon={<ReloadOutlined />} onClick={() => void load(true)} loading={loading} disabled={busy}>
            刷新
          </Button>
          <Button type="primary" onClick={() => navigate('/create')}>
            开通实例
          </Button>
        </>
      )} />

      {loadError && <Alert type="error" showIcon message="无法更新实例列表" description={loadError} />}
      {!loadError && scanErrors > 0 && (
        <Alert type="warning" showIcon message={`${scanErrors} 处扫描失败，列表可能不完整。`} />
      )}

      <Card className="instance-table-card">
        <div className="instance-table-filters">
          <Input
            aria-label="搜索实例"
            prefix={<SearchOutlined />}
            placeholder="搜索名称、IP、标签或备注"
            allowClear
            disabled={busy}
            value={searchText}
            onChange={(event) => {
              setSearchText(event.target.value)
              clearSelection()
            }}
          />
          <Select
            aria-label="AWS 凭证"
            value={filterCred}
            disabled={busy}
            onChange={setCredentialFilter}
            options={[
              { value: 'all', label: '全部凭证' },
              ...creds.map((cred) => ({
                value: cred.id,
                label: `${cred.account_label || '凭证'} #${cred.id}${cred.is_default ? '（默认）' : ''}`,
              })),
            ]}
          />
          <Select
            aria-label="地区"
            placeholder="全部地区"
            value={filterRegion}
            allowClear
            disabled={busy}
            onChange={(value) => {
              setFilterRegion(value)
              clearSelection()
            }}
            options={[...new Set(data.map((row) => row.region))].sort().map((value) => ({ value }))}
          />
          <Select
            aria-label="实例状态"
            placeholder="全部状态"
            value={filterState}
            allowClear
            disabled={busy}
            onChange={(value) => {
              setFilterState(value)
              clearSelection()
            }}
            options={[...new Set(data.map((row) => row.state))].sort().map((value) => ({ value, label: instanceStateLabel[value] || value }))}
          />
          {hasFilters && <Button type="link" onClick={clearFilters} disabled={busy}>清除筛选</Button>}
        </div>

        <div className="instance-table-actions">
          <Space wrap>
            <Typography.Text type="secondary" aria-live="polite">
              {hasLocalFilters && filtered.length !== data.length ? `${filtered.length} / ${data.length} 台实例` : `${filtered.length} 台实例`}
              {selected.length ? `，已选 ${selected.length} 台` : ''}
            </Typography.Text>
            {selected.length > 0 && (
              <Button type="link" size="small" onClick={() => setSelectedKeys([])} disabled={busy}>取消选择</Button>
            )}
          </Space>
          <Space wrap>
            <Dropdown
              trigger={['click']}
              menu={{
                items: [
                  { key: 'set-limit', label: batchActionLabels['set-limit'] },
                  { key: 'set-tags', label: batchActionLabels['set-tags'] },
                  { type: 'divider' },
                  { key: 'start', label: '批量开机' },
                  { key: 'stop', label: '批量关机' },
                  { key: 'reboot', label: '批量重启' },
                  { key: 'change-ip', label: '批量换 IP' },
                  { key: 'set-password', label: '批量改密码' },
                  { type: 'divider' },
                  { key: 'delete', label: '批量删除', danger: true },
                ],
                onClick: ({ key }) => {
                  if (key === 'set-limit') openBatchSettings('limit')
                  else if (key === 'set-tags') openBatchSettings('tags')
                  else if (key === 'set-password') openBatchSettings('password')
                  else runBatchAction(key as LifecycleAction)
                },
              }}
            >
              <Button disabled={!canOperate || selected.length === 0} loading={Boolean(acting?.startsWith('batch-'))}>
                批量操作
              </Button>
            </Dropdown>
            <Dropdown
              trigger={['click']}
              menu={{
                items: [
                  { key: 'zip', label: 'ZIP（含密码和私钥）' },
                  { key: 'json', label: 'JSON（含密码和私钥）' },
                  { key: 'csv', label: '实例清单 CSV' },
                  { key: 'txt', label: '实例清单 TXT' },
                  { type: 'divider' },
                  { key: 'copy-ips', label: '复制公网 IP 列表' },
                ],
                onClick: ({ key }) =>
                  void handleExport(key as 'zip' | 'csv' | 'txt' | 'json' | 'copy-ips'),
              }}
            >
              <Button disabled={!canOperate || exportRows.length === 0} loading={exporting}>
                {selected.length > 0 ? '导出已选' : '导出列表'}
              </Button>
            </Dropdown>
          </Space>
        </div>

        <Table
          rowKey={instanceRowKey}
          rowSelection={{
            selectedRowKeys: visibleSelectedKeys,
            preserveSelectedRowKeys: true,
            onChange: setSelectedKeys,
            columnWidth: 32,
            getTitleCheckboxProps: () => ({ 'aria-label': '选择本页实例' }),
            getCheckboxProps: (row) => ({ disabled: !canOperate || !row.arn, 'aria-label': `选择实例 ${row.name}` }),
          }}
          loading={loading}
          dataSource={filtered}
          size="middle"
          locale={{
            selectAll: '选择本页',
            emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={
              loadError ? '请刷新后重试' : hasFilters ? '没有符合条件的实例' : '暂无实例'
            } />,
          }}
          pagination={{
            current: Math.min(page, Math.max(1, Math.ceil(filtered.length / pageSize))),
            pageSize,
            showSizeChanger: true,
            pageSizeOptions: [20, 50, 100, 200],
            onChange: (nextPage, nextSize) => {
              setPage(nextPage)
              setPageSize(nextSize)
            },
            hideOnSinglePage: true,
          }}
          scroll={{ x: screens.md ? 960 : 270 }}
          columns={[
            {
              title: '实例',
              dataIndex: 'name',
              width: screens.md ? 196 : 112,
              render: (name: string, row) => (
                <>
                  <Link className="instance-name" to={`/instances/${row.region}/${name}?${new URLSearchParams({
                    credential_id: row.credential_id?.toString() || '', instance_arn: row.arn || '',
                  })}`}>
                    {name}
                  </Link>
                  <div className="instance-limit instance-name">
                    <span>{credentialLabel(row)}</span>
                    <span className="instance-region">{screens.md ? ` · ${row.region}` : row.region}</span>
                    {!screens.md && row.public_ip && <div>{row.public_ip}</div>}
                  </div>
                </>
              ),
            },
            {
              title: '状态',
              dataIndex: 'state',
              width: screens.md ? 84 : 70,
              render: (state: string) => <InstanceStateTag state={state} />,
            },
            {
              title: '公网 IP',
              dataIndex: 'public_ip',
              width: 148,
              responsive: ['md'],
              render: (ip: string, row) => (
                <span>
                  {ip || '-'}
                  {row.is_static_ip ? <Tag style={{ marginLeft: 6 }}>静态</Tag> : null}
                </span>
              ),
            },
            {
              title: '标签',
              width: 156,
              responsive: ['md'],
              render: (_, row) => {
                const tags = row.tags || []
                if (!tags.length) return <Typography.Text type="secondary">—</Typography.Text>
                return (
                  <Space size={[4, 4]} wrap>
                    {tags.slice(0, 2).map((tag) => (
                      <Tooltip key={tag.key} title={tagText(tag)}>
                        <Tag className="instance-tag" color="blue">{tagText(tag)}</Tag>
                      </Tooltip>
                    ))}
                    {tags.length > 2 && (
                      <Tooltip title={tags.slice(2).map(tagText).join('，')}>
                        <Tag className="instance-tag">+{tags.length - 2}</Tag>
                      </Tooltip>
                    )}
                  </Space>
                )
              },
            },
            {
              title: '当月流量',
              width: 154,
              responsive: ['md'],
              render: (_, row) => {
                const traffic = row.traffic
                const limit = traffic?.limit_gb ?? row.monthly_limit_gb
                return (
                  <>
                    <Typography.Text type={traffic?.over_limit ? 'danger' : undefined}>
                      {traffic ? `${traffic.total_gb} GB${traffic.over_limit ? ' · 超限' : ''}` : '—'}
                    </Typography.Text>
                    <div className="instance-limit">
                      {limit == null ? '无限额' : `${row.monthly_limit_gb == null ? '默认限额' : '限额'} ${limit} GB`}
                    </div>
                    {row.auto_stop_on_limit && <div className="instance-limit instance-auto-stop">超限自动关机</div>}
                  </>
                )
              },
            },
            {
              title: '操作',
              width: screens.md ? 190 : 56,
              fixed: screens.xl ? 'right' : undefined,
              render: (_, row) => {
                const rowKey = instanceRowKey(row)
                const powerAction = row.state === 'running' ? 'stop' : 'start'
                const canTogglePower = ['running', 'stopped'].includes(row.state)
                const powerLabel = powerAction === 'stop' ? '关机' : '开机'
                return (
                  <Space wrap size="small">
                    {screens.md && (
                      <>
                        <Button size="small" disabled={!canOperate || !row.arn} onClick={() => setSingleSettings(row)}>限额</Button>
                        <Button size="small" disabled={!canOperate || !row.arn} onClick={() => addSingleTags(row)}>加标签</Button>
                      </>
                    )}
                    <Dropdown
                      trigger={['click']}
                      menu={{
                        items: [
                          { key: 'power', label: powerLabel, disabled: !canTogglePower },
                          ...(!screens.md ? [
                            { key: 'settings', label: '限额' },
                            { key: 'tags', label: '加标签' },
                          ] : []),
                          { key: 'change-ip', label: '换 IP' },
                          { key: 'delete', label: '删除实例', danger: true },
                        ],
                        onClick: ({ key }) => {
                          if (key === 'power') void runAction(row, powerAction)
                          else if (key === 'settings') setSingleSettings(row)
                          else if (key === 'tags') addSingleTags(row)
                          else confirmRowAction(row, key as 'change-ip' | 'delete')
                        },
                      }}
                    >
                      <Button size="small" disabled={!canOperate || !row.arn} loading={acting?.startsWith(`${rowKey}:`)}>更多</Button>
                    </Dropdown>
                  </Space>
                )
              },
            },
          ]}
        />
      </Card>

      <Modal
        title={dialog ? settingsTitle(dialog) : undefined}
        open={Boolean(dialog)}
        okText="保存"
        cancelText="取消"
        confirmLoading={busy}
        maskClosable={!busy}
        closable={!busy}
        keyboard={!busy}
        cancelButtonProps={{ disabled: busy }}
        okButtonProps={{ htmlType: 'submit', form: 'instance-settings-form' }}
        onCancel={() => setDialog(null)}
      >
        {dialog?.kind === 'instance' && (
          <Form
            id="instance-settings-form"
            layout="vertical"
            disabled={busy}
            initialValues={{
              monthly_limit_gb: dialog.row.monthly_limit_gb ?? null,
              auto_stop_on_limit: Boolean(dialog.row.auto_stop_on_limit),
              note: dialog.row.note ?? '',
            }}
            onFinish={(values) => {
              const row = dialog.row
              const changes: Record<string, unknown> = {}
              if (values.monthly_limit_gb !== (row.monthly_limit_gb ?? null)) changes.monthly_limit_gb = values.monthly_limit_gb
              if (values.auto_stop_on_limit !== Boolean(row.auto_stop_on_limit)) changes.auto_stop_on_limit = values.auto_stop_on_limit
              if (values.note !== (row.note ?? '')) changes.note = values.note
              if (values.clear_password) changes.password = null
              else if (values.password) changes.password = values.password
              if (!Object.keys(changes).length) {
                setDialog(null)
                return
              }
              void mutate(`${instanceRowKey(row)}:settings`, async () => {
                await api.patch(`/instances/${row.region}/${row.name}/settings`, changes, {
                  params: { credential_id: row.credential_id ?? undefined, instance_arn: row.arn },
                })
                notice.success('设置已保存')
                setDialog(null)
                void load()
              })
            }}
          >
            <Form.Item
              name="monthly_limit_gb"
              label="月流量限额（GB）"
              extra={`留空使用默认限额（${user.monthly_limit_gb == null ? '无限额' : `${user.monthly_limit_gb} GB`}）`}
              rules={[{ type: 'number', min: 0, message: '限额不能小于 0' }]}
            >
              <InputNumber style={{ width: '100%' }} placeholder="例如 1024" />
            </Form.Item>
            <Form.Item
              name="auto_stop_on_limit"
              label="超限后自动关机"
              valuePropName="checked"
              extra="流量采集时检查限额。"
            >
              <Switch checkedChildren="开启" unCheckedChildren="仅告警" />
            </Form.Item>
            <Form.Item name="note" label="备注">
              <Input.TextArea rows={2} />
            </Form.Item>
            <Form.Item
              name="password"
              label="导出用登录密码"
              extra="输入新密码以更新导出记录。"
            >
              <Input.Password autoComplete="new-password" />
            </Form.Item>
            <Form.Item name="clear_password" valuePropName="checked">
              <Checkbox>清除已记录的密码</Checkbox>
            </Form.Item>
          </Form>
        )}

        {dialog?.kind === 'limit' && (
          <Form
            id="instance-settings-form"
            layout="vertical"
            disabled={busy}
            initialValues={{ limitMode: 'custom', stopMode: 'keep' }}
            onFinish={(values) => {
              saveBatchSettings('batch-settings', {
                monthly_limit_gb: values.limitMode === 'default' ? null : values.monthly_limit_gb,
                ...(values.stopMode === 'keep' ? {} : { auto_stop_on_limit: values.stopMode === 'on' }),
              }, dialog.rows)
            }}
          >
            <Form.Item name="limitMode" label="月流量限额">
              <Select options={[
                { value: 'custom', label: '自定义' },
                { value: 'default', label: `使用默认限额（${user.monthly_limit_gb == null ? '无限额' : `${user.monthly_limit_gb} GB`}）` },
              ]} />
            </Form.Item>
            <Form.Item noStyle shouldUpdate={(before, after) => before.limitMode !== after.limitMode}>
              {({ getFieldValue }) => getFieldValue('limitMode') !== 'default' && (
                <Form.Item name="monthly_limit_gb" label="限额（GB）" rules={[
                  { required: true, type: 'number', min: 0, message: '请输入大于或等于 0 的限额' },
                ]}>
                  <InputNumber style={{ width: '100%' }} placeholder="例如 1024" />
                </Form.Item>
              )}
            </Form.Item>
            <Form.Item name="stopMode" label="超限后自动关机">
              <Select options={[
                { value: 'keep', label: '保留现有设置' },
                { value: 'on', label: '统一开启' },
                { value: 'off', label: '统一关闭（仅告警）' },
              ]} />
            </Form.Item>
            <Form.Item noStyle shouldUpdate={(before, after) => before.stopMode !== after.stopMode}>
              {({ getFieldValue }) => {
                const mode = getFieldValue('stopMode')
                const autoStopEnabled = mode === 'on' || (mode === 'keep' && dialog.rows.some((row) => row.auto_stop_on_limit))
                return autoStopEnabled && <Alert type="warning" showIcon message="开启自动关机的实例超限后，将在流量采集时关机。" />
              }}
            </Form.Item>
          </Form>
        )}

        {dialog?.kind === 'tags' && (
          <Form
            id="instance-settings-form"
            layout="vertical"
            disabled={busy}
            initialValues={{ tags: [{ key: '', value: '' }] }}
            onFinish={(values) => saveBatchSettings('batch-tags', { tags: serializeInstanceTags(values.tags) }, dialog.rows)}
          >
            <Typography.Paragraph type="secondary">
              同名标签的值会更新。
            </Typography.Paragraph>
            <InstanceTagFields required />
          </Form>
        )}

        {dialog?.kind === 'password' && (
          <Form id="instance-settings-form" layout="vertical" disabled={busy} onFinish={({ password }) => {
            void mutate('batch-password', async () => {
              const res = await api.post<BatchActionResponse>('/instances/batch-password', {
                password: (password ?? '').trim(),
                targets: dialog.rows.map(instanceTarget),
              }, { timeout: 300000 })
              setDialog(null)
              showBatchResult(res.data)
              if (res.data.succeeded) void load()
            })
          }}>
            <Form.Item
              name="password"
              label="新 SSH 密码"
              rules={[
                { required: true, message: '请输入新密码' },
                { min: 6, message: '密码至少 6 位' },
              ]}
              extra="通过默认私钥 SSH 远程修改所选运行中 Linux 实例的登录密码，并同步更新导出记录。"
            >
              <Input.Password autoComplete="new-password" />
            </Form.Item>
          </Form>
        )}
      </Modal>

      <Modal
        title="验证账户后导出"
        open={Boolean(exportDialog)}
        okText="验证并导出"
        cancelText="取消"
        confirmLoading={exporting}
        maskClosable={!exporting}
        keyboard={!exporting}
        closable={!exporting}
        cancelButtonProps={{ disabled: exporting }}
        okButtonProps={{ htmlType: 'submit', form: 'instance-export-form' }}
        onCancel={() => setExportDialog(null)}
      >
        {exportDialog && (
          <Form id="instance-export-form" layout="vertical" disabled={exporting} onFinish={({ password }: { password: string }) => {
            void downloadInstances(exportDialog.format, exportDialog.rows, password)
          }}>
            <Typography.Paragraph type="secondary">
              导出包含已记录的登录密码，以及实例使用的 Lightsail 默认私钥。
            </Typography.Paragraph>
            <Form.Item name="password" label="面板登录密码" rules={[{ required: true, message: '请输入面板登录密码' }]}>
              <Input.Password autoComplete="current-password" />
            </Form.Item>
            {exportError && <Alert type="error" showIcon message={exportError} />}
          </Form>
        )}
      </Modal>

      <Modal
        title={
          batchResult
            ? `${batchActionLabels[batchResult.action] || '批量操作'}结果（成功 ${batchResult.succeeded} / 共 ${batchResult.total}）`
            : '批量操作结果'
        }
        open={Boolean(batchResult)}
        onCancel={() => setBatchResult(null)}
        width={760}
        footer={[
          <Button key="close" type="primary" onClick={() => setBatchResult(null)}>
            关闭
          </Button>,
        ]}
      >
        <Table
          rowKey={instanceRowKey}
          size="small"
          pagination={false}
          scroll={{ x: 620, y: 360 }}
          dataSource={batchResult?.items || []}
          columns={[
            { title: '名称', dataIndex: 'name', width: 150 },
            { title: '凭证', width: 100, render: (_, row) => {
              const label = creds.find((cred) => cred.id === row.credential_id)?.account_label
              return label || (row.credential_id ? `#${row.credential_id}` : '—')
            } },
            { title: '地区', dataIndex: 'region', width: 115 },
            ...(batchResult?.action === 'change-ip'
              ? [
                  { title: '旧 IP', dataIndex: 'old_ip', width: 130, render: (v: string) => v || '-' },
                  { title: '新 IP', dataIndex: 'new_ip', width: 130, render: (v: string) => v || '-' },
                ]
              : []),
            {
              title: '状态',
              dataIndex: 'status',
              width: 80,
              render: (v: string, item) => {
                if (item.warning) return <Tag color="orange">待检查</Tag>
                if (v === 'unknown') return <Tag color="orange">待确认</Tag>
                if (v === 'success') return <Tag color="green">成功</Tag>
                return <Tag color="red">失败</Tag>
              },
            },
            { title: '说明', render: (_, item) => (
              <>
                {item.message}
                {item.warning && <div><Typography.Text type="warning">{item.warning}</Typography.Text></div>}
              </>
            ) },
          ]}
        />
      </Modal>
    </div>
  )
}

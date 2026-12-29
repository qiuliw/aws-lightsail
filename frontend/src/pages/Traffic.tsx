import { Alert, Button, Card, Col, Flex, Row, Table, Tag, Typography, message, Statistic, Select } from 'antd'
import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import api, { CredentialItem, CredentialOut, TrafficSummary, getErrorMessage } from '../api/client'
import { useAuth } from '../auth/AuthContext'
import PageHeading from '../components/PageHeading'

interface TrafficSyncResult {
  message: string
  errors: string[]
}

function formatSyncTime(value?: string | null): string {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return '—'
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

export default function TrafficPage() {
  const { user } = useAuth()
  const [data, setData] = useState<TrafficSummary | null>(null)
  const [creds, setCreds] = useState<CredentialItem[]>([])
  const [filterCred, setFilterCred] = useState<number | 'all'>('all')
  const [loading, setLoading] = useState(false)
  const [syncing, setSyncing] = useState(false)
  const [refresh, setRefresh] = useState(0)
  const [syncResult, setSyncResult] = useState<TrafficSyncResult | null>(null)

  useEffect(() => {
    if (!user?.has_credentials) return
    const controller = new AbortController()
    void api.get<CredentialOut>('/credentials', { signal: controller.signal })
      .then((res) => {
        if (!controller.signal.aborted) setCreds(res.data.items || [])
      })
      .catch((err) => {
        if (!controller.signal.aborted) message.error(getErrorMessage(err, '无法加载凭证'))
      })
    return () => controller.abort()
  }, [user?.has_credentials])

  useEffect(() => {
    if (!user?.has_credentials) return
    const controller = new AbortController()
    const params = filterCred === 'all' ? {} : { credential_id: filterCred }
    setLoading(true)
    void api.get<TrafficSummary>('/traffic/summary', { params, signal: controller.signal })
      .then((res) => {
        if (!controller.signal.aborted) setData(res.data)
      })
      .catch((err) => {
        if (!controller.signal.aborted) message.error(getErrorMessage(err, '无法加载流量'))
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false)
      })
    return () => controller.abort()
  }, [user?.has_credentials, filterCred, refresh])

  if (!user?.has_credentials) {
    return (
      <div className="page-stack">
        <PageHeading title="流量监控" />
        <Alert
          type="info"
          showIcon
          message="请先绑定 AWS 凭证"
          description={<Link to="/credentials">绑定凭证</Link>}
        />
      </div>
    )
  }

  const totalGb = (data?.by_region || []).reduce((sum, region) => sum + region.total_gb, 0)
  const overLimitCount = (data?.instances || []).filter((instance) => instance.over_limit).length

  return (
    <div className="page-stack">
      <PageHeading
        title="流量监控"
        description={
          <Typography.Text type="secondary">
            {data?.year_month ? `${data.year_month}（UTC）。` : ''}
            {data?.last_synced_at ? `最近采集：${formatSyncTime(data.last_synced_at)}。` : ''}
            流量为估算值。同步时可能触发已启用的超限关机。
          </Typography.Text>
        }
        actions={
          <>
            <Select
              style={{ width: 132 }}
              value={filterCred}
              aria-label="AWS 凭证"
              disabled={syncing}
              onChange={(value) => {
                setFilterCred(value)
                setData(null)
                setSyncResult(null)
              }}
              options={[
                { value: 'all', label: '全部凭证' },
                ...creds.map((c) => ({
                  value: c.id,
                  label: `${c.account_label || '凭证'} #${c.id}`,
                })),
              ]}
            />
            <Flex gap={8}>
              <Button onClick={() => setRefresh((current) => current + 1)} loading={loading}>
                刷新
              </Button>
              <Button
                type="primary"
                loading={syncing}
                onClick={async () => {
                  setSyncing(true)
                  setSyncResult(null)
                  try {
                    const params = filterCred === 'all' ? {} : { credential_id: filterCred }
                    const res = await api.post<TrafficSyncResult>('/traffic/sync', null, {
                      params,
                      timeout: 600000,
                    })
                    if (res.data.errors?.length) {
                      setSyncResult(res.data)
                    } else {
                      message.success(res.data.message || '同步完成')
                    }
                    setRefresh((current) => current + 1)
                  } catch (err) {
                    message.error(getErrorMessage(err))
                  } finally {
                    setSyncing(false)
                  }
                }}
              >
                同步流量
              </Button>
            </Flex>
          </>
        }
      />

      {syncResult && (
        <Alert
          type="warning"
          showIcon
          closable
          onClose={() => setSyncResult(null)}
          message={syncResult.message}
          description={
            <ul style={{ margin: 0, paddingInlineStart: 20 }}>
              {syncResult.errors.map((error, index) => <li key={index}>{error}</li>)}
            </ul>
          }
        />
      )}

      <Row gutter={[12, 12]}>
        <Col xs={24} sm={8}>
          <Card size="small">
            <Statistic title="总流量" value={Number(totalGb.toFixed(2))} suffix="GB" />
          </Card>
        </Col>
        <Col xs={24} sm={8}>
          <Card size="small">
            <Statistic title="已采集" value={data?.instances.length || 0} suffix="台" />
          </Card>
        </Col>
        <Col xs={24} sm={8}>
          <Card size="small">
            <Statistic
              title="超限实例"
              value={overLimitCount}
              valueStyle={{ color: overLimitCount ? '#cf1322' : undefined }}
            />
          </Card>
        </Col>
      </Row>

      <Card size="small" title="地区汇总">
        <Table
          size="small"
          rowKey="region"
          loading={loading}
          dataSource={data?.by_region || []}
          pagination={false}
          locale={{ emptyText: '暂无流量记录' }}
          columns={[
            { title: '地区', dataIndex: 'region' },
            { title: '实例数', dataIndex: 'instance_count', align: 'right' },
            { title: '总流量（GB）', dataIndex: 'total_gb', align: 'right' },
          ]}
        />
      </Card>

      <Card size="small" title="实例明细">
        <Table
          size="small"
          rowKey={(r) => r.arn || `${r.credential_id}/${r.region}/${r.name}`}
          loading={loading}
          dataSource={data?.instances || []}
          locale={{ emptyText: '暂无流量记录' }}
          pagination={{ hideOnSinglePage: true }}
          scroll={{ x: 1100 }}
          columns={[
            { title: '实例', dataIndex: 'name' },
            {
              title: '凭证',
              width: 120,
              render: (_, row) => row.account_label || (row.credential_id ? `#${row.credential_id}` : '—'),
            },
            { title: '地区', dataIndex: 'region', width: 130 },
            { title: '入站（GB）', dataIndex: 'in_gb', width: 90, align: 'right' },
            { title: '出站（GB）', dataIndex: 'out_gb', width: 90, align: 'right' },
            { title: '合计（GB）', dataIndex: 'total_gb', width: 90, align: 'right' },
            {
              title: '限额（GB）',
              dataIndex: 'limit_gb',
              width: 90,
              align: 'right',
              render: (value) => value ?? '—',
            },
            {
              title: '限额状态',
              dataIndex: 'over_limit',
              width: 90,
              render: (over: boolean, row) => {
                if (over) return <Tag color="red">超限</Tag>
                return row.limit_gb == null ? '—' : '正常'
              },
            },
            {
              title: '自动关机',
              dataIndex: 'auto_stop_on_limit',
              width: 90,
              render: (enabled: boolean) => enabled ? '开启' : '关闭',
            },
            {
              title: '采集时间',
              dataIndex: 'last_synced_at',
              width: 165,
              render: (value: string | null | undefined) => formatSyncTime(value),
            },
          ]}
        />
      </Card>
    </div>
  )
}

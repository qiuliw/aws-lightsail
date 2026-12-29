import { Alert, Button, Card, Col, Descriptions, Row, Space, Spin, Tag, Typography, Select } from 'antd'
import { useEffect, useState } from 'react'
import { useNavigate, useParams, useSearchParams } from 'react-router-dom'
import {
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'
import api, { Instance, getErrorMessage } from '../api/client'
import InstanceStateTag from '../components/InstanceStateTag'
import PageHeading from '../components/PageHeading'
import dayjs from 'dayjs'

export default function InstanceDetailPage() {
  const navigate = useNavigate()
  const { region = '', name = '' } = useParams()
  const [search] = useSearchParams()
  const credentialId = search.get('credential_id') || undefined
  const expectedArn = search.get('instance_arn') || undefined
  const [refresh, setRefresh] = useState(0)
  const [detail, setDetail] = useState<{ scope: string; instance?: Instance; error?: string }>()
  const [period, setPeriod] = useState<'day' | 'week' | 'month'>('day')
  const [series, setSeries] = useState<{
    scope: string
    points?: { time: string; in_mb: number; out_mb: number }[]
    error?: string
  }>()
  const scope = JSON.stringify([region, name, credentialId, expectedArn, refresh])
  const currentDetail = detail?.scope === scope ? detail : undefined
  const inst = currentDetail?.instance
  const arn = inst?.arn
  const metricScope = JSON.stringify([scope, arn, period])
  const metrics = series?.scope === metricScope ? series : undefined

  useEffect(() => {
    const request = new AbortController()
    void api.get<Instance>(`/instances/${region}/${name}`, {
      params: { credential_id: credentialId, instance_arn: expectedArn },
      signal: request.signal,
    }).then(({ data }) => {
      if (!request.signal.aborted) setDetail({ scope, instance: data })
    }).catch((err) => {
      if (!request.signal.aborted) setDetail({ scope, error: getErrorMessage(err) })
    })
    return () => request.abort()
  }, [scope, region, name, credentialId, expectedArn])

  useEffect(() => {
    if (!arn) return
    const request = new AbortController()
    void api.get(`/metrics/${region}/${name}`, {
      params: { period, credential_id: credentialId, instance_arn: arn },
      signal: request.signal,
    }).then(({ data }) => {
      if (request.signal.aborted) return
      const points = (data.points || []).map(
        (pt: { timestamp: string; network_in_bytes: number; network_out_bytes: number }) => ({
          time: dayjs(pt.timestamp).format(period === 'day' ? 'HH:mm' : 'MM-DD HH:mm'),
          in_mb: Number((pt.network_in_bytes / (1024 * 1024)).toFixed(2)),
          out_mb: Number((pt.network_out_bytes / (1024 * 1024)).toFixed(2)),
        }),
      )
      setSeries({ scope: metricScope, points })
    }).catch((err) => {
      if (!request.signal.aborted) setSeries({ scope: metricScope, error: getErrorMessage(err) })
    })
    return () => request.abort()
  }, [metricScope, arn, region, name, credentialId, period])

  if (!currentDetail) return <Spin />

  if (!inst) {
    return <Alert type="error" message={currentDetail.error || '实例加载失败'} action={
      <Button size="small" onClick={() => setRefresh((value) => value + 1)}>重试</Button>
    } />
  }

  const limit = inst.monthly_limit_gb ?? inst.traffic?.limit_gb
  const credential = inst.credential_id == null
    ? inst.account_label || '默认凭证'
    : `${inst.account_label || '凭证'} #${inst.credential_id}`

  return (
    <div className="page-stack">
      <PageHeading title={inst.name} description={(
        <Space size={8} wrap>
          <Typography.Text type="secondary">{credential} · {inst.region}</Typography.Text>
          <InstanceStateTag state={inst.state} />
        </Space>
      )} actions={(
        <>
          <Button onClick={() => navigate('/instances')}>返回列表</Button>
          <Button onClick={() => setRefresh((value) => value + 1)}>刷新</Button>
        </>
      )} />
      <Row gutter={[16, 16]}>
        <Col xs={24} lg={8}>
          <Card title="基本信息">
            <Descriptions size="small" column={1} colon={false} styles={{ label: { minWidth: 76 } }}>
              <Descriptions.Item label="公网 IP">{inst.public_ip || '—'}</Descriptions.Item>
              <Descriptions.Item label="内网 IP">{inst.private_ip || '—'}</Descriptions.Item>
              <Descriptions.Item label="静态 IP">{inst.is_static_ip ? inst.static_ip_name || '是' : '否'}</Descriptions.Item>
              <Descriptions.Item label="镜像">{inst.blueprint_name || inst.blueprint_id || '—'}</Descriptions.Item>
              <Descriptions.Item label="套餐">{inst.bundle_id || '—'}</Descriptions.Item>
              <Descriptions.Item label="当月流量">
                <Space size={8} wrap>
                  {inst.traffic ? `${inst.traffic.total_gb} GB` : '—'}
                  {inst.traffic?.over_limit && <Tag color="red">超限</Tag>}
                </Space>
              </Descriptions.Item>
              <Descriptions.Item label="月限额">
                {limit == null ? '无限额' : `${limit} GB${inst.monthly_limit_gb == null ? '（默认）' : ''}`}
              </Descriptions.Item>
              <Descriptions.Item label="超限策略">
                {inst.auto_stop_on_limit ? <Tag color="orange">自动关机</Tag> : <Tag>仅告警</Tag>}
              </Descriptions.Item>
              <Descriptions.Item label="备注">{inst.note || '—'}</Descriptions.Item>
              <Descriptions.Item label="标签">
                {inst.tags?.length ? (
                  <Space wrap size={[4, 4]}>
                    {inst.tags.map(({ key, value }) => (
                      <Tag key={key} color="blue" style={{ whiteSpace: 'normal', overflowWrap: 'anywhere' }}>
                        {value ? `${key}=${value}` : key}
                      </Tag>
                    ))}
                  </Space>
                ) : '—'}
              </Descriptions.Item>
            </Descriptions>
          </Card>
        </Col>
        <Col xs={24} lg={16}>
          <Card
            title="流量趋势（估算）"
            extra={
              <Select
                aria-label="流量周期"
                value={period}
                style={{ width: 120 }}
                onChange={(v) => setPeriod(v)}
                options={[
                  { value: 'day', label: '近 24 小时' },
                  { value: 'week', label: '近 7 天' },
                  { value: 'month', label: '近 30 天' },
                ]}
              />
            }
          >
            {metrics?.error && <Alert type="error" message={metrics.error} />}
            <Spin spinning={Boolean(arn && !metrics)}>
              <div style={{ width: '100%', height: 320 }}>
                <ResponsiveContainer>
                  <LineChart data={metrics?.points || []}>
                    <CartesianGrid strokeDasharray="3 3" />
                    <XAxis dataKey="time" minTickGap={24} />
                    <YAxis unit=" MB" />
                    <Tooltip />
                    <Legend />
                    <Line type="monotone" dataKey="in_mb" name="入站 MB" stroke="#1677ff" dot={false} />
                    <Line type="monotone" dataKey="out_mb" name="出站 MB" stroke="#52c41a" dot={false} />
                  </LineChart>
                </ResponsiveContainer>
              </div>
            </Spin>
          </Card>
        </Col>
      </Row>
    </div>
  )
}

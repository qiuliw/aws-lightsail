import { Alert, Button, Card, Col, List, Row, Statistic, Tag, Typography, Spin, Space } from 'antd'
import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import api, { Instance, TrafficSummary, getErrorMessage } from '../api/client'
import { useAuth } from '../auth/AuthContext'
import PageHeading from '../components/PageHeading'

export default function DashboardPage() {
  const { user } = useAuth()
  const [instances, setInstances] = useState<Instance[]>([])
  const [traffic, setTraffic] = useState<TrafficSummary | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [scanErrors, setScanErrors] = useState(0)

  const load = async () => {
    setLoading(true)
    setError(null)
    try {
      if (!user?.has_credentials) {
        setInstances([])
        setTraffic(null)
        setScanErrors(0)
        return
      }
      const [instRes, trafRes] = await Promise.all([
        api.get<Instance[]>('/instances'),
        api.get<TrafficSummary>('/traffic/summary'),
      ])
      setInstances(instRes.data)
      setScanErrors(Number(instRes.headers['x-instance-scan-errors']) || 0)
      setTraffic(trafRes.data)
    } catch (err) {
      setError(getErrorMessage(err))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void load()
  }, [user?.has_credentials])

  if (!user?.has_credentials) {
    return (
      <div className="page-stack">
        <PageHeading title="总览" />
        <Alert
          type="info"
          showIcon
          message="请先绑定 AWS 凭证"
          description={<Link to="/credentials">绑定凭证</Link>}
        />
      </div>
    )
  }

  const running = instances.filter((i) => i.state === 'running').length
  const overLimit = traffic?.instances.filter((i) => i.over_limit) || []
  return (
    <Spin spinning={loading}>
      <div className="page-stack">
        <PageHeading title="总览" actions={<Button onClick={() => void load()}>刷新</Button>} />

        {error && <Alert type="error" showIcon message={error} />}
        {!error && scanErrors > 0 && <Alert type="warning" showIcon message="部分区域扫描失败，实例统计可能不完整。" />}

        <Row gutter={[12, 12]}>
          <Col xs={12} sm={6}>
            <Card size="small">
              <Statistic title={scanErrors ? '已扫描实例' : '实例总数'} value={instances.length} />
            </Card>
          </Col>
          <Col xs={12} sm={6}>
            <Card size="small">
              <Statistic title="运行中" value={running} valueStyle={{ color: '#3f8600' }} />
            </Card>
          </Col>
          <Col xs={12} sm={6}>
            <Card size="small">
              <Statistic
                title="超限实例"
                value={overLimit.length}
                valueStyle={{ color: overLimit.length ? '#cf1322' : undefined }}
              />
            </Card>
          </Col>
          <Col xs={12} sm={6}>
            <Card size="small">
              <Statistic title="AWS 凭证" value={user.credential_count || 0} />
            </Card>
          </Col>
        </Row>

        {overLimit.length > 0 && (
          <Alert
            type="warning"
            showIcon
            message="月流量超限"
            description={
              <List
                size="small"
                rowKey={(row) => `${row.credential_id}/${row.region}/${row.name}`}
                dataSource={overLimit}
                renderItem={(item) => (
                  <List.Item style={{ overflowWrap: 'anywhere' }}>
                    <Space wrap size={6}>
                      <Typography.Text strong>{item.name}</Typography.Text>
                      <Typography.Text type="secondary">
                        {item.account_label || (item.credential_id ? `#${item.credential_id}` : '')} {item.region}
                      </Typography.Text>
                      <span>{item.total_gb} / {item.limit_gb} GB</span>
                      {item.auto_stop_on_limit && <Tag color="orange">已开启自动关机</Tag>}
                    </Space>
                  </List.Item>
                )}
              />
            }
          />
        )}

        <Card size="small" title={traffic ? `地区流量（${traffic.year_month}）` : '地区流量'}>
          <List
            size="small"
            rowKey="region"
            dataSource={traffic?.by_region || []}
            locale={{ emptyText: '暂无流量记录' }}
            renderItem={(item) => (
              <List.Item>
                <span>{item.region}</span>
                <Space wrap>
                  <Typography.Text type="secondary">{item.instance_count} 台</Typography.Text>
                  <Typography.Text strong>{item.total_gb} GB</Typography.Text>
                </Space>
              </List.Item>
            )}
          />
        </Card>
      </div>
    </Spin>
  )
}

import {
  Alert,
  Button,
  Card,
  Form,
  Input,
  Modal,
  Popconfirm,
  Space,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from 'antd'
import { useEffect, useRef, useState } from 'react'
import api, { CredentialItem, CredentialOut, RegionItem, getErrorMessage } from '../api/client'
import { useAuth } from '../auth/AuthContext'
import PageHeading from '../components/PageHeading'
import dayjs from 'dayjs'

function tierColor(tier?: string | null): string {
  if (!tier) return 'default'
  const n = parseFloat(tier)
  if (Number.isNaN(n)) return 'blue'
  if (n >= 32) return 'purple'
  if (n >= 20) return 'geekblue'
  if (n >= 8) return 'green'
  if (n >= 5) return 'cyan'
  return 'orange'
}

function regionStatusMeta(status?: string): { color: string; text: string } {
  switch (status) {
    case 'ENABLED_BY_DEFAULT':
      return { color: 'blue', text: '默认启用' }
    case 'ENABLED':
      return { color: 'green', text: '已启用' }
    case 'ENABLING':
      return { color: 'processing', text: '启用中' }
    case 'DISABLING':
      return { color: 'warning', text: '停用中' }
    case 'DISABLED':
      return { color: 'default', text: '未启用' }
    default:
      return { color: 'default', text: status || '未知' }
  }
}

export default function CredentialsPage() {
  const { refreshMe } = useAuth()
  const [items, setItems] = useState<CredentialItem[]>([])
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [quotaLoadingId, setQuotaLoadingId] = useState<number | null>(null)
  const [regionModalCred, setRegionModalCred] = useState<CredentialItem | null>(null)
  const [regionItems, setRegionItems] = useState<RegionItem[]>([])
  const [regionLoading, setRegionLoading] = useState(false)
  const [togglingRegion, setTogglingRegion] = useState<string | null>(null)
  const regionRequest = useRef<AbortController>()
  const activeCredential = useRef<number | null>(null)
  const [form] = Form.useForm()

  const loadRegions = async (credId: number, refresh = true) => {
    if (activeCredential.current !== credId) return
    regionRequest.current?.abort()
    const request = new AbortController()
    regionRequest.current = request
    setRegionLoading(true)
    try {
      const res = await api.get<RegionItem[]>('/catalog/regions', {
        params: { credential_id: credId, include_disabled: true, refresh },
        signal: request.signal,
      })
      if (!request.signal.aborted) setRegionItems(res.data || [])
    } catch (err) {
      if (!request.signal.aborted) {
        setRegionItems([])
        message.error(getErrorMessage(err))
      }
    } finally {
      if (!request.signal.aborted) setRegionLoading(false)
    }
  }

  const openRegionModal = (cred: CredentialItem) => {
    activeCredential.current = cred.id
    setRegionModalCred(cred)
    setRegionItems([])
    void loadRegions(cred.id, true)
  }

  const closeRegionModal = () => {
    regionRequest.current?.abort()
    activeCredential.current = null
    setRegionModalCred(null)
  }

  const toggleRegion = async (credId: number | undefined, region: string, enable: boolean) => {
    if (credId == null || activeCredential.current !== credId || regionLoading || togglingRegion) return
    setTogglingRegion(region)
    try {
      const action = enable ? 'enable' : 'disable'
      const res = await api.post<{ message: string }>(
        `/catalog/regions/${encodeURIComponent(region)}/${action}`,
        null,
        { params: { credential_id: credId } },
      )
      message.success(res.data.message || (enable ? `已提交启用 ${region}` : `已提交停用 ${region}`))
      await loadRegions(credId, true)
    } catch (err) {
      message.error(getErrorMessage(err))
    } finally {
      setTogglingRegion(null)
    }
  }

  const load = async () => {
    setLoading(true)
    try {
      const res = await api.get<CredentialOut>('/credentials')
      setItems(res.data.items || [])
    } catch (err) {
      message.error(getErrorMessage(err))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void load()
    return () => {
      regionRequest.current?.abort()
      activeCredential.current = null
    }
  }, [])

  const refreshQuota = async (id: number) => {
    setQuotaLoadingId(id)
    try {
      const res = await api.post<CredentialItem>(`/credentials/${id}/quotas`)
      setItems((prev) => prev.map((x) => (x.id === id ? { ...x, ...res.data } : x)))
      if (res.data.vcpu_tier) {
        message.success(`配额：${res.data.vcpu_tier}${res.data.vcpu_quota != null ? `（${res.data.vcpu_quota} vCPU/Region）` : ''}`)
      } else {
        message.warning(res.data.quota_message || '未能读取 vCPU 配额')
      }
    } catch (err) {
      message.error(getErrorMessage(err))
    } finally {
      setQuotaLoadingId(null)
    }
  }

  return (
    <div className="page-stack">
      <PageHeading title="AWS 凭证" />

      <Card title={`已绑定 ${items.length} 组`} loading={loading}>
        <Table
          rowKey="id"
          size="small"
          dataSource={items}
          pagination={false}
          scroll={{ x: 760 }}
          columns={[
            {
              title: '凭证名称',
              dataIndex: 'account_label',
              render: (v, row) => (
                <Space size={6} wrap>
                  {v || `凭证 #${row.id}`}
                  {row.is_default ? <Tag color="blue">默认</Tag> : null}
                </Space>
              ),
            },
            { title: 'Access Key', dataIndex: 'access_key_masked' },
            {
              title: 'Lightsail 配额',
              key: 'quota',
              render: (_, row) => {
                if (row.vcpu_tier || row.vcpu_quota != null) {
                  const used =
                    row.used_vcpu != null
                      ? `已用 ${row.used_vcpu} vCPU` +
                        (row.used_instance_count != null ? ` / ${row.used_instance_count} 台` : '')
                      : null
                  const remain =
                    row.remaining_vcpu != null ? `剩余约 ${row.remaining_vcpu} vCPU` : null
                  const tip = [
                    row.quota_region ? `区域 ${row.quota_region}` : null,
                    row.vcpu_quota != null ? `vCPU 配额 ${row.vcpu_quota}` : null,
                    row.static_ip_quota != null ? `静态 IP 配额: ${row.static_ip_quota}` : null,
                    used,
                    remain,
                    row.quota_message,
                    row.quota_checked_at
                      ? `检测于 ${dayjs(row.quota_checked_at).format('YYYY-MM-DD HH:mm')}`
                      : null,
                  ]
                    .filter(Boolean)
                    .join('\n')
                  return (
                    <Tooltip title={<span style={{ whiteSpace: 'pre-line' }}>{tip}</span>}>
                      <Space size={4} wrap>
                        <Tag color={tierColor(row.vcpu_tier)}>{row.vcpu_tier || `${row.vcpu_quota}V`}</Tag>
                        {row.used_vcpu != null && row.vcpu_quota != null ? (
                          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                            {row.used_vcpu}/{row.vcpu_quota}
                          </Typography.Text>
                        ) : null}
                      </Space>
                    </Tooltip>
                  )
                }
                if (row.quota_message) {
                  return (
                    <Tooltip title={row.quota_message}>
                      <Tag>未知</Tag>
                    </Tooltip>
                  )
                }
                return <Typography.Text type="secondary">未检测</Typography.Text>
              },
            },
            {
              title: '最近校验',
              dataIndex: 'last_validated_at',
              render: (v) => (v ? dayjs(v).format('YYYY-MM-DD HH:mm') : '-'),
            },
            {
              title: '操作',
              render: (_, row) => (
                <Space size={6} wrap>
                  {!row.is_default && (
                    <Button
                      size="small"
                      onClick={async () => {
                        try {
                          const res = await api.post<CredentialOut>(`/credentials/${row.id}/default`)
                          setItems(res.data.items || [])
                          message.success('已设为默认')
                          await refreshMe()
                        } catch (err) {
                          message.error(getErrorMessage(err))
                        }
                      }}
                    >
                      设为默认
                    </Button>
                  )}
                  <Button
                    size="small"
                    onClick={async () => {
                      try {
                        await api.post(`/credentials/${row.id}/validate`)
                        message.success('校验成功（已同步配额）')
                        void load()
                      } catch (err) {
                        message.error(getErrorMessage(err))
                      }
                    }}
                  >
                    校验
                  </Button>
                  <Button
                    size="small"
                    loading={quotaLoadingId === row.id}
                    onClick={() => void refreshQuota(row.id)}
                  >
                    检测配额
                  </Button>
                  <Button size="small" onClick={() => openRegionModal(row)}>
                    区域管理
                  </Button>
                  <Popconfirm
                    title="确认删除该凭证？"
                    description="相关本地限额设置与流量记录会一并删除。"
                    onConfirm={async () => {
                      try {
                        await api.delete(`/credentials/${row.id}`)
                        message.success('已删除')
                        await load()
                        await refreshMe()
                      } catch (err) {
                        message.error(getErrorMessage(err))
                      }
                    }}
                  >
                    <Button size="small" danger>
                      删除
                    </Button>
                  </Popconfirm>
                </Space>
              ),
            },
          ]}
        />
      </Card>

      <Card title="添加凭证" style={{ maxWidth: 720 }}>
        <Form
          form={form}
          layout="vertical"
          initialValues={{ is_default: items.length === 0 }}
          onFinish={async (values) => {
            setSaving(true)
            try {
              const res = await api.post<CredentialOut>('/credentials', values)
              setItems(res.data.items || [])
              const latest = res.data.items?.[res.data.items.length - 1]
              const tier = latest?.vcpu_tier
              message.success(tier ? `添加成功，配额 ${tier}` : '添加成功')
              form.resetFields()
              form.setFieldsValue({ is_default: false })
              await refreshMe()
            } catch (err) {
              message.error(getErrorMessage(err))
            } finally {
              setSaving(false)
            }
          }}
        >
          <Form.Item
            name="access_key_id"
            label="Access Key ID"
            rules={[{ required: true, message: '必填' }]}
          >
            <Input placeholder="AKIA..." autoComplete="off" />
          </Form.Item>
          <Form.Item
            name="secret_access_key"
            label="Secret Access Key"
            rules={[{ required: true, message: '必填' }]}
          >
            <Input.Password placeholder="密钥" autoComplete="new-password" />
          </Form.Item>
          <Form.Item name="account_label" label="凭证名称">
            <Input placeholder="例如生产账号" />
          </Form.Item>
          <Form.Item
            name="is_default"
            label="设为默认凭证"
            valuePropName="checked"
          >
            <Switch />
          </Form.Item>
          <Button type="primary" htmlType="submit" loading={saving}>
            添加并校验
          </Button>
        </Form>
      </Card>

      <Modal
        title={`AWS 区域管理 — ${regionModalCred?.account_label || (regionModalCred ? `凭证 #${regionModalCred.id}` : '')}`}
        open={Boolean(regionModalCred)}
        onCancel={closeRegionModal}
        width={720}
        footer={[
          <Button
            key="refresh"
            loading={regionLoading}
            onClick={() => regionModalCred && void loadRegions(regionModalCred.id, true)}
          >
            刷新状态
          </Button>,
          <Button key="close" type="primary" onClick={closeRegionModal}>
            关闭
          </Button>,
        ]}
      >
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message="仅扫描已启用的区域。变更通常需几分钟生效。"
        />
        <Table
          rowKey="name"
          size="small"
          loading={regionLoading}
          dataSource={regionItems}
          pagination={false}
          scroll={{ x: 520, y: 420 }}
          columns={[
            { title: '区域代码', dataIndex: 'name', width: 160 },
            { title: '名称', dataIndex: 'display_name' },
            {
              title: '启用状态',
              dataIndex: 'opt_in_status',
              width: 120,
              render: (v) => {
                const meta = regionStatusMeta(v)
                return <Tag color={meta.color}>{meta.text}</Tag>
              },
            },
            {
              title: '操作',
              width: 120,
              render: (_, row) => {
                if (row.opt_in_status === 'ENABLED_BY_DEFAULT') {
                  return <Typography.Text type="secondary">默认区域</Typography.Text>
                }
                if (row.opt_in_status === 'ENABLING' || row.opt_in_status === 'DISABLING') {
                  return <Typography.Text type="secondary">处理中...</Typography.Text>
                }
                if (row.opt_in_status === 'DISABLED') {
                  return (
                    <Button
                      size="small"
                      type="primary"
                      disabled={regionLoading || Boolean(togglingRegion)}
                      loading={togglingRegion === row.name}
                      onClick={() => void toggleRegion(regionModalCred?.id, row.name, true)}
                    >
                      启用
                    </Button>
                  )
                }
                if (row.opt_in_status === 'ENABLED') {
                  return (
                    <Popconfirm
                      title={`停用 ${regionModalCred?.account_label || '凭证'} #${regionModalCred?.id} 的 ${row.name}？`}
                      description="请确保该区域已无运行中的 AWS 资源。"
                      onConfirm={() => void toggleRegion(regionModalCred?.id, row.name, false)}
                    >
                      <Button size="small" danger disabled={regionLoading || Boolean(togglingRegion)} loading={togglingRegion === row.name}>
                        停用
                      </Button>
                    </Popconfirm>
                  )
                }
                return <Typography.Text type="secondary">-</Typography.Text>
              },
            },
          ]}
        />
      </Modal>
    </div>
  )
}

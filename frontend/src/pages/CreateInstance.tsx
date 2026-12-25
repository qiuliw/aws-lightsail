import {
  Alert,
  Button,
  Card,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Typography,
  message,
} from 'antd'
import { useEffect, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import api, { CredentialItem, CredentialOut, getErrorMessage } from '../api/client'
import { useAuth } from '../auth/AuthContext'

interface BatchCreateItem {
  name: string
  region: string
  credential_id?: number | null
  status: 'success' | 'error' | string
  public_ip?: string | null
  static_ip_name?: string | null
  message: string
}

interface BatchCreateResult {
  total: number
  succeeded: int_or_num
  failed: int_or_num
  items: BatchCreateItem[]
  password?: string
}

type int_or_num = number

function csvEscape(v: unknown): string {
  const s = v == null ? '' : String(v)
  if (/[",\r\n]/.test(s)) return `"${s.replace(/"/g, '""')}"`
  return s
}

function downloadTextFile(filename: string, content: string, mime = 'text/plain;charset=utf-8') {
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

interface Region {
  name: string
  display_name: string
}
interface Bundle {
  bundle_id: string
  name: string
  price?: number
  cpu_count?: number
  ram_size_in_gb?: number
  transfer_per_month_in_gb?: number
  is_active: boolean
}
interface Blueprint {
  blueprint_id: string
  name: string
  platform?: string
  group?: string
  type?: string
  version?: string
  is_active: boolean
}

interface RegionQuota {
  region: string
  vcpu_quota?: number | null
  vcpu_tier?: string | null
  used_vcpu?: number | null
  used_instance_count?: number | null
  remaining_vcpu?: number | null
  static_ip_quota?: number | null
  used_static_ips?: number | null
  remaining_static_ips?: number | null
  message?: string | null
}

/** 镜像下拉文案：必须带上版本，否则多个 Ubuntu/Debian 会显示成同一项 */
function blueprintLabel(b: Blueprint): string {
  const parts: string[] = [b.name || b.blueprint_id]
  if (b.version) parts.push(b.version)
  if (b.type && b.type !== 'os') parts.push(b.type)
  if (b.group && b.group !== b.name) parts.push(b.group)
  // 平台对同类 OS 往往相同，放最后作参考
  if (b.platform) parts.push(b.platform)
  // 同名同版本时用 blueprint_id 区分（极少数情况）
  const base = parts.join(' · ')
  return `${base}  (${b.blueprint_id})`
}

export default function CreateInstancePage() {
  const { user } = useAuth()
  const [form] = Form.useForm()
  const [creds, setCreds] = useState<CredentialItem[]>([])
  const [regions, setRegions] = useState<Region[]>([])
  const [bundles, setBundles] = useState<Bundle[]>([])
  const [blueprints, setBlueprints] = useState<Blueprint[]>([])
  const [loadingMeta, setLoadingMeta] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [selectedPlatform, setSelectedPlatform] = useState<string | undefined>()
  const [regionQuota, setRegionQuota] = useState<RegionQuota | null>(null)
  const [batchResult, setBatchResult] = useState<BatchCreateResult | null>(null)
  const countVal = Form.useWatch('count', form) ?? 1
  const startIndexVal = Form.useWatch('start_index', form) ?? 1
  const nameVal = Form.useWatch('instance_name', form) || 'my-instance'
  const bundleIdVal = Form.useWatch('bundle_id', form)
  const allocateStaticIpVal = Form.useWatch('allocate_static_ip', form) ?? true
  const selectedBundle = bundles.find((b) => b.bundle_id === bundleIdVal)
  const maxByQuota =
    regionQuota?.remaining_vcpu != null && selectedBundle?.cpu_count && selectedBundle.cpu_count > 0
      ? Math.floor(regionQuota.remaining_vcpu / selectedBundle.cpu_count)
      : null
  const effectiveMaxCount = maxByQuota != null ? Math.min(500, Math.max(1, maxByQuota)) : 500
  const remainingStaticIps = regionQuota?.remaining_static_ips ?? null
  const navigate = useNavigate()

  useEffect(() => {
    if (!user?.has_credentials) return
    void (async () => {
      try {
        const cRes = await api.get<CredentialOut>('/credentials')
        const items = cRes.data.items || []
        setCreds(items)
        const defaultId = items.find((c) => c.is_default)?.id || items[0]?.id
        if (defaultId) {
          form.setFieldsValue({ credential_id: defaultId })
          await loadRegions(defaultId)
        }
      } catch (err) {
        message.error(getErrorMessage(err))
      }
    })()
  }, [user?.has_credentials])

  const loadRegions = async (credentialId: number) => {
    try {
      const res = await api.get<Region[]>('/catalog/regions', {
        params: { credential_id: credentialId },
      })
      setRegions(res.data)
      setBundles([])
      setBlueprints([])
      setRegionQuota(null)
      form.setFieldsValue({ region: undefined, blueprint_id: undefined, bundle_id: undefined })
    } catch (err) {
      message.error(getErrorMessage(err))
    }
  }

  const loadCatalog = async (region: string, credentialId: number) => {
    setLoadingMeta(true)
    setRegionQuota(null)
    form.setFieldsValue({ blueprint_id: undefined, bundle_id: undefined, password: undefined, password_confirm: undefined })
    setSelectedPlatform(undefined)
    try {
      const [bRes, pRes, qRes] = await Promise.all([
        api.get<Bundle[]>('/catalog/bundles', { params: { region, credential_id: credentialId } }),
        api.get<Blueprint[]>('/catalog/blueprints', {
          params: { region, credential_id: credentialId },
        }),
        api
          .get<RegionQuota>(`/credentials/${credentialId}/quotas`, { params: { region } })
          .catch(() => null),
      ])
      if (qRes?.data) {
        setRegionQuota(qRes.data)
      }
      setBundles(bRes.data.filter((b) => b.is_active !== false))
      const bps = pRes.data.filter((b) => b.is_active !== false)
      bps.sort((a, c) => {
        // OS 优先，再按名称+版本
        const score = (x: Blueprint) => (x.type === 'os' ? 0 : 1)
        const s = score(a) - score(c)
        if (s !== 0) return s
        const na = `${a.name || ''} ${a.version || ''}`.toLowerCase()
        const nc = `${c.name || ''} ${c.version || ''}`.toLowerCase()
        return na.localeCompare(nc)
      })
      setBlueprints(bps)
    } catch (err) {
      message.error(getErrorMessage(err))
    } finally {
      setLoadingMeta(false)
    }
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
    <Space direction="vertical" size="large" style={{ width: '100%', maxWidth: 720 }}>
      <Typography.Title level={3} style={{ margin: 0 }}>
        开通实例
      </Typography.Title>
      <Card>
        <Form
          form={form}
          layout="vertical"
          initialValues={{
            allocate_static_ip: true,
            open_all_ports: true,
            enable_ssh_password_auth: true,
            count: 1,
            start_index: 1,
          }}
          onFinish={async (values) => {
            setSubmitting(true)
            try {
              const { password_confirm: _confirm, count, start_index, ...payload } = values
              if (selectedPlatform) payload.platform = selectedPlatform
              const usedPassword = payload.password ? String(payload.password) : undefined
              // 未填写时不要传 password 字段，让后端走默认行为
              if (!payload.password) delete payload.password
              const totalCount = Number(count) || 1
              if (totalCount > 1) {
                const res = await api.post<BatchCreateResult>(
                  '/instances/batch',
                  { ...payload, count: totalCount, start_index: Number(start_index) || 1 },
                  { timeout: 900000 },
                )
                setBatchResult({ ...res.data, password: usedPassword })
                if (res.data.failed === 0) {
                  message.success(`批量开通完成：成功 ${res.data.succeeded}/${res.data.total} 台`)
                } else {
                  message.warning(
                    `批量开通完成：成功 ${res.data.succeeded} 台，失败 ${res.data.failed} 台`,
                  )
                }
              } else {
                const res = await api.post('/instances', payload, { timeout: 300000 })
                message.success(res.data.message || '创建请求已提交')
                navigate('/instances')
              }
            } catch (err) {
              message.error(getErrorMessage(err))
            } finally {
              setSubmitting(false)
            }
          }}
        >
          <Form.Item
            name="credential_id"
            label="使用的 AWS 凭证"
            rules={[{ required: true, message: '请选择凭证' }]}
          >
            <Select
              options={creds.map((c) => ({
                value: c.id,
                label: `${c.account_label || '凭证'} #${c.id}${c.is_default ? ' (默认)' : ''} · ${c.access_key_masked}`,
              }))}
              onChange={(v) => void loadRegions(v)}
            />
          </Form.Item>

          <Form.Item name="region" label="地区" rules={[{ required: true, message: '请选择地区' }]}>
            <Select
              showSearch
              optionFilterProp="label"
              placeholder="选择 Lightsail 地区"
              options={regions.map((r) => ({
                value: r.name,
                label: `${r.display_name} (${r.name})`,
              }))}
              onChange={(v) => {
                const cid = form.getFieldValue('credential_id')
                if (cid) void loadCatalog(v, cid)
              }}
            />
          </Form.Item>

          <Form.Item
            name="instance_name"
            label={countVal > 1 ? '实例名称前缀' : '实例名称'}
            extra={
              countVal > 1
                ? `将并发批量创建：${nameVal}-${startIndexVal} ～ ${nameVal}-${startIndexVal + countVal - 1}`
                : undefined
            }
            rules={[
              { required: true, message: '请输入名称' },
              {
                pattern: /^[a-zA-Z0-9][a-zA-Z0-9-]*$/,
                message: '仅字母数字和连字符，且以字母或数字开头',
              },
            ]}
          >
            <Input placeholder="my-instance" />
          </Form.Item>

          <Space align="start" size="middle" style={{ width: '100%' }}>
            <Form.Item
              name="count"
              label="开通数量"
              extra={
                maxByQuota != null
                  ? `按当前区域剩余配额与所选套餐，最多可开 ${maxByQuota} 台`
                  : '按所选区域与套餐配额动态限制（单次上限 500 台）'
              }
              rules={[
                { required: true, message: '请输入数量' },
                {
                  validator: async (_, val) => {
                    const n = Number(val)
                    if (!n || n < 1) throw new Error('数量至少为 1')
                    if (maxByQuota != null && n > maxByQuota) {
                      throw new Error(`超出该区域剩余 vCPU 配额，最多可开 ${maxByQuota} 台`)
                    }
                  },
                },
              ]}
            >
              <InputNumber min={1} max={effectiveMaxCount} precision={0} style={{ width: 160 }} />
            </Form.Item>
            {countVal > 1 && (
              <Form.Item
                name="start_index"
                label="起始编号"
                extra="自动拼接在名称前缀后"
              >
                <InputNumber min={1} max={9999} precision={0} style={{ width: 160 }} />
              </Form.Item>
            )}
          </Space>

          {regionQuota && (
            <Alert
              type={maxByQuota === 0 ? 'error' : 'info'}
              showIcon
              style={{ marginBottom: 16 }}
              message={
                <span>
                  区域 <strong>{regionQuota.region}</strong> 实时配额：
                  {regionQuota.vcpu_quota != null
                    ? `剩余 ${regionQuota.remaining_vcpu ?? '?'} / ${regionQuota.vcpu_quota} vCPU`
                    : 'vCPU 配额未知'}
                  {regionQuota.static_ip_quota != null
                    ? `，静态 IP 剩余 ${regionQuota.remaining_static_ips ?? '?'} / ${regionQuota.static_ip_quota} 个`
                    : ''}
                  {maxByQuota != null
                    ? `；当前套餐（${selectedBundle?.cpu_count} vCPU）最多可开 ${maxByQuota} 台`
                    : ''}
                </span>
              }
            />
          )}

          {allocateStaticIpVal && remainingStaticIps != null && countVal > remainingStaticIps && (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 16 }}
              message={`当前区域剩余静态 IP 配额仅 ${remainingStaticIps} 个，开通 ${countVal} 台时超出部分将无法绑定静态 IP（仍会分配默认公网 IP）。`}
              action={
                <Button
                  size="small"
                  onClick={() => form.setFieldsValue({ allocate_static_ip: false })}
                >
                  关闭自动静态 IP
                </Button>
              }
            />
          )}

          <Form.Item
            name="blueprint_id"
            label="系统镜像"
            rules={[{ required: true, message: '请选择镜像' }]}
          >
            <Select
              showSearch
              loading={loadingMeta}
              optionFilterProp="label"
              placeholder="Ubuntu / Debian / Windows ..."
              options={blueprints.map((b) => ({
                value: b.blueprint_id,
                label: blueprintLabel(b),
              }))}
              onChange={(v) => {
                const bp = blueprints.find((b) => b.blueprint_id === v)
                setSelectedPlatform(bp?.platform)
              }}
            />
          </Form.Item>

          <Form.Item name="bundle_id" label="套餐" rules={[{ required: true, message: '请选择套餐' }]}>
            <Select
              showSearch
              loading={loadingMeta}
              optionFilterProp="label"
              placeholder="nano / micro / small ..."
              options={bundles.map((b) => ({
                value: b.bundle_id,
                label: `${b.name} · $${b.price ?? '?'}/月 · ${b.cpu_count ?? '?'} vCPU · ${
                  b.ram_size_in_gb ?? '?'
                } GB · 流量 ${b.transfer_per_month_in_gb ?? '?'} GB`,
              }))}
            />
          </Form.Item>

          <Form.Item
            name="password"
            label="自定义密码"
            extra={
              selectedPlatform && selectedPlatform.toUpperCase().includes('WIN')
                ? '可选。将设置 Windows Administrator 密码，实例首次启动后生效。'
                : '可选。将为 root 与常见默认用户设置登录密码，并开启 SSH 密码认证；首次启动后生效。'
            }
            rules={[
              {
                validator: async (_, value) => {
                  if (!value) return
                  if (String(value).length < 8 || String(value).length > 64) {
                    throw new Error('密码长度需为 8-64 位')
                  }
                  if (String(value) !== String(value).trim()) {
                    throw new Error('密码不能包含首尾空格')
                  }
                },
              },
            ]}
          >
            <Input.Password placeholder="留空则使用系统默认（密钥/随机密码）" autoComplete="new-password" />
          </Form.Item>

          <Form.Item
            name="password_confirm"
            label="确认密码"
            dependencies={["password"]}
            rules={[
              ({ getFieldValue }) => ({
                validator: async (_, value) => {
                  const pwd = getFieldValue('password')
                  if (!pwd && !value) return
                  if (pwd && !value) throw new Error('请再次输入密码')
                  if (pwd !== value) throw new Error('两次输入的密码不一致')
                },
              }),
            ]}
          >
            <Input.Password placeholder="再次输入自定义密码" autoComplete="new-password" />
          </Form.Item>
          {!(selectedPlatform && selectedPlatform.toUpperCase().includes('WIN')) && (
            <Form.Item
              name="enable_ssh_password_auth"
              label="开启 SSH 密码登录（含 root）"
              valuePropName="checked"
              extra="默认开启。首次启动时写入 /etc/ssh/sshd_config.d/00-custom-password-auth.conf 并重启 sshd；关闭则保持仅 SSH 密钥登录。"
            >
              <Switch />
            </Form.Item>
          )}

          <Form.Item
            name="open_all_ports"
            label="开放全部防火墙端口"
            valuePropName="checked"
            extra="默认开启。创建后自动放行所有协议 0-65535（任意 IPv4/IPv6），并保留 Lightsail 浏览器 SSH/RDP。"
          >
            <Switch />
          </Form.Item>

          <Form.Item
            name="allocate_static_ip"
            label="自动分配并绑定静态 IP"
            valuePropName="checked"
            extra="建议开启。一键换 IP 与删除清理均基于静态 IP。"
          >
            <Switch />
          </Form.Item>

          <Button type="primary" htmlType="submit" loading={submitting} block>
            {countVal > 1 ? `批量开通 ${countVal} 台实例` : '创建'}
          </Button>
        </Form>
      </Card>

      <Modal
        title={
          batchResult
            ? `批量开通结果（成功 ${batchResult.succeeded} / 共 ${batchResult.total}）`
            : '批量开通结果'
        }
        open={Boolean(batchResult)}
        onCancel={() => setBatchResult(null)}
        width={780}
        footer={[
          <Button
            key="copy"
            onClick={async () => {
              if (!batchResult) return
              const lines = batchResult.items
                .filter((x) => x.status === 'success')
                .map((x) =>
                  [x.name, x.region, x.public_ip || '-', batchResult.password || '']
                    .filter((p) => p !== '')
                    .join(' | '),
                )
              if (!lines.length) {
                message.warning('没有成功的实例可复制')
                return
              }
              try {
                await navigator.clipboard.writeText(lines.join('\n'))
                message.success(`已复制 ${lines.length} 条记录`)
              } catch {
                downloadTextFile(`lightsail-batch-${Date.now()}.txt`, lines.join('\n'))
                message.success('已下载 TXT 文件')
              }
            }}
          >
            复制成功列表
          </Button>,
          <Button
            key="csv"
            onClick={() => {
              if (!batchResult) return
              const header = ['名称', '地区', '公网IP', 'SSH端口', 'SSH用户', 'SSH密码', '状态', '静态IP名称', '结果说明']
              const rows = batchResult.items.map((x) => [
                x.name,
                x.region,
                x.public_ip || '',
                22,
                selectedPlatform && selectedPlatform.toUpperCase().includes('WIN') ? 'Administrator' : 'root',
                x.status === 'success' ? batchResult.password || '' : '',
                x.status,
                x.static_ip_name || '',
                x.message,
              ])
              const csv = '\uFEFF' + [header, ...rows].map((r) => r.map(csvEscape).join(',')).join('\r\n')
              downloadTextFile(
                `lightsail-batch-${Date.now()}.csv`,
                csv,
                'text/csv;charset=utf-8',
              )
              message.success('已导出 CSV')
            }}
          >
            导出 CSV
          </Button>,
          <Button
            key="go"
            type="primary"
            onClick={() => {
              setBatchResult(null)
              navigate('/instances')
            }}
          >
            前往实例列表
          </Button>,
        ]}
      >
        <Table
          rowKey="name"
          size="small"
          pagination={false}
          dataSource={batchResult?.items || []}
          scroll={{ y: 360 }}
          columns={[
            { title: '名称', dataIndex: 'name', width: 160 },
            { title: '地区', dataIndex: 'region', width: 130 },
            { title: '公网 IP', dataIndex: 'public_ip', width: 140, render: (v) => v || '-' },
            {
              title: '状态',
              dataIndex: 'status',
              width: 90,
              render: (v) =>
                v === 'success' ? <Tag color="green">成功</Tag> : <Tag color="red">失败</Tag>,
            },
            { title: '说明', dataIndex: 'message' },
          ]}
        />
      </Modal>
    </Space>
  )
}

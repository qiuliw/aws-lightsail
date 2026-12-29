import {
  Alert,
  Button,
  Card,
  Col,
  ConfigProvider,
  Form,
  Input,
  InputNumber,
  Modal,
  Row,
  Select,
  Switch,
  Table,
  Tag,
  message,
} from 'antd'
import { isAxiosError } from 'axios'
import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import api, { CredentialItem, CredentialOut, getErrorMessage } from '../api/client'
import { useAuth } from '../auth/AuthContext'
import InstanceTagFields, { serializeInstanceTags } from '../components/InstanceTagFields'
import PageHeading from '../components/PageHeading'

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
  job_id: string
  status: 'running' | 'completed' | 'interrupted'
  total: number
  succeeded: number
  failed: number
  items: BatchCreateItem[]
  needs_password?: boolean
}

function csvEscape(v: unknown): string {
  let s = v == null ? '' : String(v)
  if (/^[\t\r\n]/.test(s) || /^[=+\-@]/.test(s.normalize('NFKC').trimStart())) s = "'" + s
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
  supported_platforms?: string[]
}
interface Blueprint {
  blueprint_id: string
  name: string
  platform?: string
  type?: string
  version?: string
  is_active: boolean
}

interface RegionQuota {
  remaining_vcpu?: number | null
  remaining_static_ips?: number | null
}

type CatalogLoadError = {
  stage: 'credentials' | 'regions' | 'catalog'
  message: string
}

function blueprintLabel(b: Blueprint): string {
  if (!b.name || b.name === b.blueprint_id) return b.blueprint_id
  const version = b.version && !b.name.includes(b.version) ? ` ${b.version}` : ''
  return `${b.name}${version}（${b.blueprint_id}）`
}

function generateRequestId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  if (typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function') {
    const bytes = new Uint8Array(16)
    crypto.getRandomValues(bytes)
    bytes[6] = (bytes[6] & 0x0f) | 0x40
    bytes[8] = (bytes[8] & 0x3f) | 0x80
    const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
  }
  return `${Date.now().toString(16)}-${Math.random().toString(16).slice(2)}-${Math.random().toString(16).slice(2)}`
}

export default function CreateInstancePage() {
  const { user } = useAuth()
  const [form] = Form.useForm()
  const [creds, setCreds] = useState<CredentialItem[]>([])
  const [regions, setRegions] = useState<Region[]>([])
  const [bundles, setBundles] = useState<Bundle[]>([])
  const [blueprints, setBlueprints] = useState<Blueprint[]>([])
  const [loadingCreds, setLoadingCreds] = useState(false)
  const [credentialRetry, setCredentialRetry] = useState(0)
  const [loadingRegions, setLoadingRegions] = useState(false)
  const [loadingMeta, setLoadingMeta] = useState(false)
  const [loadError, setLoadError] = useState<CatalogLoadError | null>(null)
  const [submitting, setSubmitting] = useState(false)
  const submittingRef = useRef(false)
  const batchKey = useRef<string>()
  const retryKeys = useRef(new Map<string, string>())
  const mounted = useRef(false)
  const regionRequest = useRef<AbortController>()
  const catalogRequest = useRef<AbortController>()
  const [regionQuota, setRegionQuota] = useState<RegionQuota | null>(null)
  const [jobs, setJobs] = useState<BatchCreateResult[]>([])
  const [jobId, setJobId] = useState<string>()
  const [retrying, setRetrying] = useState(false)
  const [retryPassword, setRetryPassword] = useState<string>()
  const [jobsUnavailable, setJobsUnavailable] = useState(false)
  const [unknownResult, setUnknownResult] = useState(false)
  const credentialId = Form.useWatch('credential_id', form)
  const regionVal = Form.useWatch('region', form)
  const countVal = Form.useWatch('count', form) ?? 1
  const startIndexVal = Form.useWatch('start_index', form) ?? 1
  const nameVal = Form.useWatch('instance_name', form) || 'my-instance'
  const bundleIdVal = Form.useWatch('bundle_id', form)
  const blueprintIdVal = Form.useWatch('blueprint_id', form)
  const allocateStaticIpVal = Form.useWatch('allocate_static_ip', form) ?? true
  const selectedBundle = bundles.find((b) => b.bundle_id === bundleIdVal)
  const selectedPlatform = blueprints.find((b) => b.blueprint_id === blueprintIdVal)?.platform
  const isWindows = selectedPlatform
    ? selectedPlatform.toUpperCase().includes('WIN')
    : /windows|^win_/i.test(blueprintIdVal ?? '')
  const platform = isWindows ? 'WINDOWS' : 'LINUX_UNIX'
  const availableBundles = bundles.filter((b) => !blueprintIdVal || !b.supported_platforms?.length || b.supported_platforms.includes(platform))
  const maxByQuota =
    regionQuota?.remaining_vcpu != null && selectedBundle?.cpu_count && selectedBundle.cpu_count > 0
      ? Math.floor(regionQuota.remaining_vcpu / selectedBundle.cpu_count)
      : null
  const effectiveMaxCount = maxByQuota != null ? Math.min(500, Math.max(1, maxByQuota)) : 500
  const remainingStaticIps = regionQuota?.remaining_static_ips ?? null
  const navigate = useNavigate()
  const batchResult = jobs.find((job) => job.job_id === jobId)
  const hasRunningJob = jobs.some((job) => job.status === 'running')

  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  useEffect(() => {
    if (bundleIdVal && bundles.length && !availableBundles.some((bundle) => bundle.bundle_id === bundleIdVal)) {
      form.setFieldValue('bundle_id', undefined)
    }
  }, [bundleIdVal, blueprintIdVal, bundles, form])

  useEffect(() => {
    if (!user?.has_credentials) return
    const request = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined
    const loadJobs = async () => {
      try {
        const res = await api.get<BatchCreateResult[]>('/instances/batch-jobs', { signal: request.signal })
        if (request.signal.aborted) return
        setJobs(res.data)
        setJobsUnavailable(false)
      } catch {
        if (!request.signal.aborted) setJobsUnavailable(true)
      }
      if (hasRunningJob && !request.signal.aborted) timer = setTimeout(loadJobs, 3000)
    }
    void loadJobs()
    return () => {
      request.abort()
      clearTimeout(timer)
    }
  }, [user?.id, user?.has_credentials, hasRunningJob])

  const showJob = (job: BatchCreateResult) => {
    setJobs((current) => [job, ...current.filter((item) => item.job_id !== job.job_id)])
    setJobId(job.job_id)
  }

  const retryJob = async (job: BatchCreateResult, password?: string) => {
    setRetrying(true)
    const key = retryKeys.current.get(job.job_id) ?? generateRequestId()
    retryKeys.current.set(job.job_id, key)
    try {
      const res = await api.post<BatchCreateResult>(`/instances/batch-jobs/${job.job_id}/retry`, { password }, {
        headers: { 'Idempotency-Key': key },
      })
      if (!mounted.current) return
      setRetryPassword(undefined)
      showJob(res.data)
    } catch (err) {
      message.error(getErrorMessage(err, '重试失败，请先核对批量记录'))
    } finally {
      setRetrying(false)
    }
  }

  useEffect(() => {
    if (!user?.has_credentials) return
    const controller = new AbortController()
    setLoadingCreds(true)
    setLoadError(null)
    void (async () => {
      try {
        const cRes = await api.get<CredentialOut>('/credentials', { signal: controller.signal })
        if (controller.signal.aborted) return
        const items = cRes.data.items || []
        setCreds(items)
        const defaultId = items.find((c) => c.is_default)?.id || items[0]?.id
        if (defaultId) {
          form.setFieldsValue({ credential_id: defaultId })
          void loadRegions(defaultId)
        }
      } catch (err) {
        if (!controller.signal.aborted) {
          setLoadError({ stage: 'credentials', message: getErrorMessage(err, '无法获取凭证') })
        }
      } finally {
        if (!controller.signal.aborted) setLoadingCreds(false)
      }
    })()
    return () => {
      controller.abort()
      regionRequest.current?.abort()
      catalogRequest.current?.abort()
    }
  }, [user?.id, user?.has_credentials, credentialRetry])

  const resetCatalog = () => {
    catalogRequest.current?.abort()
    setLoadingMeta(false)
    setBundles([])
    setBlueprints([])
    setRegionQuota(null)
    form.setFieldsValue({ blueprint_id: undefined, bundle_id: undefined })
  }

  const loadRegions = async (credentialId: number) => {
    regionRequest.current?.abort()
    const controller = new AbortController()
    regionRequest.current = controller
    resetCatalog()
    form.setFieldsValue({ region: undefined })
    setRegions([])
    setLoadingRegions(true)
    setLoadError(null)
    try {
      const res = await api.get<Region[]>('/catalog/regions', {
        params: { credential_id: credentialId },
        signal: controller.signal,
      })
      if (!controller.signal.aborted) setRegions(res.data)
    } catch (err) {
      if (!controller.signal.aborted) {
        setLoadError({ stage: 'regions', message: getErrorMessage(err, '无法获取地区') })
      }
    } finally {
      if (!controller.signal.aborted) setLoadingRegions(false)
    }
  }

  const loadCatalog = async (region: string, credentialId: number) => {
    resetCatalog()
    const controller = new AbortController()
    catalogRequest.current = controller
    setLoadingMeta(true)
    setLoadError(null)
    const options = { params: { region, credential_id: credentialId }, signal: controller.signal }
    void api.get<RegionQuota>(`/credentials/${credentialId}/quotas`, options)
      .then(({ data }) => {
        if (!controller.signal.aborted) setRegionQuota(data)
      })
      .catch(() => {
        // AWS 仍会校验实际配额，估算接口失败时表单可以继续使用。
      })
    try {
      const [bRes, pRes] = await Promise.all([
        api.get<Bundle[]>('/catalog/bundles', options),
        api.get<Blueprint[]>('/catalog/blueprints', options),
      ])
      if (controller.signal.aborted) return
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
      if (!controller.signal.aborted) {
        setLoadError({ stage: 'catalog', message: getErrorMessage(err, '无法获取镜像和套餐') })
      }
    } finally {
      if (!controller.signal.aborted) setLoadingMeta(false)
    }
  }

  if (!user?.has_credentials) {
    return (
      <div className="page-stack">
        <PageHeading title="开通实例" />
        <Alert
          type="info"
          showIcon
          message="请先绑定 AWS 凭证"
          description={<Link to="/credentials">前往绑定</Link>}
        />
      </div>
    )
  }

  return (
    <div className="page-stack">
      <PageHeading title="开通实例" actions={jobs.length > 0 && (
        <Button onClick={() => setJobId(jobs[0].job_id)}>
          {hasRunningJob ? '查看开通进度' : '批量记录'}
        </Button>
      )} />
      <Card style={{ maxWidth: 820 }}>
        {loadError && (
          <Alert
            type="error"
            showIcon
            message={loadError.message}
            style={{ marginBottom: 16 }}
            action={
              <Button
                size="small"
                onClick={() => {
                  if (loadError.stage === 'credentials') setCredentialRetry((current) => current + 1)
                  if (loadError.stage === 'regions' && credentialId) void loadRegions(credentialId)
                  if (loadError.stage === 'catalog' && credentialId && regionVal) {
                    void loadCatalog(regionVal, credentialId)
                  }
                }}
              >
                重试
              </Button>
            }
          />
        )}
        <ConfigProvider theme={{ components: { Form: { itemMarginBottom: 16 } } }}>
          <Form
            form={form}
            layout="vertical"
            disabled={submitting}
            scrollToFirstError
            initialValues={{
              allocate_static_ip: true,
              open_all_ports: false,
              enable_ssh_password_auth: false,
              count: 1,
              start_index: 1,
            }}
            onValuesChange={() => { batchKey.current = undefined }}
            onFinish={async (values) => {
              if (submittingRef.current) return
              submittingRef.current = true
              setSubmitting(true)
              setUnknownResult(false)
              try {
                const { password_confirm: _confirm, count, start_index, tags, ...payload } = values
                payload.tags = serializeInstanceTags(tags)
                if (selectedPlatform) payload.platform = selectedPlatform
                // 未填写时不要传 password 字段，让后端走默认行为
                if (!payload.password) delete payload.password
                const totalCount = Number(count) || 1
                if (totalCount > 1) {
                  batchKey.current ??= generateRequestId()
                  const res = await api.post<BatchCreateResult>(
                    '/instances/batch-jobs',
                    { ...payload, count: totalCount, start_index: Number(start_index) || 1 },
                    { headers: { 'Idempotency-Key': batchKey.current } },
                  )
                  if (mounted.current) showJob(res.data)
                } else {
                  const res = await api.post('/instances', payload, { timeout: 300000 })
                  if (mounted.current) {
                    message.success(res.data.message || '创建请求已提交')
                    navigate('/instances')
                  }
                }
              } catch (err) {
                if (isAxiosError(err) && (!err.response || err.response.status >= 500)) {
                  setUnknownResult(true)
                } else {
                  message.error(getErrorMessage(err))
                }
              } finally {
                submittingRef.current = false
                setSubmitting(false)
              }
            }}
          >
            <Row gutter={16}>
              <Col xs={24} sm={12}>
                <Form.Item
                  name="credential_id"
                  label="AWS 凭证"
                  rules={[{ required: true, message: '请选择凭证' }]}
                >
                  <Select
                    loading={loadingCreds}
                    disabled={submitting || loadingCreds}
                    placeholder="选择凭证"
                    options={creds.map((c) => ({
                      value: c.id,
                      label: `${c.account_label || '凭证'} #${c.id}${c.is_default ? '（默认）' : ''} · ${c.access_key_masked}`,
                    }))}
                    onChange={(v) => void loadRegions(v)}
                  />
                </Form.Item>
              </Col>
              <Col xs={24} sm={12}>
                <Form.Item name="region" label="地区" rules={[{ required: true, message: '请选择地区' }]}>
                  <Select
                    showSearch
                    optionFilterProp="label"
                    loading={loadingRegions}
                    disabled={submitting || !credentialId || loadingRegions}
                    placeholder={credentialId ? '选择地区' : '请先选择凭证'}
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
              </Col>
              <Col xs={24} sm={12}>
                <Form.Item name="blueprint_id" label="系统镜像" rules={[{ required: true, message: '请选择镜像' }]}>
                  <Select
                    showSearch
                    loading={loadingMeta}
                    disabled={submitting || !regionVal || loadingMeta}
                    optionFilterProp="label"
                    placeholder={regionVal ? '选择镜像' : '请先选择地区'}
                    options={blueprints.map((b) => ({
                      value: b.blueprint_id,
                      label: blueprintLabel(b),
                    }))}
                  />
                </Form.Item>
              </Col>
              <Col xs={24} sm={12}>
                <Form.Item name="bundle_id" label="套餐" rules={[{ required: true, message: '请选择套餐' }]}>
                  <Select
                    showSearch
                    loading={loadingMeta}
                    disabled={submitting || !regionVal || loadingMeta}
                    optionFilterProp="label"
                    placeholder={regionVal ? '选择套餐' : '请先选择地区'}
                    options={availableBundles.map((b) => ({
                      value: b.bundle_id,
                      label: `${b.name} · $${b.price ?? '?'}/月 · ${b.cpu_count ?? '?'} vCPU · ${
                        b.ram_size_in_gb ?? '?'
                      } GB · 流量 ${b.transfer_per_month_in_gb ?? '?'} GB`,
                    }))}
                  />
                </Form.Item>
              </Col>
            </Row>

            <Row gutter={16}>
              <Col xs={24} sm={countVal > 1 ? 12 : 18}>
                <Form.Item
                  name="instance_name"
                  label={countVal > 1 ? '实例名称前缀' : '实例名称'}
                  dependencies={['count', 'start_index']}
                  extra={
                    countVal > 1 && (
                      <span style={{ overflowWrap: 'anywhere' }}>
                        {`${nameVal}-${startIndexVal} ～ ${nameVal}-${startIndexVal + countVal - 1}`}
                      </span>
                    )
                  }
                  rules={[
                    { required: true, message: '请输入名称' },
                    {
                      pattern: /^[a-zA-Z0-9][a-zA-Z0-9-]*$/,
                      message: '仅支持字母、数字和连字符，首字符须为字母或数字',
                    },
                    { min: 2, max: 64, message: '名称须为 2–64 个字符' },
                    ({ getFieldValue }) => ({
                      validator: async (_, value?: string) => {
                        const count = getFieldValue('count')
                        if (!value || count <= 1) return
                        const lastIndex = (getFieldValue('start_index') ?? 1) + count - 1
                        if (`${value}-${lastIndex}`.length > 64) throw new Error('含编号的名称最多 64 个字符')
                      },
                    }),
                  ]}
                >
                  <Input placeholder="my-instance" />
                </Form.Item>
              </Col>
              <Col xs={12} sm={6}>
                <Form.Item
                  name="count"
                  label="开通数量"
                  extra={
                    maxByQuota == null
                      ? '单次上限 500 台'
                      : maxByQuota === 0 ? '该套餐配额不足' : `最多 ${effectiveMaxCount} 台`
                  }
                  rules={[
                    { required: true, message: '请输入数量' },
                    {
                      validator: async (_, val) => {
                        const n = Number(val)
                        if (!Number.isInteger(n) || n < 1 || n > 500) {
                          throw new Error('数量须为 1–500 的整数')
                        }
                        if (maxByQuota != null && n > maxByQuota) {
                          throw new Error(`超出 vCPU 配额，最多 ${maxByQuota} 台`)
                        }
                      },
                    },
                  ]}
                >
                  <InputNumber min={1} max={effectiveMaxCount} precision={0} style={{ width: '100%' }} />
                </Form.Item>
              </Col>
              {countVal > 1 && (
                <Col xs={12} sm={6}>
                  <Form.Item
                    name="start_index"
                    label="起始编号"
                    rules={[
                      { required: true, message: '请输入起始编号' },
                      { type: 'integer', min: 1, max: 9999, message: '编号须为 1–9999 的整数' },
                    ]}
                  >
                    <InputNumber min={1} max={9999} precision={0} style={{ width: '100%' }} />
                  </Form.Item>
                </Col>
              )}
            </Row>

            <Form.Item
              label="AWS 标签"
              extra={countVal > 1 ? '本批实例共用标签。' : undefined}
            >
              <InstanceTagFields />
            </Form.Item>

            <Row gutter={16}>
              <Col xs={24} sm={12}>
                <Form.Item
                  name="password"
                  label="自定义密码"
                  extra={
                    isWindows
                      ? '首次启动时设置 Administrator 密码。'
                      : '首次启动时设置 root 和默认用户密码。'
                  }
                  rules={[
                    {
                      validator: async (_, value) => {
                        if (!value) return
                        if (String(value).length < 8 || String(value).length > 64) {
                          throw new Error('密码须为 8–64 个字符')
                        }
                        if (String(value) !== String(value).trim() || /[\x00-\x1f\x7f]/.test(value)) {
                          throw new Error('密码不得含首尾空格或控制字符')
                        }
                        if (isWindows && /["'`]/.test(value)) {
                          throw new Error('Windows 密码不得含引号或反引号')
                        }
                      },
                    },
                  ]}
                >
                  <Input.Password placeholder="留空使用默认登录方式" autoComplete="new-password" />
                </Form.Item>
              </Col>
              <Col xs={24} sm={12}>
                <Form.Item
                  name="password_confirm"
                  label="确认密码"
                  dependencies={['password']}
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
                  <Input.Password autoComplete="new-password" />
                </Form.Item>
              </Col>
            </Row>
            <Row gutter={16}>
              {!isWindows && (
                <Col xs={24} md={8}>
                  <Form.Item name="enable_ssh_password_auth" label="SSH 密码登录（含 root）" valuePropName="checked">
                    <Switch />
                  </Form.Item>
                </Col>
              )}
              <Col xs={24} md={isWindows ? 12 : 8}>
                <Form.Item
                  name="open_all_ports"
                  label="开放全部端口"
                  valuePropName="checked"
                  extra="允许所有来源访问。"
                >
                  <Switch />
                </Form.Item>
              </Col>
              <Col xs={24} md={isWindows ? 12 : 8}>
                <Form.Item name="allocate_static_ip" label="绑定静态 IP" valuePropName="checked">
                  <Switch />
                </Form.Item>
              </Col>
            </Row>

            {allocateStaticIpVal && remainingStaticIps != null && countVal > remainingStaticIps && (
              <Alert
                type="warning"
                showIcon
                style={{ marginBottom: 16 }}
                message={`静态 IP 剩余 ${remainingStaticIps} 个。超出配额的实例将使用动态公网 IP。`}
                action={
                  <Button size="small" type="link" onClick={() => form.setFieldsValue({ allocate_static_ip: false })}>
                    关闭绑定
                  </Button>
                }
              />
            )}
            {unknownResult && (
              <Alert
                type="warning"
                showIcon
                message="开通结果待确认"
                description="AWS 可能已收到请求。重试前请核对实例列表。"
                action={<Link to="/instances">实例列表</Link>}
                style={{ marginBottom: 16 }}
              />
            )}
            <Row justify="end">
              <Button
                type="primary"
                htmlType="submit"
                loading={submitting}
                disabled={loadingMeta || loadingRegions || loadingCreds}
              >
                {countVal > 1 ? `批量开通 ${countVal} 台` : '开通实例'}
              </Button>
            </Row>
          </Form>
        </ConfigProvider>
      </Card>

      <Modal
        title="批量开通记录"
        open={Boolean(batchResult)}
        onCancel={() => {
          setJobId(undefined)
          setRetryPassword(undefined)
        }}
        width={780}
        footer={[
          <Button key="csv" disabled={!batchResult?.items.length} onClick={() => {
            if (!batchResult) return
            const header = ['名称', '地区', '公网 IP', '状态', '静态 IP 名称', '说明']
            const rows = batchResult.items.map((item) => [
              item.name, item.region, item.public_ip, item.status, item.static_ip_name, item.message,
            ])
            const csv = '\uFEFF' + [header, ...rows].map((row) => row.map(csvEscape).join(',')).join('\r\n')
            downloadTextFile(`lightsail-batch-${Date.now()}.csv`, csv, 'text/csv;charset=utf-8')
          }}>
            导出 CSV
          </Button>,
          <Button key="close" onClick={() => { setJobId(undefined); setRetryPassword(undefined) }}>
            关闭
          </Button>,
        ]}
      >
        {jobs.length > 1 && (
          <Select
            aria-label="开通记录"
            value={jobId}
            style={{ width: '100%', marginBottom: 12 }}
            options={jobs.map((job) => ({
              value: job.job_id,
              label: `${job.items[0]?.name || '批量开通'} · ${job.total} 台 · ${job.job_id.slice(0, 6)}`,
            }))}
            onChange={(value) => { setJobId(value); setRetryPassword(undefined) }}
          />
        )}
        {batchResult && (
          <>
            <Alert
              type={batchResult.status === 'running' ? 'info' : batchResult.failed || batchResult.status === 'interrupted' ? 'warning' : 'success'}
              showIcon
              message={`${batchResult.status === 'running' ? '开通中' : batchResult.status === 'interrupted' ? '开通中断' : '开通结束'} · 成功 ${batchResult.succeeded} / 共 ${batchResult.total} 台`}
              description={batchResult.items.some((item) => item.status === 'unknown') ? '待确认项请在实例列表核对。' : undefined}
              style={{ marginBottom: 12 }}
              action={batchResult.status !== 'running' && batchResult.items.some((item) => item.status === 'error') && (
                <Button size="small" loading={retrying} onClick={() => {
                  if (batchResult.needs_password) setRetryPassword('')
                  else void retryJob(batchResult)
                }}>重试失败项</Button>
              )}
            />
            {retryPassword !== undefined && (
              <Row wrap={false} gutter={8} style={{ marginBottom: 12 }}>
                <Col flex="auto">
                  <Input.Password
                    aria-label="重试用实例密码"
                    placeholder="输入失败实例的登录密码"
                    value={retryPassword}
                    onChange={(event) => setRetryPassword(event.target.value)}
                    autoComplete="new-password"
                  />
                </Col>
                <Col>
                  <Button loading={retrying} disabled={retryPassword.length < 8} onClick={() => void retryJob(batchResult, retryPassword)}>
                    确认重试
                  </Button>
                </Col>
              </Row>
            )}
            {(jobsUnavailable && batchResult.status === 'running') && (
              <Alert type="warning" showIcon message="暂时无法更新任务进度" />
            )}
            <Table
              rowKey="name"
              size="small"
              pagination={false}
              dataSource={batchResult.items}
              scroll={{ x: 660, y: 360 }}
              columns={[
                { title: '名称', dataIndex: 'name', width: 160 },
                { title: '地区', dataIndex: 'region', width: 130 },
                { title: '公网 IP', dataIndex: 'public_ip', width: 140, render: (value) => value || '—' },
                {
                  title: '状态',
                  dataIndex: 'status',
                  width: 90,
                  render: (value) => {
                    if (value === 'success') return <Tag color="green">成功</Tag>
                    if (value === 'error') return <Tag color="red">失败</Tag>
                    if (value === 'unknown') return <Tag color="orange">待确认</Tag>
                    return <Tag color="processing">开通中</Tag>
                  },
                },
                { title: '说明', dataIndex: 'message' },
              ]}
            />
          </>
        )}
      </Modal>
    </div>
  )
}

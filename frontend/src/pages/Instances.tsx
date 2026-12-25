import {
  Alert,
  Button,
  Dropdown,
  Form,
  Input,
  InputNumber,
  Popconfirm,
  Space,
  Table,
  Tag,
  Typography,
  message,
  Modal,
  Card,
  Select,
  Switch,
} from 'antd'
import { useEffect, useState } from 'react'
import type { Key } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import api, { CredentialItem, CredentialOut, Instance, getErrorMessage } from '../api/client'
import { useAuth } from '../auth/AuthContext'

function instanceRowKey(r: Instance): string {
  return `${r.credential_id}/${r.region}/${r.name}`
}

function csvEscape(v: unknown): string {
  const s = v == null ? '' : String(v)
  if (/[",\r\n]/.test(s)) return `"${s.replace(/"/g, '""')}"`
  return s
}

function downloadBlob(filename: string, content: string, mime: string) {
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

const stateColor: Record<string, string> = {
  running: 'green',
  stopped: 'default',
  pending: 'processing',
  stopping: 'orange',
  starting: 'processing',
}

interface BatchActionResultItem {
  credential_id?: number | null
  region: string
  name: string
  status: string
  message: string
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
  'enable-ssh-password': '批量开启 SSH 密码登录',
  delete: '批量删除',
}

export default function InstancesPage() {
  const { user } = useAuth()
  const navigate = useNavigate()
  const [data, setData] = useState<Instance[]>([])
  const [creds, setCreds] = useState<CredentialItem[]>([])
  const [filterCred, setFilterCred] = useState<number | 'all'>('all')
  const [loading, setLoading] = useState(false)
  const [exporting, setExporting] = useState(false)
  const [batchActing, setBatchActing] = useState(false)
  const [batchResult, setBatchResult] = useState<BatchActionResponse | null>(null)
  const [batchPwdModal, setBatchPwdModal] = useState(false)
  const [batchPwdValue, setBatchPwdValue] = useState('')
  const [sshPwdModal, setSshPwdModal] = useState(false)
  const [sshPwdValue, setSshPwdValue] = useState('')
  const [acting, setActing] = useState<string | null>(null)
  const [selectedKeys, setSelectedKeys] = useState<Key[]>([])
  const [limitModal, setLimitModal] = useState<Instance | null>(null)
  const [limitForm] = Form.useForm()

  const selectedInstances = (): Instance[] => {
    if (selectedKeys.length === 0) return []
    const keySet = new Set(selectedKeys.map(String))
    return data.filter((r) => keySet.has(instanceRowKey(r)))
  }

  const runBatchAction = (action: 'start' | 'stop' | 'reboot' | 'change-ip' | 'delete') => {
    const rows = selectedInstances()
    if (!rows.length) {
      message.warning('请先勾选要操作的实例')
      return
    }
    const label = batchActionLabels[action] || action
    const contentMap: Record<string, string> = {
      start: `确认对选中的 ${rows.length} 台实例执行开机？`,
      stop: `确认对选中的 ${rows.length} 台实例执行关机？`,
      reboot: `确认对选中的 ${rows.length} 台实例执行重启？`,
      'change-ip': `确认对选中的 ${rows.length} 台实例依次更换公网 IP？`,
      delete: `确认删除选中的 ${rows.length} 台实例并释放关联静态 IP？此操作不可恢复！`,
    }
    Modal.confirm({
      title: label,
      content: contentMap[action],
      okText: '确认执行',
      cancelText: '取消',
      okButtonProps: action === 'delete' ? { danger: true } : undefined,
      onOk: async () => {
        setBatchActing(true)
        try {
          const res = await api.post<BatchActionResponse>(
            '/instances/batch-action',
            {
              action,
              targets: rows.map((r) => ({
                credential_id: r.credential_id || undefined,
                region: r.region,
                name: r.name,
              })),
            },
            { timeout: 600000 },
          )
          const r = res.data
          if (r.failed === 0) {
            message.success(`${label}完成：成功 ${r.succeeded}/${r.total} 台`)
          } else {
            message.warning(`${label}完成：成功 ${r.succeeded} 台，失败 ${r.failed} 台`)
          }
          if (action === 'change-ip' || r.failed > 0) {
            setBatchResult(r)
          }
          if (action === 'delete') {
            setSelectedKeys([])
          }
          setTimeout(() => void load(), 1500)
        } catch (err) {
          message.error(getErrorMessage(err, `${label}失败`))
        } finally {
          setBatchActing(false)
        }
      },
    })
  }

  const targetInstances = (): Instance[] => {
    if (selectedKeys.length === 0) return data
    const keySet = new Set(selectedKeys.map(String))
    return data.filter((r) => keySet.has(instanceRowKey(r)))
  }

  const handleExport = async (mode: 'zip' | 'csv' | 'txt' | 'json' | 'copy-ips') => {
    const rows = targetInstances()
    if (!rows.length) {
      message.warning('当前没有可导出的实例')
      return
    }
    const stamp = new Date().toISOString().replace(/[:T]/g, '-').slice(0, 19)
    if (mode === 'zip' || mode === 'json') {
      setExporting(true)
      try {
        const res = await api.post(
          '/instances/export/bundle',
          { instances: rows, format: mode },
          { responseType: 'blob', timeout: 120000 },
        )
        const blob = new Blob([res.data], {
          type: mode === 'zip' ? 'application/zip' : 'application/json;charset=utf-8',
        })
        const url = URL.createObjectURL(blob)
        const a = document.createElement('a')
        a.href = url
        a.download = `lightsail-servers-${stamp}.${mode}`
        document.body.appendChild(a)
        a.click()
        document.body.removeChild(a)
        URL.revokeObjectURL(url)
        message.success(
          mode === 'zip'
            ? `已导出 ${rows.length} 台服务器完整包（含密码与 .pem 私钥）`
            : `已导出 ${rows.length} 台服务器 JSON（含密码与私钥）`,
        )
      } catch (err) {
        message.error(getErrorMessage(err, '导出失败'))
      } finally {
        setExporting(false)
      }
      return
    }
    if (mode === 'copy-ips') {
      const ips = rows.map((r) => r.public_ip).filter(Boolean) as string[]
      if (!ips.length) {
        message.warning('所选实例暂无公网 IP')
        return
      }
      try {
        await navigator.clipboard.writeText(ips.join('\n'))
        message.success(`已复制 ${ips.length} 个公网 IP`)
      } catch {
        downloadBlob(`lightsail-ips-${stamp}.txt`, ips.join('\n'), 'text/plain;charset=utf-8')
        message.success(`已下载 ${ips.length} 个公网 IP`)
      }
      return
    }
    if (mode === 'txt') {
      const lines = rows.map((r) =>
        [
          r.name,
          r.account_label || (r.credential_id ? `#${r.credential_id}` : '-'),
          r.region,
          r.public_ip || '-',
          r.username || '-',
          r.password || '-',
          r.ssh_key_name || '-',
          r.state,
          r.bundle_id || '-',
          r.note || '',
        ].join(' | '),
      )
      downloadBlob(`lightsail-instances-${stamp}.txt`, lines.join('\n'), 'text/plain;charset=utf-8')
      message.success(`已导出 ${rows.length} 台实例 (TXT)`)
      return
    }
    const header = [
      '名称',
      '分组',
      '地区',
      '公网IP',
      'SSH端口',
      'SSH用户',
      'SSH密码',
      '可用区',
      '状态',
      '是否静态IP',
      '私网IP',
      '密钥名称',
      '系统镜像',
      '套餐',
      '当月流量(GB)',
      '月流量限额(GB)',
      '超限关机',
      '备注',
      '创建时间',
    ]
    const csvRows = rows.map((r) => [
      r.name,
      r.account_label || (r.credential_id ? `#${r.credential_id}` : ''),
      r.region,
      r.public_ip || '',
      22,
      r.username || 'root',
      r.password || '',
      r.availability_zone || '',
      r.state,
      r.is_static_ip ? '是' : '否',
      r.private_ip || '',
      r.ssh_key_name || '',
      r.blueprint_name || r.blueprint_id || '',
      r.bundle_id || '',
      r.traffic ? r.traffic.total_gb : '',
      r.monthly_limit_gb ?? '',
      r.auto_stop_on_limit ? '开' : '关',
      r.note || '',
      r.created_at || '',
    ])
    const csv = '\uFEFF' + [header, ...csvRows].map((row) => row.map(csvEscape).join(',')).join('\r\n')
    downloadBlob(`lightsail-instances-${stamp}.csv`, csv, 'text/csv;charset=utf-8')
    message.success(`已导出 ${rows.length} 台实例 (CSV)`)
  }

  const loadCreds = async () => {
    try {
      const res = await api.get<CredentialOut>('/credentials')
      setCreds(res.data.items || [])
    } catch {
      /* ignore */
    }
  }

  const load = async () => {
    setLoading(true)
    try {
      const params =
        filterCred === 'all' ? {} : { credential_id: filterCred }
      const res = await api.get<Instance[]>('/instances', { params })
      setData(res.data)
    } catch (err) {
      message.error(getErrorMessage(err))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    if (user?.has_credentials) {
      void loadCreds()
      void load()
    }
  }, [user?.has_credentials, filterCred])

  const runAction = async (inst: Instance, action: string) => {
    const key = `${inst.credential_id}/${inst.region}/${inst.name}:${action}`
    setActing(key)
    try {
      const q = { credential_id: inst.credential_id || undefined }
      if (action === 'delete') {
        const res = await api.delete(`/instances/${inst.region}/${inst.name}`, { params: q })
        message.success(res.data.message || '已删除')
      } else if (action === 'change-ip') {
        const res = await api.post(`/instances/${inst.region}/${inst.name}/change-ip`, null, {
          params: q,
        })
        message.success(
          `换 IP 成功：${res.data.old_ip || '-'} → ${res.data.new_ip || res.data.static_ip_name}`,
        )
      } else {
        const res = await api.post(`/instances/${inst.region}/${inst.name}/${action}`, null, {
          params: q,
        })
        message.success(res.data.message || '操作已提交')
      }
      setTimeout(() => void load(), 1500)
    } catch (err) {
      message.error(getErrorMessage(err))
    } finally {
      setActing(null)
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
    <Space direction="vertical" size="large" style={{ width: '100%' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', flexWrap: 'wrap', gap: 12 }}>
        <Typography.Title level={3} style={{ margin: 0 }}>
          实例列表
        </Typography.Title>
        <Space wrap>
          <Select
            style={{ minWidth: 200 }}
            value={filterCred}
            onChange={setFilterCred}
            options={[
              { value: 'all', label: '全部凭证' },
              ...creds.map((c) => ({
                value: c.id,
                label: `${c.account_label || '凭证'} #${c.id}${c.is_default ? ' (默认)' : ''}`,
              })),
            ]}
          />
          <Button type="primary" onClick={() => navigate('/create')}>
            开通实例
          </Button>
          <Dropdown
            menu={{
              items: [
                { key: 'start', label: '批量开机' },
                { key: 'stop', label: '批量关机' },
                { key: 'reboot', label: '批量重启' },
                { key: 'change-ip', label: '批量换 IP' },
                { key: 'enable-ssh-password', label: '开启 SSH 密码登录' },
                { key: 'set-password', label: '批量补录密码（仅导出用）' },
                { type: 'divider' },
                { key: 'delete', label: '批量删除', danger: true },
              ],
              onClick: ({ key }) => {
                if (key === 'enable-ssh-password') {
                  setSshPwdValue('')
                  setSshPwdModal(true)
                  return
                }
                if (key === 'set-password') {
                  setBatchPwdValue('')
                  setBatchPwdModal(true)
                  return
                }
                runBatchAction(key as 'start' | 'stop' | 'reboot' | 'change-ip' | 'delete')
              },
            }}
          >
            <Button disabled={selectedKeys.length === 0} loading={batchActing}>
              {selectedKeys.length > 0 ? `批量操作 (${selectedKeys.length})` : '批量操作'}
            </Button>
          </Dropdown>
          <Dropdown
            menu={{
              items: [
                { key: 'zip', label: '导出完整包 ZIP（含密码 + .pem 私钥）' },
                { key: 'json', label: '导出 JSON（含密码 + 私钥文本）' },
                { key: 'csv', label: '导出 CSV（含用户名/密码/密钥名）' },
                { key: 'txt', label: '导出 TXT（每行一台，含用户名/密码）' },
                { type: 'divider' },
                { key: 'copy-ips', label: '复制公网 IP 列表' },
              ],
              onClick: ({ key }) =>
                void handleExport(key as 'zip' | 'csv' | 'txt' | 'json' | 'copy-ips'),
            }}
          >
            <Button disabled={data.length === 0} loading={exporting}>
              {selectedKeys.length > 0 ? `批量导出 (${selectedKeys.length})` : '批量导出'}
            </Button>
          </Dropdown>
          <Button onClick={() => void load()} loading={loading}>
            刷新
          </Button>
        </Space>
      </div>

      <Card>
        <Table
          rowKey={instanceRowKey}
          rowSelection={{
            selectedRowKeys: selectedKeys,
            onChange: setSelectedKeys,
          }}
          loading={loading}
          dataSource={data}
          pagination={{
            defaultPageSize: 20,
            showSizeChanger: true,
            pageSizeOptions: ['20', '50', '100', '200'],
            showTotal: (total) => `共 ${total} 台`,
          }}
          scroll={{ x: 1200 }}
          columns={[
            {
              title: '名称',
              dataIndex: 'name',
              render: (name: string, row) => (
                <Link to={`/instances/${row.region}/${name}?credential_id=${row.credential_id || ''}`}>
                  {name}
                </Link>
              ),
            },
            {
              title: 'AWS 账号',
              width: 140,
              render: (_, row) => row.account_label || (row.credential_id ? `#${row.credential_id}` : '-'),
            },
            { title: '地区', dataIndex: 'region', width: 140 },
            {
              title: '状态',
              dataIndex: 'state',
              width: 110,
              render: (s: string) => <Tag color={stateColor[s] || 'default'}>{s}</Tag>,
            },
            {
              title: '公网 IP',
              dataIndex: 'public_ip',
              width: 150,
              render: (ip: string, row) => (
                <span>
                  {ip || '-'}
                  {row.is_static_ip ? <Tag style={{ marginLeft: 6 }}>静态</Tag> : null}
                </span>
              ),
            },
            {
              title: '当月流量',
              width: 130,
              render: (_, row) => {
                const t = row.traffic
                if (!t) return '-'
                return (
                  <span style={{ color: t.over_limit ? '#cf1322' : undefined }}>
                    {t.total_gb} GB
                    {t.over_limit ? ' 超限' : ''}
                  </span>
                )
              },
            },
            {
              title: '超限关机',
              width: 90,
              render: (_, row) =>
                row.auto_stop_on_limit ? <Tag color="orange">开</Tag> : <Tag>关</Tag>,
            },
            {
              title: '操作',
              width: 340,
              fixed: 'right',
              render: (_, row) => {
                const busy = (action: string) =>
                  acting === `${row.credential_id}/${row.region}/${row.name}:${action}`
                return (
                  <Space wrap size="small">
                    <Button
                      size="small"
                      disabled={row.state === 'running'}
                      loading={busy('start')}
                      onClick={() => void runAction(row, 'start')}
                    >
                      开机
                    </Button>
                    <Button
                      size="small"
                      disabled={row.state === 'stopped'}
                      loading={busy('stop')}
                      onClick={() => void runAction(row, 'stop')}
                    >
                      关机
                    </Button>
                    <Popconfirm
                      title="确认一键更换静态 IP？"
                      description="将分配新静态 IP，并释放旧静态 IP。"
                      onConfirm={() => void runAction(row, 'change-ip')}
                    >
                      <Button size="small" loading={busy('change-ip')}>
                        换 IP
                      </Button>
                    </Popconfirm>
                    <Button
                      size="small"
                      onClick={() => {
                        setLimitModal(row)
                        limitForm.setFieldsValue({
                          monthly_limit_gb: row.monthly_limit_gb,
                          auto_stop_on_limit: !!row.auto_stop_on_limit,
                          note: row.note,
                          password: row.password || '',
                        })
                      }}
                    >
                      限额
                    </Button>
                    <Popconfirm
                      title="确认删除实例？"
                      description="将删除实例并释放关联静态 IP，不可恢复。"
                      onConfirm={() => void runAction(row, 'delete')}
                    >
                      <Button size="small" danger loading={busy('delete')}>
                        删除
                      </Button>
                    </Popconfirm>
                  </Space>
                )
              },
            },
          ]}
        />
      </Card>

      <Modal
        title={limitModal ? `限额与超限策略 - ${limitModal.name}` : '设置'}
        open={!!limitModal}
        onCancel={() => setLimitModal(null)}
        onOk={async () => {
          if (!limitModal) return
          const values = await limitForm.validateFields()
          try {
            await api.patch(
              `/instances/${limitModal.region}/${limitModal.name}/settings`,
              values,
              { params: { credential_id: limitModal.credential_id || undefined } },
            )
            message.success('已保存')
            setLimitModal(null)
            void load()
          } catch (err) {
            message.error(getErrorMessage(err))
          }
        }}
      >
        <Form form={limitForm} layout="vertical">
          <Form.Item
            name="monthly_limit_gb"
            label="月流量限额（GB）"
            tooltip="基于 NetworkIn+Out 估算。清空表示不单独限制。"
          >
            <InputNumber min={0} step={1} style={{ width: '100%' }} placeholder="例如 1024" />
          </Form.Item>
          <Form.Item
            name="auto_stop_on_limit"
            label="超限后自动关机"
            valuePropName="checked"
            extra="默认关闭：仅告警。勾选后，采集任务发现超限且实例运行中时会自动 stop。"
          >
            <Switch checkedChildren="开启" unCheckedChildren="仅告警" />
          </Form.Item>
          <Form.Item name="note" label="备注">
            <Input.TextArea rows={2} />
          </Form.Item>
          <Form.Item
            name="password"
            label="记录的登录密码（导出用）"
            extra="仅加密保存在本面板数据库用于批量导出，不会修改服务器实际密码。"
          >
            <Input.Password placeholder="可选，留空清除记录" autoComplete="new-password" />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title={`开启 SSH 密码登录（已选 ${selectedKeys.length} 台）`}
        open={sshPwdModal}
        onCancel={() => setSshPwdModal(false)}
        confirmLoading={batchActing}
        okText="立即执行"
        onOk={async () => {
          const rows = selectedInstances()
          if (!rows.length) return
          setBatchActing(true)
          try {
            const res = await api.post<BatchActionResponse>(
              '/instances/batch-enable-ssh-password',
              {
                password: sshPwdValue || undefined,
                targets: rows.map((r) => ({
                  credential_id: r.credential_id || undefined,
                  region: r.region,
                  name: r.name,
                })),
              },
              { timeout: 300000 },
            )
            const r = res.data
            if (r.failed === 0) {
              message.success(`已为 ${r.succeeded}/${r.total} 台实例开启 SSH 密码登录`)
            } else {
              message.warning(`完成：成功 ${r.succeeded} 台，失败 ${r.failed} 台`)
            }
            setSshPwdModal(false)
            setBatchResult(r)
            void load()
          } catch (err) {
            message.error(getErrorMessage(err, '执行失败'))
          } finally {
            setBatchActing(false)
          }
        }}
      >
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message="将通过对应区域的 Lightsail 默认私钥 SSH 登录每台机器，写入 00-custom-password-auth.conf 并重启 sshd，使密码认证生效。"
          description="下方密码可选：填写后会同步修改服务器密码并加密落库（便于导出）；留空则仅开启 sshd 密码认证，不改原密码。"
        />
        <Input.Password
          value={sshPwdValue}
          onChange={(e) => setSshPwdValue(e.target.value)}
          placeholder="可选：输入要统一设置的新 SSH 密码（8-64位）"
          autoComplete="new-password"
        />
      </Modal>

      <Modal
        title={`批量补录密码（已选 ${selectedKeys.length} 台）`}
        open={batchPwdModal}
        onCancel={() => setBatchPwdModal(false)}
        confirmLoading={batchActing}
        onOk={async () => {
          const rows = selectedInstances()
          if (!rows.length) return
          setBatchActing(true)
          try {
            const res = await api.post('/instances/batch-password', {
              password: batchPwdValue,
              targets: rows.map((r) => ({
                credential_id: r.credential_id || undefined,
                region: r.region,
                name: r.name,
              })),
            })
            message.success(res.data.message || '已保存密码记录')
            setBatchPwdModal(false)
            void load()
          } catch (err) {
            message.error(getErrorMessage(err, '保存失败'))
          } finally {
            setBatchActing(false)
          }
        }}
      >
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message="仅将密码加密写入本面板数据库以便导出（CSV/TXT/JSON/ZIP），不会修改服务器本身密码。"
        />
        <Input.Password
          value={batchPwdValue}
          onChange={(e) => setBatchPwdValue(e.target.value)}
          placeholder="输入要记录的登录密码（留空则清除）"
          autoComplete="new-password"
        />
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
          rowKey={(r) => `${r.credential_id}/${r.region}/${r.name}`}
          size="small"
          pagination={false}
          scroll={{ y: 360 }}
          dataSource={batchResult?.items || []}
          columns={[
            { title: '名称', dataIndex: 'name', width: 150 },
            { title: '地区', dataIndex: 'region', width: 130 },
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
              render: (v: string) =>
                v === 'success' ? <Tag color="green">成功</Tag> : <Tag color="red">失败</Tag>,
            },
            { title: '说明', dataIndex: 'message' },
          ]}
        />
      </Modal>
    </Space>
  )
}

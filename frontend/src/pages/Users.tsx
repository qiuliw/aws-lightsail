import {
  Button,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Space,
  Switch,
  Table,
  Tag,
  message,
} from 'antd'
import { useEffect, useState } from 'react'
import api, { User, getErrorMessage } from '../api/client'
import { useAuth } from '../auth/AuthContext'
import PageHeading from '../components/PageHeading'

function passwordError(password: string | undefined, admin: boolean): string | undefined {
  const value = password ?? ''
  const measured = admin ? value.trim() : value
  const minimum = admin ? 12 : 6
  if ([...measured].length < minimum) return `密码至少 ${minimum} 个字符`
  if (new TextEncoder().encode(value).length > 72) return '密码最多 72 个 UTF-8 字节'
}

export default function UsersPage() {
  const { user, logout } = useAuth()
  const [users, setUsers] = useState<User[]>([])
  const [loading, setLoading] = useState(false)
  const [open, setOpen] = useState(false)
  const [form] = Form.useForm()

  const load = async () => {
    setLoading(true)
    try {
      const res = await api.get<User[]>('/users')
      setUsers(res.data)
    } catch (err) {
      message.error(getErrorMessage(err))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void load()
  }, [])

  return (
    <div className="page-stack">
      <PageHeading
        title="用户管理"
        actions={
          <Button type="primary" onClick={() => setOpen(true)}>
            新建用户
          </Button>
        }
      />

      <Table
        rowKey="id"
        size="small"
        loading={loading}
        dataSource={users}
        scroll={{ x: 640 }}
        columns={[
          { title: 'ID', dataIndex: 'id', width: 80 },
          { title: '用户名', dataIndex: 'username' },
          {
            title: '角色',
            dataIndex: 'is_admin',
            render: (v: boolean) => (v ? <Tag color="gold">管理员</Tag> : <Tag>用户</Tag>),
          },
          {
            title: '默认月限额 GB',
            dataIndex: 'monthly_limit_gb',
            render: (v) => (v == null ? '-' : v),
          },
          {
            title: 'AWS 凭证',
            render: (_, row) =>
              row.has_credentials ? (
                <Tag color="green">{row.credential_count || 1} 组</Tag>
              ) : (
                <Tag>未绑定</Tag>
              ),
          },
          {
            title: '操作',
            width: 156,
            render: (_, row) => (
              <Space size={6} wrap>
                <Button
                  size="small"
                  onClick={() => {
                    let pwd = ''
                    Modal.confirm({
                      title: `重置密码 - ${row.username}`,
                      content: (
                        <Input.Password
                          placeholder={`新密码（至少 ${row.is_admin ? 12 : 6} 个字符）`}
                          autoComplete="new-password"
                          onChange={(e) => {
                            pwd = e.target.value
                          }}
                        />
                      ),
                      onOk: async () => {
                        const invalid = passwordError(pwd, row.is_admin)
                        if (invalid) {
                          message.error(invalid)
                          throw new Error(invalid)
                        }
                        try {
                          await api.patch(`/users/${row.id}`, { password: pwd })
                          if (row.id === user?.id) {
                            message.success('密码已更新，请重新登录')
                            logout()
                          } else {
                            message.success('已重置密码')
                          }
                        } catch (err) {
                          message.error(getErrorMessage(err))
                          throw err
                        }
                      },
                    })
                  }}
                >
                  重置密码
                </Button>
                <Popconfirm
                  title="确认删除该用户？"
                  onConfirm={async () => {
                    try {
                      await api.delete(`/users/${row.id}`)
                      message.success('已删除')
                      void load()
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

      <Modal
        title="新建用户"
        open={open}
        onCancel={() => setOpen(false)}
        onOk={async () => {
          const values = await form.validateFields()
          try {
            await api.post('/users', values)
            message.success('已创建')
            setOpen(false)
            form.resetFields()
            void load()
          } catch (err) {
            message.error(getErrorMessage(err))
          }
        }}
      >
        <Form form={form} layout="vertical" initialValues={{ is_admin: false }}>
          <Form.Item name="username" label="用户名" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          <Form.Item
            name="password"
            label="密码"
            dependencies={['is_admin']}
            rules={[
              ({ getFieldValue }) => ({
                async validator(_, value) {
                  const invalid = passwordError(value, Boolean(getFieldValue('is_admin')))
                  if (invalid) throw new Error(invalid)
                },
              }),
            ]}
          >
            <Input.Password autoComplete="new-password" />
          </Form.Item>
          <Form.Item name="is_admin" label="管理员" valuePropName="checked">
            <Switch />
          </Form.Item>
          <Form.Item name="monthly_limit_gb" label="默认月流量限额 GB">
            <InputNumber min={0} style={{ width: '100%' }} />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  )
}

import { MinusCircleOutlined, PlusOutlined } from '@ant-design/icons'
import { Button, Flex, Form, Input } from 'antd'
import type { InstanceTag } from '../api/client'

type TagEntry = { key: string; value?: string }

const maxTags = 50
const reservedPrefix = /^aws:/i
const unsupportedTagCharacter = /[^\p{L}\p{N}\p{Zs}+\-=._:\/@]/u

export function serializeInstanceTags(tags: TagEntry[] = []): InstanceTag[] {
  return tags.map(({ key, value }) => ({ key, value: value ?? '' }))
}

export default function InstanceTagFields({ required = false }: { required?: boolean }) {
  return (
    <Form.List
      name="tags"
      rules={[
        {
          validator: async (_, entries?: Partial<TagEntry>[]) => {
            if (required && !entries?.length) throw new Error('请至少添加一个标签')
            if ((entries?.length ?? 0) > maxTags) throw new Error('每台实例最多 50 个标签')
            const keys = (entries ?? []).map((entry) => entry?.key).filter(Boolean)
            if (new Set(keys).size !== keys.length) throw new Error('标签键不能重复')
          },
        },
      ]}
    >
      {(fields, { add, remove }, { errors }) => (
        <>
          {fields.map((field, index) => (
            <Flex key={field.key} align="start" gap={8}>
              <Form.Item
                name={[field.name, 'key']}
                style={{ flex: 1, minWidth: 0, marginBottom: 8 }}
                rules={[
                  { required: true, whitespace: true, message: '请输入标签键' },
                  {
                    validator: async (_, key?: string) => {
                      if (!key) return
                      if ([...key].length > 128) throw new Error('标签键最多 128 个字符')
                      if (reservedPrefix.test(key)) throw new Error('不能以 aws: 开头')
                      if (unsupportedTagCharacter.test(key)) throw new Error('标签键含有不支持的字符')
                    },
                  },
                ]}
              >
                <Input aria-label={`标签 ${index + 1} 的键`} placeholder="键" />
              </Form.Item>
              <Form.Item
                name={[field.name, 'value']}
                style={{ flex: 1, minWidth: 0, marginBottom: 8 }}
                rules={[
                  {
                    validator: async (_, value?: string) => {
                      if (!value) return
                      if ([...value].length > 256) throw new Error('标签值最多 256 个字符')
                      if (reservedPrefix.test(value)) throw new Error('不能以 aws: 开头')
                      if (unsupportedTagCharacter.test(value)) throw new Error('标签值含有不支持的字符')
                    },
                  },
                ]}
              >
                <Input aria-label={`标签 ${index + 1} 的值`} placeholder="值（可空）" />
              </Form.Item>
              <Button
                type="text"
                icon={<MinusCircleOutlined />}
                aria-label={`移除标签 ${index + 1}`}
                onClick={() => remove(field.name)}
              />
            </Flex>
          ))}
          <Button
            type="dashed"
            icon={<PlusOutlined />}
            disabled={fields.length >= maxTags || undefined}
            onClick={() => add()}
          >
            添加标签
          </Button>
          <Form.ErrorList errors={errors} />
        </>
      )}
    </Form.List>
  )
}

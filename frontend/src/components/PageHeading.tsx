import { Typography } from 'antd'
import type { ReactNode } from 'react'

export default function PageHeading({ title, description, actions }: {
  title: string
  description?: ReactNode
  actions?: ReactNode
}) {
  return (
    <header className="page-heading">
      <div className="page-heading-copy">
        <Typography.Title level={3}>{title}</Typography.Title>
        {description}
      </div>
      {actions && <div className="page-heading-actions">{actions}</div>}
    </header>
  )
}

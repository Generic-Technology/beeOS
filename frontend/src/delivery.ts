export const systemTemplates = [
  ['basic_system', '基础系统'],
  ['crm', '客户关系管理（CRM）'],
  ['wms', '仓储管理（WMS）'],
] as const

export const systemProfiles = [
  {
    id: 'factory-ai-system',
    name: 'AI 工厂经营管理系统',
    edition: '经营版',
    requirement: '在基础资料上增加订单跟单与审批、经营驾驶舱、预警、采购建议、客户跟进和新品开发。',
    scope: '支持只读导入 CSV 和 Excel，不直连 ERP。岗位问答默认使用业务规则，AI 服务由管理员配置。',
  },
  {
    id: 'factory-base',
    name: 'AI 工厂经营管理系统',
    edition: '基础版',
    requirement: '管理客户、供应商和产品基础资料，支持为产品指定主供应商。',
    scope: '仅生成客户、供应商和产品三个基础模块，不接入 ERP。之后可用工程编号升级到经营版。',
  },
] as const

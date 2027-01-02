# 构建验收

`verification_box` 的任务类型为 `delivery_verification`。在干净的工程副本上独立构建和验证。

只接收任务图中前序步骤已验收的交接产物，不能由外部调用方直接提交。固定路线 `verification_flow` 的输出包含工程编号、阶段、摘要和验收依据。只有 `ok` 为真才通过本阶段，失败时停止后续交付。

详见[系统交付说明](../../delivery/README.md)。

# BeeOS Makefile
#
# 文档：
#   docs/beebox-design.md            — 概念与契约（按当前实现）
#   docs/beebox-definition-schema.md — beeBox definition 数据形状
#   docs/beebox-beeline-schema.md    — beeline / Operation 数据形状
#   docs/beeos-gtm.md                — 商业定位 / GTM 草稿
#
# 命令：
#   make verify-mermaid  # 校验文档里的 mermaid 块结构合法

.PHONY: help verify-mermaid

help:  ## 显示所有命令
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-20s\033[0m %s\n", $$1, $$2}'

verify-mermaid:  ## 校验设计稿里的 mermaid 块
	@python3 scripts/verify_mermaid.py docs/beebox-design.md
	@python3 scripts/verify_mermaid.py docs/beebox-definition-schema.md
	@python3 scripts/verify_mermaid.py docs/beebox-beeline-schema.md

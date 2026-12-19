# BeeOS Makefile
#
# 文档：
#   docs/beebox-design.md — BeeBox 设计总稿（定义形状、beeline、执行语义；按当前实现）
#
# 命令：
#   make verify-mermaid  # 校验文档里的 mermaid 块结构合法

.PHONY: help verify-mermaid

help:  ## 显示所有命令
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-20s\033[0m %s\n", $$1, $$2}'

verify-mermaid:  ## 校验设计稿里的 mermaid 块
	@python3 scripts/verify_mermaid.py docs/beebox-design.md

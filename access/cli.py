"""BeeOS 命令行客户端。"""

import argparse
import json
import sys

from .client import call
from .contract import ENDPOINTS, AccessError


def main(argv=None):
    parser = argparse.ArgumentParser(description="BeeOS API client")
    parser.add_argument("action", choices=sorted(ENDPOINTS))
    parser.add_argument("--id", default="", help="盒子、任务、子项或履约单编号")
    parser.add_argument("--json", default="{}", help="JSON 参数，- 从标准输入读取")
    parser.add_argument("--idempotency-key")
    args = parser.parse_args(argv)
    try:
        body = json.load(sys.stdin) if args.json == "-" else json.loads(args.json)
        result = call(args.action, args.id, body, args.idempotency_key)
    except (AccessError, ValueError) as exc:
        print(
            json.dumps(
                {"code": getattr(exc, "code", "invalid_request"), "error": str(exc)},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

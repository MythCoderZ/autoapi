"""已知问题知识库管理（N5/N12）：draft → 人工确认 → published。

知识先以 draft 保存（不参与失败匹配），人工确认后 published；此后命中该问题的
失败在 runner 中直接归 known_issue（观察项，不计缺陷），避免重复回退。

用法：
  python known_issues.py --state failure_state.json add \
      --api-id "GET /api/orders/{param}" --category real_bug \
      --description "订单分页越界" [--publish]
  python known_issues.py --state failure_state.json publish KI-xxxxxxxx
  python known_issues.py --state failure_state.json list [--include-draft]
  python known_issues.py --state failure_state.json match --api-id "GET /api/orders/1"
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from engine.failure_tracker import FailureTracker  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="已知问题知识库（N5/N12）")
    parser.add_argument("--state", required=True, help="failure_state.json 路径")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="登记已知问题（默认 draft）")
    p_add.add_argument("--api-id", required=True, help="接口 id 或通配符 pattern")
    p_add.add_argument("--category", default="", help="底层失败分类（如 real_bug）")
    p_add.add_argument("--description", default="")
    p_add.add_argument("--id", dest="issue_id", default=None)
    p_add.add_argument("--publish", action="store_true", help="登记后直接发布")

    p_pub = sub.add_parser("publish", help="人工确认：draft → published")
    p_pub.add_argument("issue_id")

    p_list = sub.add_parser("list", help="检索已知问题（默认仅 published）")
    p_list.add_argument("--include-draft", action="store_true")

    p_match = sub.add_parser("match", help="按接口 id 匹配已发布已知问题")
    p_match.add_argument("--api-id", required=True)

    args = parser.parse_args()
    tracker = FailureTracker(state_path=args.state)

    if args.cmd == "add":
        record = tracker.add_known_issue(
            api_id=args.api_id,
            category=args.category,
            description=args.description,
            status="published" if args.publish else "draft",
            issue_id=args.issue_id,
        )
        tracker.save()
        print(json.dumps(record, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "publish":
        ok = tracker.publish_known_issue(args.issue_id)
        if ok:
            tracker.save()
        print(json.dumps({"published": ok, "id": args.issue_id}, ensure_ascii=False))
        return 0 if ok else 1

    if args.cmd == "list":
        items = tracker.list_known_issues(include_draft=args.include_draft)
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "match":
        hit = tracker.match_known_issue(args.api_id)
        print(json.dumps(hit, ensure_ascii=False, indent=2))
        return 0 if hit else 4

    return 2


if __name__ == "__main__":
    sys.exit(main())

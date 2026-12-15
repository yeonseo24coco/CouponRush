#!/usr/bin/env python3
"""A2A 로그(JSONL)를 제출용 Markdown 대화록으로 바꾼다.

Watcher 로그(서버)와 Fixer 로그(PC)를 함께 넘기면 시간순으로 합친다.

  python scripts/a2a_log_to_md.py logs/a2a.jsonl logs/a2a-watcher.jsonl -o a2a-transcript.md
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.common.a2a_markdown import convert  # noqa: E402

DEFAULT_RUBRIC = Path(__file__).resolve().parent.parent / "docs" / "diagnosis-rubric.json"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("logs", nargs="+", help="a2a.jsonl 파일 (여러 개 가능)")
    parser.add_argument("-o", "--output", default="-", help="출력 파일 (기본: 화면)")
    parser.add_argument("--include-polls", action="store_true", help="반복 폴링 메시지도 모두 포함")
    parser.add_argument("--rubric", default=str(DEFAULT_RUBRIC), help="진단 정확도 채점표(JSON). 없으면 점수를 계산하지 않는다")
    parser.add_argument("--no-summary", action="store_true", help="맨 위의 협업 요약을 넣지 않는다")
    args = parser.parse_args()

    rubric = json.loads(Path(args.rubric).read_text(encoding="utf-8")) if Path(args.rubric).exists() else None
    markdown = convert(args.logs, include_polls=args.include_polls, rubric=rubric, summary=not args.no_summary)
    if args.output == "-":
        sys.stdout.reconfigure(encoding="utf-8")
        print(markdown)
    else:
        Path(args.output).write_text(markdown, encoding="utf-8")
        print(f"wrote {args.output}")


if __name__ == "__main__":
    main()

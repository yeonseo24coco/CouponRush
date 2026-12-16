"""Agent가 쓴 문장 속 UTC 시각은 화면에서 한국 시간으로 보인다."""

import pytest

from app.agent_log import to_kst


@pytest.mark.parametrize("before, after", [
    ("2026-12-15T23:56:31 UTC부터 열림", "12월 16일 08:56:31 (한국 시간)부터 열림"),
    ("2026-12-16 00:06:11 UTC 수집", "12월 16일 09:06:11 (한국 시간) 수집"),
    ("시작 2026-12-16T00:06:11.217+00:00", "시작 12월 16일 09:06:11 (한국 시간)"),
    ("2026-12-16T00:06Z", "12월 16일 09:06 (한국 시간)"),
    ("duplicate_users 1명", "duplicate_users 1명"),
    ("2026-99-99 25:61 UTC", "2026-99-99 25:61 UTC"),
])
def test_to_kst(before, after):
    assert to_kst(before) == after

"""Watcher가 쓰는 문장의 시각은 한국 시간이다."""

import pytest

from agents.watcher.kst import to_kst


@pytest.mark.parametrize("before, after", [
    ("2026-12-15T23:56:31 UTC부터 열림", "12월 16일 08:56:31 (한국 시간)부터 열림"),
    ("2026-12-16 00:06:11 UTC 수집", "12월 16일 09:06:11 (한국 시간) 수집"),
    ("2026-12-16T00:06Z", "12월 16일 09:06 (한국 시간)"),
    ("12월 16일 09:06 (한국 시간)", "12월 16일 09:06 (한국 시간)"),
    ("duplicate_users 1명", "duplicate_users 1명"),
])
def test_to_kst(before, after):
    assert to_kst(before) == after

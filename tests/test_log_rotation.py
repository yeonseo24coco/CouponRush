"""로그 회전: 크기를 넘으면 밀어내고, 백업 개수를 지킨다."""

import json

from agents.common.a2a_log import A2ALog


def test_a2a_log_rotates_and_keeps_limited_backups(tmp_path):
    path = tmp_path / "a2a.jsonl"
    log = A2ALog(path, "watcher", max_bytes=300, backups=2)
    for i in range(40):
        log.record("out", f"message {i}")
    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["a2a.jsonl", "a2a.jsonl.1", "a2a.jsonl.2"]
    assert json.loads(path.read_text(encoding="utf-8").splitlines()[-1])["text"] == "message 39"

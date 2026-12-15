"""Zabbix log.count 정규식 시험. 실제 앱 로그 형식의 줄로 경계값을 확인한다."""

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("zabbix_setup", ROOT / "scripts" / "zabbix_setup.py")
setup = importlib.util.module_from_spec(spec)
sys.modules["zabbix_setup"] = setup
spec.loader.exec_module(setup)


def line(level="INFO", path="/api/events/1/issue", status=201, duration=12.3, message="request", **extra):
    entry = {"time": "2026-12-15T07:00:00+00:00", "level": level, "pid": 10, "message": message,
             "method": "POST", "path": path, "status": status, "duration_ms": duration, **extra}
    return json.dumps(entry, ensure_ascii=False)


def matches(pattern, text):
    return re.search(pattern, text) is not None


@pytest.mark.parametrize(
    "text,expected",
    [
        (line(status=500), True),
        (line(status=503, duration=30000.4), True),
        (line(status=599), True),
        (line(level="ERROR", status=0, message="db pool exhausted", path="/api/events/1/issue"), True),
        ('{"level": "ERROR", "message": "db pool exhausted", "path": "/api/events/1/issue"}', True),
        (line(status=201), False),
        (line(status=409), False),
        (line(status=404), False),
        (line(status=200), False),
        (line(status=201, pid=500) if False else line(status=201).replace('"pid": 10', '"pid": 500'), False),
        (line(status=201, message="error handling is fine"), False),
    ],
)
def test_error_pattern(text, expected):
    assert matches(setup.ERROR_PATTERN, text) is expected


@pytest.mark.parametrize(
    "duration,expected",
    [(12.3, False), (999.99, False), (1000.0, False), (1999.99, False), (2000.0, True), (2000, True), (2823.51, True),
     (9999.9, True), (10000.0, True), (123456.7, True)],
)
def test_slow_pattern_boundaries(duration, expected):
    assert matches(setup.SLOW_PATTERN, line(duration=duration)) is expected


def test_slow_pattern_only_counts_event_requests():
    assert matches(setup.SLOW_PATTERN, line(path="/api/events/1", duration=3000.0))
    assert not matches(setup.SLOW_PATTERN, line(path="/api/admin/stats/1", duration=3000.0)), "stats 조회는 제외"
    assert not matches(setup.SLOW_PATTERN, line(path="/health", duration=3000.0))


def test_slow_pattern_matches_the_real_log_line_shape():
    real = ('{"time": "2026-12-15T05:41:20.123456+00:00", "level": "INFO", "pid": 10, "message": "request", '
            '"method": "POST", "path": "/api/events/1/issue", "status": 201, "duration_ms": 3148.86}')
    assert matches(setup.SLOW_PATTERN, real) and not matches(setup.ERROR_PATTERN, real)


def test_keys_are_safe_to_put_in_an_item_key_and_a_trigger_expression():
    for key in (setup.ERROR_LOG_KEY, setup.SLOW_LOG_KEY):
        assert key.startswith('log.count["/var/log/coupon/app.log","') and key.endswith('",,,skip]')
        assert key.count('"') == 4, "따옴표는 파일 경로와 정규식, 두 인자를 감싸는 것만 있다"
        assert "{" not in key and "}" not in key and "\\" not in key
    assert setup.ERROR_LOG_KEY != setup.SLOW_LOG_KEY


def test_the_log_path_matches_the_compose_mount():
    compose = (ROOT / "docker-compose.zabbix.yml").read_text(encoding="utf-8")
    assert "./logs:/var/log/coupon:ro" in compose
    assert setup.APP_LOG_PATH == "/var/log/coupon/app.log"


def test_trigger_and_macro_are_defined():
    source = (ROOT / "scripts" / "zabbix_setup.py").read_text(encoding="utf-8")
    assert "App log error spike" in source and "{$COUPON.LOG_ERR.WARN}" in source

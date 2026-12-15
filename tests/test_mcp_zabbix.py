import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mcp_zabbix"))
import server  # noqa: E402  (mcp_zabbix/server.py)
import zabbix_client  # noqa: E402

NOW = int(time.time())


def item(key, value, clock=NOW, itemid=None, value_type="3", valuemap=None):
    entry = {"itemid": itemid or str(abs(hash(key)) % 10**6), "key_": key, "name": key, "value_type": value_type,
             "units": "", "lastvalue": str(value), "lastclock": str(clock)}
    if valuemap:
        entry["valuemap"] = valuemap
    return entry


def container(name, status="running", restarts=0, exitcode=0, oom=0, health="4", restarting=0, error="", **kw):
    base = f'/{name}'
    return [
        item(f'docker.container_info.state.status["{base}"]', status, value_type="4", **kw),
        item(f'docker.container_info.restart_count["{base}"]', restarts, **kw),
        item(f'docker.container_info.state.exitcode["{base}"]', exitcode, **kw),
        item(f'docker.container_info.state.oomkilled["{base}"]', oom, **kw),
        item(f'docker.container_info.state.health["{base}"]', health, **kw),
        item(f'docker.container_info.state.restarting["{base}"]', restarting, **kw),
        item(f'docker.container_info.state.error["{base}"]', error, value_type="4", **kw),
    ]


class FakeZabbix:
    def __init__(self, items=None, history=None, fail_valuemap=False):
        self.items, self.history, self.fail_valuemap = items or [], history or {}, fail_valuemap
        self.calls = []

    def __call__(self, method, params):
        self.calls.append((method, params))
        if method == "host.get":
            return [{"hostid": "10"}]
        if method == "item.get":
            if self.fail_valuemap and "selectValueMap" in params:
                raise zabbix_client.ZabbixError("Invalid parameter selectValueMap")
            search = (params.get("search") or {}).get("key_")
            flt = (params.get("filter") or {}).get("key_")
            if search:
                return [i for i in self.items if search in i["key_"]]
            keys = flt if isinstance(flt, list) else [flt]
            return [i for i in self.items if i["key_"] in keys]
        if method == "history.get":
            return self.history.get(params["itemids"], [])
        raise AssertionError(method)


@pytest.fixture
def zabbix(monkeypatch):
    def install(**kwargs):
        fake = FakeZabbix(**kwargs)
        monkeypatch.setattr(server, "call", fake)
        return fake

    return install


# ---- get_container_status ---------------------------------------------------------------


def test_container_status_reports_the_values_the_template_collects(zabbix):
    items = [*container("couponrush-app-1", health="4"), *container("couponrush-postgres-1", health="3")]
    zabbix(items=items)
    result = server.get_container_status()
    assert result["total"] == 2 and result["needs_attention"] == 0
    app = next(c for c in result["containers"] if c["service"] == "app")
    assert app == {**app, "container": "couponrush-app-1", "status": "running", "restart_count": 0, "exit_code": 0,
                   "oom_killed": False, "health": "no healthcheck", "restarting": False, "attention": []}
    assert next(c for c in result["containers"] if c["service"] == "postgres")["health"] == "healthy"


def test_container_status_flags_crash_loops_and_oom_first(zabbix):
    items = [
        *container("couponrush-postgres-1", health="3"),
        *container("couponrush-app-1", status="restarting", restarts=7, exitcode=1, oom=1, restarting=1, health="4"),
    ]
    zabbix(items=items)
    result = server.get_container_status()
    assert result["needs_attention"] == 1 and result["containers"][0]["service"] == "app", "문제 있는 컨테이너가 먼저"
    attention = result["containers"][0]["attention"]
    assert "status=restarting" in attention and "restarting" in attention and "restarted 7 times" in attention
    assert "oom killed" in attention and "exit code 1" in attention


def test_container_status_service_filter_and_validation(zabbix):
    zabbix(items=[*container("couponrush-app-1"), *container("couponrush-zabbix-zabbix-server-1")])
    only_server = server.get_container_status("zabbix-server")
    assert [c["service"] for c in only_server["containers"]] == ["zabbix-server"]
    assert server.get_container_status("nope")["total"] == 0
    for bad in ["../etc", "app;rm", "A" * 60, "app/1", "$(id)"]:
        with pytest.raises(ValueError):
            server.get_container_status(bad)


def test_health_labels_come_from_the_template_value_map_when_available(zabbix):
    valuemap = {"name": "Docker container health", "mappings": [
        {"value": "1", "newvalue": "starting"}, {"value": "2", "newvalue": "unhealthy"},
        {"value": "3", "newvalue": "healthy"}, {"value": "4", "newvalue": "none"}]}
    items = [item('docker.container_info.state.status["/couponrush-app-1"]', "running", value_type="4"),
             item('docker.container_info.state.health["/couponrush-app-1"]', "2", valuemap=valuemap)]
    zabbix(items=items)
    app = server.get_container_status("app")["containers"][0]
    assert app["health"] == "unhealthy" and "health=unhealthy" in app["attention"]


def test_unknown_health_numbers_are_not_guessed(zabbix):
    zabbix(items=[item('docker.container_info.state.health["/couponrush-app-1"]', "9")])
    assert server.get_container_status("app")["containers"][0]["health"] == "unknown(9)"


def test_container_status_survives_a_zabbix_without_value_map_support(zabbix):
    fake = zabbix(items=container("couponrush-postgres-1", health="3"), fail_valuemap=True)
    assert server.get_container_status("postgres")["containers"][0]["health"] == "healthy"
    assert any("selectValueMap" in params for _, params in fake.calls)


def test_container_status_ignores_items_never_collected(zabbix):
    zabbix(items=[item('docker.container_info.state.status["/couponrush-app-1"]', "", clock=0, value_type="4")])
    assert server.get_container_status("app")["containers"][0]["status"] is None


# ---- 로그 건수 ----------------------------------------------------------------------------


def log_items():
    import importlib.util

    spec = importlib.util.spec_from_file_location("zabbix_setup_for_test", ROOT / "scripts" / "zabbix_setup.py")
    setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(setup)
    return setup


def test_coupon_stats_include_the_five_minute_log_counts(zabbix):
    setup = log_items()
    error_item = item(setup.ERROR_LOG_KEY, 0, itemid="111")
    slow_item = item(setup.SLOW_LOG_KEY, 0, itemid="222")
    history = {"111": [{"clock": str(NOW), "value": "3"}, {"clock": str(NOW - 60), "value": "4"}],
               "222": [{"clock": str(NOW), "value": "20"}]}
    zabbix(items=[error_item, slow_item, item("coupon.issued_count", 848)], history=history)
    assert server.get_coupon_stats()["log_counts"] == {"window_minutes": 5, "errors": 7, "slow_requests": 20}


def test_log_counts_are_none_when_the_items_do_not_exist_yet(zabbix):
    zabbix(items=[item("coupon.issued_count", 1)])
    assert server.get_coupon_stats()["log_counts"] == {"window_minutes": 5, "errors": None, "slow_requests": None}


def test_the_server_markers_match_the_setup_script_keys():
    setup = log_items()
    assert server.ERROR_LOG_MARK in setup.ERROR_LOG_KEY and server.ERROR_LOG_MARK not in setup.SLOW_LOG_KEY
    assert server.SLOW_LOG_MARK in setup.SLOW_LOG_KEY and server.SLOW_LOG_MARK not in setup.ERROR_LOG_KEY


def test_zabbix_client_stays_read_only():
    assert zabbix_client.ALLOWED_METHODS == frozenset({"host.get", "item.get", "history.get", "problem.get"})
    with pytest.raises(zabbix_client.ZabbixError, match="not allowed"):
        zabbix_client.call("host.update", {})

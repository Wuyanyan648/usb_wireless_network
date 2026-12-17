from __future__ import annotations

from usbnic_host.boot import detect_home_gateway
from usbnic_host.config import Config
from usbnic_host.monitor.clash import normalize_body
from usbnic_host.monitor.proxy import router_targets, tproxy_ruleset
from usbnic_host.net.modes import MODE_PROXY, detect_mode, mode_info


def _iface(name: str, connection: str = "") -> dict:
    return {"name": name, "connection": connection}


def test_detect_mode() -> None:
    config = Config()
    assert detect_mode(config, [_iface("enx", "usbnic-gateway")]) == "gateway"
    assert detect_mode(config, [_iface("wlx", "usbnic-hotspot")]) == "hotspot"
    assert detect_mode(config, [_iface("enp49s0", "usbnic-uplink")]) == "client"
    assert detect_mode(config, [_iface("enx", "usbnic-wired-uplink")]) == "wired"
    assert detect_mode(config, []) == "client"
    assert detect_mode(config, [_iface("enx", "usbnic-router-lan")]) == "router"
    assert detect_mode(config, [_iface("wlp", "usbnic-router-5g")]) == "router"


def test_mode_info_marks_active() -> None:
    config = Config()
    info = mode_info(config, [_iface("wlx", "usbnic-hotspot")])
    assert info["current"] == "hotspot"
    active = [item for item in info["items"] if item["active"]]
    assert len(active) == 1
    assert active[0]["key"] == "hotspot"


def test_mode_info_includes_wired_mode() -> None:
    info = mode_info(Config(), [])
    wired = next(item for item in info["items"] if item["key"] == "wired")
    assert wired["proxy"] is False
    assert wired["label"] == "USB 有线上网"


def test_tproxy_ruleset_only_hijacks_lan_forwarding() -> None:
    config = Config(
        gateway_iface="enx-test",
        lan_cidr="10.10.10.0/24",
        clash_tproxy_port=7896,
    )
    ruleset = tproxy_ruleset(config)
    assert 'iifname != { "enx-test" } return' in ruleset
    assert "ip saddr != @lan_nets return" in ruleset
    assert "10.10.10.0/24" in ruleset
    assert "tproxy to :7896" in ruleset
    # counter 用于判断规则是否真的命中，而不是只看表存在
    assert "counter accept" in ruleset
    # 私网/上游不能进代理，避免设备互访被劫持
    assert "192.168.0.0/16" in ruleset
    # fake-IP 必须被 TPROXY 送回 Clash，不能排除 198.18/16
    assert "198.18.0.0/16" not in ruleset


def test_tproxy_ruleset_excludes_direct_devices() -> None:
    config = Config(
        gateway_iface="enx-test",
        lan_cidr="10.10.10.0/24",
        clash_tproxy_port=7896,
        tproxy_exclude_ips=["10.10.10.110"],
    )
    ruleset = tproxy_ruleset(config)
    # 排除规则必须排在 tproxy 之前，才能保证直连设备不被劫持
    assert ruleset.index("ip saddr { 10.10.10.110 } return") < ruleset.index(
        "tproxy to :7896"
    )
    # 先计数再 tproxy，用于区分"匹配到"和"被接住"
    assert ruleset.index("meta l4proto { tcp, udp } counter") < ruleset.index(
        "tproxy to :7896"
    )


def test_tproxy_ruleset_counts_only_new_connections() -> None:
    """校验窗口只认新建连接：装表前已建立的长连接不走 TPROXY。"""
    ruleset = tproxy_ruleset(Config(gateway_iface="enx-test"))
    assert "ct state new meta l4proto { tcp, udp } counter" in ruleset


def test_verify_tproxy_ignores_established_traffic(monkeypatch) -> None:
    """只有已建立的长连接在传输时，不能判成黑洞回滚。"""
    from usbnic_host.monitor import proxy

    config = Config(tproxy_verify_seconds=0.05)
    rolled_back: list[bool] = []
    monkeypatch.setattr(proxy, "tproxy_status", lambda: {"new_packets": 0})
    monkeypatch.setattr(proxy, "_downstream_connections", lambda cfg: 0)
    monkeypatch.setattr(
        proxy, "_rollback_tproxy", lambda cfg, prev: rolled_back.append(True)
    )

    verdict = proxy.verify_tproxy(config, prev_tun=False)

    assert verdict["ok"] is True
    assert not rolled_back
    assert "没有新建连接" in verdict["detail"]


def test_verify_tproxy_rolls_back_when_new_flows_blackholed(monkeypatch) -> None:
    """有新建连接命中规则、mihomo 却始终没看到下游连接，才是真黑洞。"""
    from usbnic_host.monitor import proxy

    config = Config(tproxy_verify_seconds=0.05)
    rolled_back: list[bool] = []
    counts = iter([10, 13])  # 窗口前 / 窗口后：新增 3 个新建连接包
    monkeypatch.setattr(proxy, "tproxy_status", lambda: {"new_packets": next(counts)})
    monkeypatch.setattr(proxy, "_downstream_connections", lambda cfg: 0)
    monkeypatch.setattr(
        proxy, "_rollback_tproxy", lambda cfg, prev: rolled_back.append(True)
    )

    verdict = proxy.verify_tproxy(config, prev_tun=False)

    assert verdict["ok"] is False
    assert rolled_back
    assert "已自动撤表回滚" in verdict["detail"]


def test_tproxy_status_separates_new_flow_counter(monkeypatch) -> None:
    """new_packets 只统计带 ct state new 的计数器，不受其它 counter 影响。"""
    import json as _json

    from usbnic_host.monitor import proxy

    body = {
        "nftables": [
            {
                "rule": {
                    "expr": [
                        {"match": {"op": "==", "left": {"ct": {"key": "state"}}, "right": "new"}},
                        {"match": {"op": "in", "left": {"meta": {"key": "l4proto"}}}},
                        {"counter": {"packets": 5, "bytes": 400}},
                    ]
                }
            },
            {
                "rule": {
                    "expr": [
                        {"match": {"op": "in", "left": {"meta": {"key": "l4proto"}}}},
                        {"tproxy": {"port": 7896}},
                        {"counter": {"packets": 99, "bytes": 9999}},
                    ]
                }
            },
        ]
    }
    monkeypatch.setattr(
        proxy, "run", lambda *args, **kwargs: (0, _json.dumps(body), "")
    )
    monkeypatch.setattr(proxy, "src_valid_mark", lambda: "0")

    status = proxy.tproxy_status()

    assert status["new_packets"] == 5
    assert status["packets"] == 99
    assert status["matched"] == 104


def test_tproxy_ruleset_for_hotspot() -> None:
    config = Config(clash_tproxy_port=7896)
    ruleset = tproxy_ruleset(config, "wlx-test", "192.168.50.0/24")
    assert 'iifname != { "wlx-test" } return' in ruleset
    assert "192.168.50.0/24" in ruleset


def test_tproxy_ruleset_covers_router_interfaces() -> None:
    config = Config(
        gateway_iface="enx-test",
        router_lan_cidr="10.10.10.0/24",
        router_5g_iface="wlp-test",
        router_5g_cidr="10.20.0.0/24",
        router_24g_iface="wlx-test",
        router_24g_cidr="10.30.0.0/24",
        router_wired_direct=True,
    )
    # 2.4G AP 默认关闭：不进入 TPROXY 接口/网段集合
    ifaces, cidrs, bypass = router_targets(config)
    assert ifaces == ["enx-test", "wlp-test"]
    assert cidrs == ["10.10.10.0/24", "10.20.0.0/24"]
    assert "10.10.10.0/24" in bypass

    ruleset = tproxy_ruleset(config, ifaces=ifaces, cidrs=cidrs, bypass=bypass)
    assert '"enx-test"' in ruleset and '"wlp-test"' in ruleset
    assert '"wlx-test"' not in ruleset
    assert "ip saddr { 10.10.10.0/24 } return" in ruleset

    # 打开开关后覆盖 2.4G 段
    enabled = Config(
        gateway_iface="enx-test",
        router_lan_cidr="10.10.10.0/24",
        router_5g_iface="wlp-test",
        router_5g_cidr="10.20.0.0/24",
        router_24g_iface="wlx-test",
        router_24g_cidr="10.30.0.0/24",
        router_24g_enabled=True,
    )
    ifaces2, cidrs2, _ = router_targets(enabled)
    assert ifaces2 == ["enx-test", "wlp-test", "wlx-test"]
    assert cidrs2 == ["10.10.10.0/24", "10.20.0.0/24", "10.30.0.0/24"]


def test_hotspot_mode_enables_proxy() -> None:
    assert MODE_PROXY["hotspot"] is True
    assert MODE_PROXY["gateway"] is True
    assert MODE_PROXY["router"] is True
    assert MODE_PROXY["client"] is False
    assert MODE_PROXY["wired"] is False


def test_apply_wired_mode_uses_usb_uplink(monkeypatch) -> None:
    from usbnic_host.net import modes

    config = Config(gateway_iface="enx-test")
    downed: list[str] = []
    proxy_calls: list[tuple[bool, str]] = []

    def step(name: str, ok: bool = True, detail: str = "") -> dict:
        return {"name": name, "ok": ok, "detail": detail}

    monkeypatch.setattr(modes, "_active_connections", lambda: {"WuYanWIFI_5G"})
    monkeypatch.setattr(
        modes, "_autoconnect", lambda name, en: step(f"{name}-autoconnect")
    )
    monkeypatch.setattr(modes, "_down", lambda name: downed.append(name) or step(name))
    monkeypatch.setattr(modes, "teardown_router", lambda cfg: [])
    monkeypatch.setattr(modes, "_cleanup_stale_dnsmasq", lambda iface: None)
    monkeypatch.setattr(
        modes,
        "_ensure_wired_uplink",
        lambda cfg: step(cfg.wired_connection, True, "已启用"),
    )
    monkeypatch.setattr(modes, "invalidate_nm_cache", lambda: None)
    monkeypatch.setattr(
        modes,
        "set_proxy",
        lambda cfg, enable, mode: proxy_calls.append((enable, mode))
        or {"ok": True, "error": ""},
    )

    result = modes.apply_mode(config, "wired")

    assert result["ok"] is True
    assert config.gateway_connection in downed
    assert config.hotspot_connection in downed
    assert any(s["name"] == config.wired_connection for s in result["steps"])
    assert proxy_calls == [(False, "wired")]


def test_set_proxy_disable_ignores_unreachable_clash(monkeypatch) -> None:
    """Clash 未运行（status=0）时关闭代理应视为成功，而不是报错。"""
    from usbnic_host.monitor import proxy

    config = Config()
    monkeypatch.setattr(proxy, "clear_proxy_mark", lambda cfg: None)
    monkeypatch.setattr(proxy, "cleanup_tproxy", lambda *a, **k: None)
    monkeypatch.setattr(proxy, "_ensure_device_stats", lambda cfg: None)
    monkeypatch.setattr(
        proxy,
        "clash_patch",
        lambda cfg, payload: {
            "ok": False,
            "status": 0,
            "error": "Clash 控制口不可用: 9097 未监听，也未找到 verge-mihomo.sock",
        },
    )

    result = proxy.set_proxy(config, False, "wired")

    assert result["ok"] is True
    assert result["error"] == ""


def test_set_proxy_disable_reports_real_clash_error(monkeypatch) -> None:
    from usbnic_host.monitor import proxy

    config = Config()
    monkeypatch.setattr(proxy, "clear_proxy_mark", lambda cfg: None)
    monkeypatch.setattr(proxy, "cleanup_tproxy", lambda *a, **k: None)
    monkeypatch.setattr(proxy, "_ensure_device_stats", lambda cfg: None)
    monkeypatch.setattr(
        proxy,
        "clash_patch",
        lambda cfg, payload: {"ok": False, "status": 500, "error": "HTTP 500"},
    )

    result = proxy.set_proxy(config, False, "wired")

    assert result["ok"] is False
    assert result["error"] == "HTTP 500"


def test_cleanup_treats_unreachable_clash_as_disabled(monkeypatch) -> None:
    from usbnic_host import cleanup

    config = Config()
    cleared: list[bool] = []
    monkeypatch.setattr(cleanup, "proxy_mark", lambda cfg: "tun")
    monkeypatch.setattr(cleanup, "cleanup_tproxy", lambda *a, **k: None)
    monkeypatch.setattr(cleanup.device_stats, "remove", lambda: None)
    monkeypatch.setattr(cleanup, "tproxy_installed", lambda: False)
    monkeypatch.setattr(
        cleanup,
        "clash_patch",
        lambda cfg, payload: {
            "ok": False,
            "status": 0,
            "error": "Clash 控制口不可用",
        },
    )
    monkeypatch.setattr(cleanup, "clear_proxy_mark", lambda cfg: cleared.append(True))

    result = cleanup.cleanup(config, True)

    assert result["rules_clean"] is True
    assert result["proxy_disabled"] is True
    assert result["proxy_error"] == ""
    assert cleared == [True]


def test_ensure_uplink_skips_wireless_candidates(monkeypatch) -> None:
    from usbnic_host.net import modes

    config = Config(uplink_candidates=["wlp-test", "enp-test"])
    up_calls: list[str] = []
    monkeypatch.setattr(modes, "_is_wireless", lambda name: name == "wlp-test")
    monkeypatch.setattr(modes, "_carrier", lambda name: True)
    monkeypatch.setattr(
        modes,
        "_up",
        lambda name: up_calls.append(name) or modes._step(name, True, "已启用"),
    )

    result = modes._ensure_uplink(config)

    assert result["ok"] is True
    assert up_calls == [config.uplink_connection]


def test_ensure_uplink_uses_wifi_fallback_when_only_wireless(monkeypatch) -> None:
    from usbnic_host.net import modes

    config = Config(uplink_candidates=["wlp-test"])
    up_calls: list[str] = []
    monkeypatch.setattr(modes, "_is_wireless", lambda name: True)
    monkeypatch.setattr(modes, "_carrier", lambda name: True)
    monkeypatch.setattr(
        modes,
        "_up",
        lambda name: up_calls.append(name) or modes._step(name, True, "已启用"),
    )

    result = modes._ensure_uplink(config)

    assert result["ok"] is True
    assert "WiFi 兜底" in result["detail"]
    assert up_calls == []


def test_wired_failure_falls_back_to_previous_mode(monkeypatch) -> None:
    from usbnic_host.net import modes

    config = Config(gateway_iface="enx-test")
    proxy_modes: list[str] = []

    def step(name: str, ok: bool = True, detail: str = "") -> dict:
        return {"name": name, "ok": ok, "detail": detail}

    # 切换前是 gateway 模式
    monkeypatch.setattr(modes, "_active_connections", lambda: {"usbnic-gateway"})
    monkeypatch.setattr(
        modes, "_autoconnect", lambda name, en: step(f"{name}-autoconnect")
    )
    monkeypatch.setattr(modes, "_down", lambda name: step(name))
    monkeypatch.setattr(modes, "_up", lambda name: step(name))
    monkeypatch.setattr(modes, "_enable_forward", lambda cfg: step("ip_forward"))
    monkeypatch.setattr(modes, "teardown_router", lambda cfg: [])
    monkeypatch.setattr(modes, "_cleanup_stale_dnsmasq", lambda iface: None)
    monkeypatch.setattr(
        modes,
        "_ensure_wired_uplink",
        lambda cfg: step(cfg.wired_connection, False, "enx-test 未连接（无载波）"),
    )
    monkeypatch.setattr(modes, "invalidate_nm_cache", lambda: None)
    monkeypatch.setattr(modes, "proxy_mark", lambda cfg: "")
    monkeypatch.setattr(
        modes,
        "set_proxy",
        lambda cfg, enable, mode: proxy_modes.append(mode)
        or {"ok": True, "error": ""},
    )

    result = modes.apply_mode(config, "wired")

    assert result["ok"] is False
    assert result["fallback"] == "gateway"
    assert "已回退到 gateway" in result["error"]
    assert "gateway" in proxy_modes
    # 回退到 gateway 会重新拉起 gateway 连接
    assert any(
        s["name"] == config.gateway_connection and s["ok"] for s in result["steps"]
    )


def test_client_mode_releases_wired_uplink(monkeypatch) -> None:
    from usbnic_host.net import modes

    config = Config()
    downed: list[str] = []

    def step(name: str, ok: bool = True, detail: str = "") -> dict:
        return {"name": name, "ok": ok, "detail": detail}

    monkeypatch.setattr(modes, "_active_connections", lambda: {"usbnic-wired-uplink"})
    monkeypatch.setattr(
        modes, "_autoconnect", lambda name, en: step(f"{name}-autoconnect")
    )
    monkeypatch.setattr(modes, "_down", lambda name: downed.append(name) or step(name))
    monkeypatch.setattr(modes, "teardown_router", lambda cfg: [])
    monkeypatch.setattr(
        modes, "_ensure_uplink", lambda cfg: step(cfg.uplink_connection)
    )
    monkeypatch.setattr(modes, "invalidate_nm_cache", lambda: None)
    monkeypatch.setattr(
        modes, "set_proxy", lambda cfg, enable, mode: {"ok": True, "error": ""}
    )

    result = modes.apply_mode(config, "client")

    assert result["ok"] is True
    assert config.wired_connection in downed


def test_ensure_wired_uplink_creates_profile_with_default_route(monkeypatch) -> None:
    from usbnic_host.net import modes

    config = Config(wired_connection="usbnic-wired-uplink", wired_iface="enx-test")
    calls: list[list[str]] = []
    up_calls: list[str] = []

    def fake_run(args, timeout=15.0):
        calls.append(list(args))
        return (0, "", "")

    monkeypatch.setattr(modes, "_carrier", lambda iface: True)
    monkeypatch.setattr(modes, "_connection_exists", lambda name: False)
    monkeypatch.setattr(modes, "run", fake_run)
    monkeypatch.setattr(
        modes,
        "_up",
        lambda name: up_calls.append(name)
        or modes._step(name, True, "已启用"),
    )

    result = modes._ensure_wired_uplink(config)

    assert result["ok"] is True
    assert result["name"] == config.wired_connection
    add = calls[0]
    assert add[:6] == ["nmcli", "connection", "add", "type", "ethernet", "ifname"]
    assert "enx-test" in add and config.wired_connection in add
    modify = calls[1]
    assert modify[:4] == [
        "nmcli",
        "connection",
        "modify",
        config.wired_connection,
    ]
    assert modify[modify.index("ipv4.never-default") + 1] == "no"
    assert modify[modify.index("ipv4.route-metric") + 1] == "50"
    assert modify[modify.index("connection.autoconnect") + 1] == "no"
    assert up_calls == [config.wired_connection]


def test_ensure_wired_uplink_rejects_no_carrier(monkeypatch) -> None:
    from usbnic_host.net import modes

    config = Config(wired_iface="enx-test")
    called: list[tuple] = []
    monkeypatch.setattr(modes, "_carrier", lambda iface: False)
    monkeypatch.setattr(
        modes, "run", lambda *args, **kwargs: called.append(args) or (0, "", "")
    )

    result = modes._ensure_wired_uplink(config)

    assert result["ok"] is False
    assert "无载波" in result["detail"]
    assert not called


def test_detect_home_gateway_matches_wired_topology() -> None:
    config = Config(
        gateway_iface="enx-test",
        uplink_candidates=["enp-test", "wlp-test"],
        home_gateway="192.168.1.1",
    )
    exists = lambda name: name in {"enx-test", "enp-test", "wlp-test"}  # noqa: E731
    carrier = lambda name: name in {"enx-test", "enp-test"}  # noqa: E731
    routes = [{"dev": "enp-test", "gateway": "192.168.1.1", "metric": 10}]

    ok, details = detect_home_gateway(
        config, exists=exists, carrier=carrier, routes_getter=lambda: routes
    )
    assert ok is True
    assert "enx-test" in " ".join(details)


def test_detect_home_gateway_rejects_other_network() -> None:
    config = Config(
        gateway_iface="enx-test",
        uplink_candidates=["enp-test"],
        home_gateway="192.168.1.1",
    )
    exists = lambda name: True  # noqa: E731
    carrier = lambda name: True  # noqa: E731
    routes = [{"dev": "enp-test", "gateway": "10.0.0.1", "metric": 10}]

    ok, _details = detect_home_gateway(
        config, exists=exists, carrier=carrier, routes_getter=lambda: routes
    )
    assert ok is False


def test_detect_home_gateway_requires_downstream_carrier() -> None:
    config = Config(
        gateway_iface="enx-test",
        uplink_candidates=["enp-test"],
        home_gateway="192.168.1.1",
    )
    exists = lambda name: True  # noqa: E731
    carrier = lambda name: name != "enx-test"  # noqa: E731

    ok, _details = detect_home_gateway(
        config,
        exists=exists,
        carrier=carrier,
        routes_getter=lambda: [{"dev": "enp-test", "gateway": "192.168.1.1"}],
    )
    assert ok is False


def test_normalize_clash_start_body() -> None:
    body = {
        "bin_path": "/usr/bin/verge-mihomo",
        "config_dir": "/tmp/clash",
        "config_file": "/tmp/clash/config.yaml",
        "log_file": "/tmp/clash/log",
    }
    assert normalize_body(body) == body
    assert normalize_body({}) == {}
    assert normalize_body({"bin_path": "/usr/bin/verge-mihomo"}) == {}
    assert normalize_body(None) == {}


def test_gateway_failure_falls_back_and_rolls_back_autoconnect(monkeypatch) -> None:
    """gateway 切换中 set_proxy 失败时，必须回退到切换前的模式并回滚 autoconnect。

    否则本机 TUN 半开导致断网卡死，且 autoconnect=yes 残留会让 NM 重启后
    自动再次切入失败的 gateway，反复断网。
    """
    from usbnic_host.net import modes

    config = Config()
    autoconnect_calls: list[tuple[str, bool]] = []

    def step(name: str, ok: bool = True, detail: str = "") -> dict:
        return {"name": name, "ok": ok, "detail": detail}

    # 切换前是 client（只有 uplink 激活）
    monkeypatch.setattr(modes, "_active_connections", lambda: {"usbnic-uplink"})
    monkeypatch.setattr(
        modes,
        "_autoconnect",
        lambda name, en: autoconnect_calls.append((name, en))
        or step(f"{name}-autoconnect"),
    )
    monkeypatch.setattr(modes, "_down", lambda name: step(name))
    monkeypatch.setattr(modes, "_up", lambda name: step(name))
    monkeypatch.setattr(modes, "_enable_forward", lambda cfg: step("ip_forward"))
    monkeypatch.setattr(
        modes, "_ensure_uplink", lambda cfg: step(cfg.uplink_connection)
    )
    monkeypatch.setattr(modes, "teardown_router", lambda cfg: [])
    monkeypatch.setattr(modes, "invalidate_nm_cache", lambda: None)
    monkeypatch.setattr(modes, "proxy_mark", lambda cfg: "")
    monkeypatch.setattr(modes, "_cleanup_stale_dnsmasq", lambda iface: None)

    def fake_set_proxy(cfg, enable, mode):
        # gateway 的代理没起来（TPROXY 端口未监听）；回退到 client 时关闭代理成功
        if mode == "gateway":
            return {"ok": False, "error": "Clash TPROXY 端口未监听"}
        return {"ok": True, "error": ""}

    monkeypatch.setattr(modes, "set_proxy", fake_set_proxy)

    result = modes.apply_mode(config, "gateway")

    assert result["ok"] is False
    assert result["fallback"] == "client"
    # 切换尝试时设过 autoconnect=True，失败后必须回滚为 False
    assert (config.gateway_connection, True) in autoconnect_calls
    assert (config.gateway_connection, False) in autoconnect_calls
    # 回退到 client 会确保上行，恢复默认上网
    assert any(s["name"] == config.uplink_connection for s in result["steps"])
    assert "已回退到 client" in result["error"]


def test_has_net_admin_bit() -> None:
    from usbnic_host.monitor.clash import (
        CAP_NET_ADMIN,
        CAP_NET_BIND_SERVICE,
        has_net_admin,
        has_net_bind_service,
    )

    assert has_net_admin(0) is False
    assert has_net_admin(1 << CAP_NET_ADMIN) is True
    assert has_net_admin((1 << CAP_NET_ADMIN) | 0xFF) is True
    assert has_net_bind_service(1 << CAP_NET_BIND_SERVICE) is True
    # mihomo 只授了 net_admin+net_raw（0x3000）时仍未满足：UDP 回包需要 bind_service
    assert has_net_bind_service(0x3000) is False


def test_set_proxy_auto_grants_caps_without_restarting_core(monkeypatch) -> None:
    """缺文件能力时自动 setcap，但绝不杀/另起内核（内核归 Clash Verge 托管）。"""
    from usbnic_host.monitor import proxy

    config = Config(gateway_iface="enx-test", lan_cidr="10.10.10.0/24")
    monkeypatch.setattr(proxy, "ensure_clash", lambda cfg: {"ok": True, "steps": []})
    monkeypatch.setattr(
        proxy,
        "ensure_core_capabilities",
        lambda: {
            "ok": True,
            "changed": True,
            "missing": ["cap_net_admin"],
            "path": "/usr/bin/verge-mihomo",
        },
    )
    # 文件能力已补，但当前运行中的内核仍是旧权限
    monkeypatch.setattr(proxy, "core_can_tproxy", lambda: False)
    installed: list[bool] = []
    monkeypatch.setattr(
        proxy, "enable_tproxy", lambda *a, **k: installed.append(True) or {"ok": True}
    )

    result = proxy.set_proxy(config, True, "gateway")

    assert result["ok"] is False
    assert "重启" in result["error"] and "Clash Verge" in result["error"]
    assert not installed  # 不装表，也不动内核
    assert any(step["name"] == "core-setcap" for step in result["steps"])


def test_set_proxy_proceeds_when_caps_ready(monkeypatch) -> None:
    """内核能力就绪时正常进入 TPROXY 安装。"""
    from usbnic_host.monitor import proxy

    config = Config(gateway_iface="enx-test", lan_cidr="10.10.10.0/24")
    monkeypatch.setattr(proxy, "ensure_clash", lambda cfg: {"ok": True, "steps": []})
    monkeypatch.setattr(proxy, "ensure_core_capabilities", lambda: {"ok": True, "changed": False, "missing": [], "path": "/usr/bin/verge-mihomo"})
    monkeypatch.setattr(proxy, "core_can_tproxy", lambda: True)
    monkeypatch.setattr(proxy, "enable_tproxy", lambda *a, **k: {"ok": True, "kind": "tproxy"})
    monkeypatch.setattr(proxy, "mark_proxy", lambda cfg, kind: None)
    monkeypatch.setattr(proxy, "host_proxy_pref", lambda cfg: True)
    monkeypatch.setattr(proxy, "_ensure_device_stats", lambda cfg: None)

    result = proxy.set_proxy(config, True, "gateway")

    assert result["ok"] is True


def test_set_proxy_reports_error_when_auto_grant_fails(monkeypatch) -> None:
    """自动授权失败时才报错，并且不继续装表。"""
    from usbnic_host.monitor import proxy

    config = Config(gateway_iface="enx-test", lan_cidr="10.10.10.0/24")
    monkeypatch.setattr(proxy, "ensure_clash", lambda cfg: {"ok": True, "steps": []})
    monkeypatch.setattr(proxy, "core_can_tproxy", lambda: False)
    monkeypatch.setattr(
        proxy,
        "ensure_core_capabilities",
        lambda: {"ok": False, "changed": False, "error": "setcap: not found"},
    )
    installed: list[bool] = []
    monkeypatch.setattr(
        proxy, "enable_tproxy", lambda *a, **k: installed.append(True) or {"ok": True}
    )

    result = proxy.set_proxy(config, True, "gateway")

    assert result["ok"] is False
    assert "自动授予内核能力失败" in result["error"]
    assert not installed


def test_serialized_decorator_prevents_overlap() -> None:
    """装表/撤表/刷新并发时必须串行，避免互相删除对方刚装的表。"""
    import threading
    import time

    from usbnic_host.monitor.proxy import _serialized

    running = 0
    peak = 0
    lock = threading.Lock()

    @_serialized
    def task() -> None:
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.03)
        with lock:
            running -= 1

    threads = [threading.Thread(target=task) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert peak == 1

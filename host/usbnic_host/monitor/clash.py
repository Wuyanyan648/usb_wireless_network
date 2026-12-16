from __future__ import annotations

import glob
import json
import os
import pwd
import shutil
import socket
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..config import Config
from ..exec import run

CONFIG_RELATIVE = ".local/share/io.github.clash-verge-rev.clash-verge-rev"
SOCKET_NAME = "verge-mihomo.sock"
# 新版 Clash Verge 2.5.x 不再监听 TCP 33211 / 9097：
#   - 内核控制口改为 external-controller-unix（verge-mihomo.sock）
#   - root 服务 IPC 改为 /run/clash-verge-service/service.sock
# 这里保留旧 TCP 地址配置，控制口始终优先探测 TCP，再回退 Unix socket。
ENDPOINT_TTL = 5.0
_ENDPOINT_LOCK = threading.Lock()
_ENDPOINT_CACHE: tuple[float, tuple[str, str, str], "ClashEndpoint | None"] | None = None


@dataclass(frozen=True)
class ClashEndpoint:
    """mihomo 控制口：TCP base URL 或 Unix socket 二选一。"""

    base: str = ""
    socket_path: str = ""
    secret: str = ""


def _endpoint_key(config: Config) -> tuple[str, str, str]:
    return (
        str(config.clash_api or ""),
        str(getattr(config, "clash_controller_socket", "") or ""),
        str(config.clash_secret or ""),
    )


def reset_endpoint_cache() -> None:
    """测试或手动重连时清空控制口缓存。"""
    global _ENDPOINT_CACHE
    with _ENDPOINT_LOCK:
        _ENDPOINT_CACHE = None


def _decode_body(raw: bytes) -> Any:
    if not raw:
        return None
    text = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _dechunk(body: bytes) -> bytes:
    chunks: list[bytes] = []
    pos = 0
    while True:
        line_end = body.find(b"\r\n", pos)
        if line_end < 0:
            break
        try:
            size = int(body[pos:line_end].split(b";")[0], 16)
        except ValueError:
            break
        pos = line_end + 2
        if size == 0:
            break
        chunks.append(body[pos : pos + size])
        pos += size + 2
    return b"".join(chunks)


def _parse_http_response(raw: bytes) -> tuple[int, bytes]:
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    if not lines or not lines[0]:
        return 0, b""
    try:
        status = int(lines[0].split()[1])
    except (IndexError, ValueError):
        return 0, b""
    headers: dict[bytes, bytes] = {}
    for line in lines[1:]:
        if b":" not in line:
            continue
        key, _, value = line.partition(b":")
        headers[key.strip().lower()] = value.strip().lower()
    if b"chunked" in headers.get(b"transfer-encoding", b""):
        body = _dechunk(body)
    return status, body


def _unix_request(
    endpoint: ClashEndpoint,
    method: str,
    path: str,
    payload: dict[str, Any] | None,
    headers: dict[str, str],
    timeout: float,
) -> dict[str, Any]:
    """用最简 HTTP/1.1 通过 Unix socket 访问 mihomo 控制口。"""
    body = b""
    request_headers = dict(headers)
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        if not any(key.lower() == "content-type" for key in request_headers):
            request_headers["Content-Type"] = "application/json"
    lines = [
        f"{method} {path} HTTP/1.1",
        "Host: localhost",
        "Accept: application/json",
        "Connection: close",
    ]
    for key, value in request_headers.items():
        lines.append(f"{key}: {value}")
    if payload is not None:
        lines.append(f"Content-Length: {len(body)}")
    request = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(endpoint.socket_path)
        sock.sendall(request)
        chunks: list[bytes] = []
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
    except OSError as exc:
        return {"ok": False, "status": 0, "data": None, "error": str(exc)}
    finally:
        sock.close()

    status, raw = _parse_http_response(b"".join(chunks))
    return {
        "ok": 200 <= status < 300,
        "status": status,
        "data": _decode_body(raw),
        "error": "" if 200 <= status < 300 else (f"HTTP {status}" if status else "空响应"),
    }


def _tcp_request(
    endpoint: ClashEndpoint,
    method: str,
    path: str,
    payload: dict[str, Any] | None,
    headers: dict[str, str],
    timeout: float,
) -> dict[str, Any]:
    request_headers = dict(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        f"{endpoint.base}{path}",
        data=data,
        headers=request_headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return {
                "ok": 200 <= response.status < 300,
                "status": response.status,
                "data": _decode_body(raw),
                "error": "",
            }
    except urllib.error.HTTPError as exc:
        try:
            detail = _decode_body(exc.read())
        except OSError:
            detail = None
        return {
            "ok": False,
            "status": exc.code,
            "data": detail,
            "error": f"HTTP {exc.code}",
        }
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {"ok": False, "status": 0, "data": None, "error": str(exc)}


def _endpoint_request(
    endpoint: ClashEndpoint,
    method: str,
    path: str,
    payload: dict[str, Any] | None,
    headers: dict[str, str] | None,
    timeout: float,
) -> dict[str, Any]:
    request_headers = dict(headers or {})
    if endpoint.secret:
        request_headers.setdefault("Authorization", f"Bearer {endpoint.secret}")
    if not path.startswith("/"):
        path = "/" + path
    if endpoint.socket_path:
        return _unix_request(endpoint, method, path, payload, request_headers, timeout)
    return _tcp_request(endpoint, method, path, payload, request_headers, timeout)


def _is_file(path: Path) -> bool:
    """/root 等目录对普通用户不可读时，is_file() 会抛 PermissionError。"""
    try:
        return path.is_file()
    except OSError:
        return False


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8", errors="replace")) or {}
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def _mihomo_configs() -> list[Path]:
    """从 /proc 找出正在运行的内核及其 -f 配置文件。"""
    configs: list[Path] = []
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return configs
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        args = [item.decode("utf-8", "replace") for item in raw.split(b"\0") if item]
        if not args:
            continue
        binary = Path(args[0]).name
        if binary not in CORE_BINARIES:
            continue
        config = ""
        for index, arg in enumerate(args):
            if arg in ("-f", "--config") and index + 1 < len(args):
                config = args[index + 1]
            elif arg.startswith("--config="):
                config = arg.split("=", 1)[1]
        if config:
            configs.append(Path(config))
    return configs


def _candidate_endpoints(config: Config) -> list[ClashEndpoint]:
    """收集 TCP 与 Unix socket 候选控制口，按优先级去重。

    新版 Clash Verge 的运行配置里 external-controller 为空，真正的控制口
    写在 external-controller-unix；旧版则只有 TCP。两者都保留，方便升级 /
    回退后不需要改配置。
    """
    endpoints: list[ClashEndpoint] = []
    tcp_index: dict[str, int] = {}
    socket_index: dict[str, int] = {}

    def _with_secret(index: int, secret: str) -> None:
        """后发现的运行配置可能带着真正的 secret，补到已登记的候选上。"""
        if not secret or endpoints[index].secret:
            return
        current = endpoints[index]
        endpoints[index] = ClashEndpoint(
            base=current.base, socket_path=current.socket_path, secret=secret
        )

    def add_tcp(base: str, secret: str = "") -> None:
        base = base.strip().rstrip("/")
        if not base:
            return
        if "://" not in base:
            base = "http://" + base
        if base in tcp_index:
            _with_secret(tcp_index[base], secret or config.clash_secret)
            return
        tcp_index[base] = len(endpoints)
        endpoints.append(ClashEndpoint(base=base, secret=secret or config.clash_secret))

    def add_socket(path: str, secret: str = "") -> None:
        path = str(path or "").strip()
        if not path:
            return
        if path in socket_index:
            _with_secret(socket_index[path], secret or config.clash_secret)
            return
        socket_index[path] = len(endpoints)
        endpoints.append(
            ClashEndpoint(socket_path=path, secret=secret or config.clash_secret)
        )

    # 1) 显式配置的 TCP 控制口（旧版默认 9097）
    add_tcp(config.clash_api)

    # 2) 显式配置的 Unix socket
    add_socket(str(getattr(config, "clash_controller_socket", "") or ""))

    # 3) 正在运行的内核：从它的运行配置里读取控制口与 secret
    config_files = _mihomo_configs()
    for default in (
        Path.home() / CONFIG_RELATIVE / "clash-verge.yaml",
        Path("/root") / CONFIG_RELATIVE / "clash-verge.yaml",
    ):
        if _is_file(default) and default not in config_files:
            config_files.append(default)

    for config_file in config_files:
        data = _read_yaml(config_file)
        secret = str(data.get("secret") or "").strip() or config.clash_secret
        controller = str(data.get("external-controller") or "").strip()
        if controller and controller not in ("0.0.0.0:0", "[::]:0"):
            add_tcp(controller, secret)
        add_socket(str(data.get("external-controller-unix") or ""), secret)
        add_socket(str(config_file.parent / SOCKET_NAME), secret)

    # 4) Clash Verge 服务为用户启动内核时使用的 socket
    for path in glob.glob(f"/run/clash-verge-service/users/*/{SOCKET_NAME}"):
        add_socket(path)

    # 5) 常见用户目录兜底（usbnicd 以 root 运行时 Path.home() 是 /root）
    for home in glob.glob("/home/*"):
        add_socket(str(Path(home) / CONFIG_RELATIVE / SOCKET_NAME))

    return endpoints


def _socket_ready(path: str) -> bool:
    try:
        mode = Path(path).stat().st_mode
    except OSError:
        return False
    return stat.S_ISSOCK(mode)


def _probe(endpoint: ClashEndpoint, timeout: float = 0.8) -> bool:
    if endpoint.socket_path and not _socket_ready(endpoint.socket_path):
        return False
    result = _endpoint_request(endpoint, "GET", "/version", None, {}, timeout)
    return bool(result["ok"])


def resolve_endpoint(config: Config, *, force: bool = False) -> ClashEndpoint | None:
    """找到当前可用的 mihomo 控制口；结果缓存数秒避免每个采样周期重复探测。"""
    global _ENDPOINT_CACHE
    key = _endpoint_key(config)
    now = time.monotonic()
    with _ENDPOINT_LOCK:
        cached = _ENDPOINT_CACHE
    if (
        not force
        and cached is not None
        and cached[1] == key
        and now - cached[0] < ENDPOINT_TTL
    ):
        return cached[2]

    found: ClashEndpoint | None = None
    for endpoint in _candidate_endpoints(config):
        if _probe(endpoint):
            found = endpoint
            break

    with _ENDPOINT_LOCK:
        _ENDPOINT_CACHE = (now, key, found)
    return found


def request(
    config: Config,
    path: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """统一访问 mihomo 控制口，自动适配 TCP 9097 与 Unix socket。"""
    effective_timeout = float(timeout if timeout is not None else config.http_timeout)
    endpoint = resolve_endpoint(config)
    if endpoint is None:
        return {
            "ok": False,
            "status": 0,
            "data": None,
            "error": "Clash 控制口不可用：9097 未监听，也未找到 verge-mihomo.sock",
        }
    result = _endpoint_request(
        endpoint, method, path, payload, headers, effective_timeout
    )
    if result["status"] in (0, 401, 403):
        # 内核重启后控制口可能从 TCP 切换到 Unix socket（或反过来），
        # 运行配置里的 secret 也可能变化；重探并重试一次。
        endpoint = resolve_endpoint(config, force=True)
        if endpoint is not None:
            result = _endpoint_request(
                endpoint, method, path, payload, headers, effective_timeout
            )
    return result


def clash_running(config: Config) -> bool:
    result = request(config, "/version", timeout=1.5)
    return bool(result["ok"])


CORE_BINARIES = {"verge-mihomo", "verge-mihomo-alpha", "mihomo", "clash-meta"}


def _core_pids() -> list[int]:
    """列出正在运行的内核进程，用于避免重复拉起。

    只看 argv[0] 的文件名：早期版本对整条 cmdline 做子串匹配，会把
    `grep verge-mihomo`、编辑器的搜索命令等误判成内核，随后白等 20 秒。
    """
    pids: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        args = [item for item in cmdline.split(b"\0") if item]
        if not args:
            continue
        binary = Path(args[0].decode("utf-8", "replace")).name
        if binary in CORE_BINARIES:
            pids.append(int(entry.name))
    return pids


# TUN / TPROXY 都要 CAP_NET_ADMIN：建 tun 接口、以及给监听套接字设 IP_TRANSPARENT。
CAP_NET_ADMIN = 12
# UDP 回包套接字要绑到服务器地址端口（443/53 都小于 1024），需要该能力；
# 缺了它 TCP 正常、UDP 静默丢包（内核 bind 返回 EACCES）。
CAP_NET_BIND_SERVICE = 10


def has_net_admin(cap_eff: int) -> bool:
    return bool(cap_eff & (1 << CAP_NET_ADMIN))


def has_net_bind_service(cap_eff: int) -> bool:
    return bool(cap_eff & (1 << CAP_NET_BIND_SERVICE))


def core_capabilities() -> int | None:
    """读正在运行内核的 CapEff 位图；没有内核或读不到时返回 None。"""
    for pid in _core_pids():
        try:
            raw = Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in raw.splitlines():
            if not line.startswith("CapEff:"):
                continue
            try:
                return int(line.split()[1], 16)
            except (IndexError, ValueError):
                return None
    return None


def core_can_tproxy() -> bool | None:
    """内核是否具备 TUN/TPROXY 所需的全部能力。None 表示无法判断，不阻断。

    Clash Verge 的 sidecar 模式以内核属主用户运行：
    - 缺 CAP_NET_ADMIN：`IP_TRANSPARENT` EPERM，监听口能起、装表也成功，但
      内核 tproxy 查表拒绝该套接字，下游包全被丢弃（规则命中但零连接）。
    - 缺 CAP_NET_BIND_SERVICE：UDP 回包要绑服务器地址端口（443/53），bind 返回
      EACCES，表现为 TCP 正常、QUIC/UDP 静默丢包。
    两者都不会让开启步骤报错，所以必须提前判定。
    """
    caps = core_capabilities()
    if caps is None:
        return None
    return has_net_admin(caps) and has_net_bind_service(caps)


# 一次性写进内核二进制的文件能力：TUN/透明套接字 + UDP 回包绑特权端口
CORE_FILE_CAPS = ("cap_net_admin", "cap_net_raw", "cap_net_bind_service")


def _tool(name: str, fallback: str) -> str:
    return shutil.which(name) or fallback


def core_binary_path() -> Path | None:
    """正在运行内核的真实可执行文件；没有进程时退回 PATH 里的 verge-mihomo。"""
    for pid in _core_pids():
        try:
            return Path(os.readlink(f"/proc/{pid}/exe"))
        except OSError:
            continue
    found = shutil.which("verge-mihomo")
    return Path(found) if found else None


def _file_caps(path: Path) -> set[str]:
    """读取文件能力位；无能力或工具不可用时返回空集合。"""
    rc, out, _err = run([_tool("getcap", "/usr/sbin/getcap"), str(path)], timeout=3.0)
    if rc != 0 or not out.strip():
        return set()
    token = out.split()[-1]
    names, _, _flags = token.partition("=")
    return {item.strip() for item in names.split(",") if item.strip()}


def ensure_core_capabilities() -> dict[str, Any]:
    """给内核补上 TUN/TPROXY 所需能力（幂等，需要 root）。

    usbnicd 本身以 root 运行，由它代劳后用户不需要再手动 setcap；
    Clash Verge 升级替换内核二进制后，能力位会丢失，下次调用会自动补回。
    """
    path = core_binary_path()
    if path is None:
        return {"ok": False, "changed": False, "error": "未找到 Clash 内核可执行文件"}
    missing = [cap for cap in CORE_FILE_CAPS if cap not in _file_caps(path)]
    if not missing:
        return {"ok": True, "changed": False, "path": str(path), "missing": []}
    rc, out, err = run(
        [_tool("setcap", "/usr/sbin/setcap"), f"{','.join(CORE_FILE_CAPS)}+ep", str(path)],
        timeout=10.0,
    )
    return {
        "ok": rc == 0,
        "changed": rc == 0,
        "path": str(path),
        "missing": missing,
        "error": "" if rc == 0 else (err or out).strip(),
    }


def _core_process(pid: int) -> tuple[list[str], int] | None:
    """读内核的命令行与原属主 uid；读取失败返回 None。"""
    try:
        argv = [
            item.decode("utf-8", "replace")
            for item in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            if item
        ]
        status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not argv:
        return None
    for line in status.splitlines():
        if line.startswith("Uid:"):
            try:
                return argv, int(line.split()[1])
            except (IndexError, ValueError):
                return None
    return None


def _launch_core(config: Config, argv: list[str], uid: int) -> dict[str, Any]:
    """以原属主在独立 cgroup 里拉起内核。

    不能直接 Popen：内核会落到 usbnicd 的 cgroup 里，而 usbnicd.service 的
    KillMode=control-group，systemctl stop/restart usbnicd 会把内核一起杀掉。
    优先用 systemd-run 起临时服务，systemd 不可用时退回 runuser + Popen。
    """
    user = ""
    if uid != 0:
        try:
            user = pwd.getpwuid(uid).pw_name
        except KeyError:
            return {"ok": False, "error": f"无法解析内核属主 uid={uid}"}
    log_path = Path(config.data_dir) / "core-restart.log"
    systemd_run = shutil.which("systemd-run")
    if systemd_run:
        unit = f"usbnic-mihomo-{int(time.time())}"
        cmd = [
            systemd_run,
            "--quiet",
            "--collect",
            f"--unit={unit}",
            "--property",
            f"StandardOutput=append:{log_path}",
            "--property",
            "StandardError=inherit",
        ]
        if user:
            cmd.append(f"--uid={user}")
        cmd.extend(argv)
        rc, out, err = run(cmd, timeout=15.0)
        if rc == 0:
            return {"ok": True, "error": ""}
        fallback_error = (err or out).strip()
    else:
        fallback_error = "systemd-run 不可用"

    # 兜底：直接拉起（能恢复服务，只是随后随 usbnicd 重启而终止）
    cmd = argv
    if user:
        cmd = ["runuser", "-u", user, "--"] + argv
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log = open(log_path, "ab")
    except OSError:
        log = subprocess.DEVNULL  # type: ignore[assignment]
    try:
        subprocess.Popen(cmd, stdout=log, stderr=log, start_new_session=True)
    except OSError as exc:
        return {"ok": False, "error": f"{fallback_error}；直接拉起失败：{exc}"}
    finally:
        if log is not subprocess.DEVNULL:
            log.close()
    return {"ok": True, "error": "", "detail": f"systemd-run 失败（{fallback_error}），已直接拉起"}


def restart_core(config: Config) -> dict[str, Any]:
    """按原属主与原参数重启内核，让新补的能力生效。

    只在内核已在运行且能力刚补齐时调用；以原用户身份重启（usbnicd 是 root），
    避免内核变成 root 进程后与 Clash Verge 的属主/权限预期不一致。
    """
    pids = _core_pids()
    if not pids:
        return {"ok": True, "restarted": False, "detail": "内核未运行，无需重启"}
    pid = pids[0]
    info = _core_process(pid)
    if info is None:
        return {"ok": False, "restarted": False, "error": "读取内核进程信息失败"}
    argv, uid = info
    run(["kill", str(pid)], timeout=5.0)
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if not Path(f"/proc/{pid}").exists():
            break
        time.sleep(0.2)
    else:
        run(["kill", "-9", str(pid)], timeout=5.0)
        time.sleep(0.5)

    launched = _launch_core(config, argv, uid)
    if not launched.get("ok"):
        return {"ok": False, "restarted": True, "error": str(launched.get("error") or "")}

    deadline = time.monotonic() + 25.0
    while time.monotonic() < deadline:
        reset_endpoint_cache()
        if clash_running(config):
            detail = launched.get("detail") or f"内核已按 uid={uid} 重启"
            return {"ok": True, "restarted": True, "detail": detail}
        time.sleep(0.5)
    return {"ok": False, "restarted": True, "error": "内核重启后控制口未就绪"}


def _service_available(config: Config) -> bool:
    """旧版 Clash Verge 服务的 TCP API。

    2.5.x 起服务改用 /run/clash-verge-service/service.sock 且要求协议版本头，
    不再兼容旧接口；探测失败后会退回直接启动内核（usbnicd 以 root 运行）。
    """
    result = _old_service_request(config, "/version", timeout=1.5)
    return bool(result["ok"])


def _discover_body() -> dict[str, Any]:
    candidates: list[Path] = _mihomo_configs()
    for default in (
        Path.home() / CONFIG_RELATIVE / "clash-verge.yaml",
        Path("/root") / CONFIG_RELATIVE / "clash-verge.yaml",
    ):
        if _is_file(default) and default not in candidates:
            candidates.append(default)
    candidates.extend(
        Path(path)
        for path in sorted(glob.glob(f"/home/*/{CONFIG_RELATIVE}/clash-verge.yaml"))
    )
    bin_path = shutil.which("verge-mihomo") or "/usr/bin/verge-mihomo"
    for config_file in candidates:
        if not _is_file(config_file):
            continue
        config_dir = config_file.parent
        return {
            "core_type": "verge-mihomo",
            "bin_path": bin_path,
            "config_dir": str(config_dir),
            "config_file": str(config_file),
            "log_file": str(config_dir / "logs" / "service" / "usbnic-start.log"),
        }
    return {}


def normalize_body(data: Any) -> dict[str, Any]:
    """校验 Clash Verge 服务返回的启动参数是否完整。"""
    if not isinstance(data, dict):
        return {}
    if not data.get("bin_path") or not data.get("config_file"):
        return {}
    return data


def _body_from_service(config: Config) -> dict[str, Any]:
    result = _old_service_request(config, "/get_clash", timeout=2.0)
    if not result.get("ok") or not isinstance(result.get("data"), dict):
        return {}
    return normalize_body(result["data"].get("data"))


def _old_service_request(
    config: Config,
    path: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 2.0,
) -> dict[str, Any]:
    data = None
    headers: dict[str, str] = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        f"{config.clash_service_api}{path}",
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read()
            parsed: Any = _decode_body(raw)
            return {
                "ok": 200 <= response.status < 300,
                "status": response.status,
                "data": parsed,
                "error": "",
            }
    except urllib.error.HTTPError as exc:
        return {"ok": False, "status": exc.code, "data": None, "error": f"HTTP {exc.code}"}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {"ok": False, "status": 0, "data": None, "error": str(exc)}


def _start_direct(body: dict[str, Any]) -> tuple[bool, str]:
    bin_path = str(body.get("bin_path") or "")
    config_dir = str(body.get("config_dir") or "")
    config_file = str(body.get("config_file") or "")
    log_file = str(body.get("log_file") or "")
    if not bin_path or not config_file:
        return False, "缺少 Clash 可执行文件或配置路径"
    if not log_file:
        log_file = str(Path(config_dir) / "logs" / "service" / "usbnic-start.log")
    try:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        with open(log_file, "ab") as log:
            subprocess.Popen(
                [bin_path, "-d", config_dir, "-f", config_file],
                stdout=log,
                stderr=log,
                start_new_session=True,
            )
    except OSError as exc:
        return False, str(exc)
    return True, ""


def ensure_clash(config: Config) -> dict[str, Any]:
    """确保 Clash 内核可用：已运行则复用，未运行则通过 Clash Verge 服务启动。"""
    if clash_running(config):
        return {"ok": True, "started": False, "error": "", "steps": []}

    steps: list[dict[str, Any]] = []

    # 已有内核进程但 API 还没就绪：等它起来，绝不再拉第二个实例
    # （曾出现同参数双进程并存，统计口径错乱）
    existing = _core_pids()
    if existing:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            reset_endpoint_cache()
            if clash_running(config):
                steps.append(
                    {
                        "name": "reuse-existing",
                        "ok": True,
                        "detail": f"复用已运行内核 pid={existing}",
                    }
                )
                return {"ok": True, "started": False, "error": "", "steps": steps}
            time.sleep(0.5)
        return {
            "ok": False,
            "started": False,
            "error": f"检测到内核进程 {existing} 但控制口无响应，请检查后手动处理",
            "steps": steps,
        }

    if not _service_available(config):
        rc, _out, err = run(
            ["systemctl", "start", "clash-verge-service"], timeout=15.0
        )
        steps.append(
            {
                "name": "clash-verge-service",
                "ok": rc == 0,
                "detail": "" if rc == 0 else err,
            }
        )
        for _ in range(10):
            if _service_available(config):
                break
            time.sleep(0.3)

    body = _body_from_service(config) or _discover_body()
    if not body:
        return {
            "ok": False,
            "started": False,
            "error": "未找到 Clash 配置，请先手动打开一次 Clash Verge",
            "steps": steps,
        }

    if _service_available(config):
        result = _old_service_request(
            config, "/start_clash", method="POST", payload=body, timeout=40.0
        )
        error = ""
        if not result["ok"]:
            error = str(result.get("error") or "启动请求失败")
        elif isinstance(result["data"], dict) and result["data"].get("code") not in (0, None):
            error = str(result["data"].get("msg") or "启动失败")
        steps.append(
            {"name": "clash-start", "ok": not error, "detail": error}
        )
        if error:
            return {"ok": False, "started": False, "error": error, "steps": steps}
    else:
        ok, error = _start_direct(body)
        steps.append({"name": "clash-start", "ok": ok, "detail": error})
        if not ok:
            return {"ok": False, "started": False, "error": error, "steps": steps}

    deadline = time.monotonic() + 25.0
    while time.monotonic() < deadline:
        reset_endpoint_cache()
        if clash_running(config):
            return {"ok": True, "started": True, "error": "", "steps": steps}
        time.sleep(0.5)

    return {
        "ok": False,
        "started": False,
        "error": "Clash 启动超时，请查看服务日志",
        "steps": steps,
    }

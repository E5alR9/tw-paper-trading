"""網路備援（2026-11-20 加的）：主要的網路（例如有線）連不上外面時，自動改從另一張網卡（例如無線）出去。

2026-11-20 早上有線網路那台路由器斷了對外連線，但無線那台是通的；Windows 有線、無線都在的時候固定走有線，
整個盤中監控抓不到報價。這裡不改任何系統設定，只是讓我們自己的程式在「目前這條路不通」時，
換成從其他網卡的 IP 出去（Windows 會照那張網卡的路由走）。

怎麼判斷「路不通」（2026-11-20 Fable 第三輪檢查後改的）：
  - 請求失敗（連不上、逾時、被斷線都算）時，不直接重送，先用「探路」確認：從每一張網卡各試一次
    TCP 連線＋加密交握（每張最多 PROBE_TIMEOUT 秒、只試對方第一個 IP）
  - 目前這條路探得通 → 是對方的問題（限流、伺服器慢），原封不動把錯誤交給呼叫端，不換網卡、不重送
  - 目前這條路不通、別張通 → 換過去；GET 用新的路重送一次，POST 不重送（避免重複送出），下一次請求才走新路
  - 改走備援以後，每 RETRY_PRIMARY_EVERY 秒用探路（不是真的請求）試一次平常的路，通了就換回來
  - 只有一張網卡、或全部都不通：不重送，直接把原本的錯誤交出去

data/__init__.py 一 import 就會裝上（替換 requests.get / requests.post），所有抓資料的程式都會用到。
yfinance 用自己的連線，不在這裡面。
"""
from __future__ import annotations

import ipaddress
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter

RETRY_PRIMARY_EVERY = 300   # 改走備援後，每幾秒探一次平常的路
PROBE_TIMEOUT = 4           # 探路每張網卡最多等幾秒
_state = {"source": None, "since": 0.0}
_lock = threading.Lock()
_orig = {}


class _SourceAdapter(HTTPAdapter):
    def __init__(self, source_ip: str, **kw):
        self.source_ip = source_ip
        super().__init__(**kw)

    def init_poolmanager(self, *a, **kw):
        kw["source_address"] = (self.source_ip, 0)
        return super().init_poolmanager(*a, **kw)


def local_sources() -> list[str]:
    """這台電腦可以拿來當備援的 IPv4（區域網路的位址；VPN、虛擬網卡、Tailscale 的排除）。"""
    out = []
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        return out
    for info in infos:
        ip = info[4][0]
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if a.is_loopback or a.is_link_local or a in ipaddress.ip_network("100.64.0.0/10") \
                or a in ipaddress.ip_network("26.0.0.0/8") or a in ipaddress.ip_network("172.16.0.0/12"):
            continue
        if a.is_private and ip not in out:
            out.append(ip)
    return out


def default_source() -> str | None:
    """平常的路（預設路由）用的是哪個本機 IP：UDP connect 不會真的送封包，只是讓系統選路。"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 53))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return None


def probe(host: str, port: int, source: str | None, timeout: float = PROBE_TIMEOUT) -> bool:
    """從某張網卡（None = 平常的路）試一次 TCP 連線，https 再加加密交握。通回 True。"""
    try:
        addr = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)[0][4]
    except OSError:
        return False
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        if source:
            s.bind((source, 0))
        s.connect(addr)
        if port == 443:
            ctx = ssl.create_default_context()
            with ctx.wrap_socket(s, server_hostname=host) as t:
                t.do_handshake()
        return True
    except (OSError, ssl.SSLError):
        return False
    finally:
        try:
            s.close()
        except OSError:
            pass


def _send(method: str, url: str, source: str | None, **kw):
    s = requests.Session()
    try:
        if source:
            s.mount("https://", _SourceAdapter(source))
            s.mount("http://", _SourceAdapter(source))
        return s.request(method, url, **kw)
    finally:
        s.close()


def _network_error(e: Exception) -> bool:
    return isinstance(e, (requests.ConnectionError, requests.Timeout))


def _host_port(url: str) -> tuple[str, int]:
    u = urlsplit(url)
    return u.hostname or "", u.port or (443 if u.scheme == "https" else 80)


def _better_route(host: str, port: int, current: str | None) -> str | None:
    """目前的路不通、別張網卡通的話，回那張網卡的 IP；目前的路其實是通的、或沒有別的路，回 None。"""
    if probe(host, port, current):
        return None  # 路是通的：是對方的問題
    cur_ip = current or default_source()
    for ip in local_sources():
        if ip != cur_ip and probe(host, port, ip):
            return ip
    return None


def request(method: str, url: str, **kw):
    with _lock:
        source, since = _state["source"], _state["since"]
    host, port = _host_port(url)
    if source and time.monotonic() - since > RETRY_PRIMARY_EVERY:
        with _lock:
            _state["since"] = time.monotonic()
        if probe(host, port, None):   # 平常的路通了：換回來
            with _lock:
                _state.update(source=None, since=0.0)
            source = None
    try:
        return _send(method, url, source, **kw)
    except Exception as e:
        if not _network_error(e):
            raise
        first = e
    better = _better_route(host, port, source)
    if not better:
        raise first
    with _lock:
        _state.update(source=better, since=time.monotonic())
    if method.upper() != "GET":
        raise first  # POST 不重送（可能已經送到對方了）；下一次請求會走新的路
    return _send(method, url, better, **kw)


def current_source() -> str | None:
    """目前改走哪一張網卡的 IP（None = 平常的路）。"""
    return _state["source"]


def install() -> None:
    if _orig:
        return
    _orig["get"], _orig["post"] = requests.get, requests.post
    requests.get = lambda url, params=None, **kw: request("GET", url, params=params, **kw)
    requests.post = lambda url, data=None, json=None, **kw: request("POST", url, data=data, json=json, **kw)

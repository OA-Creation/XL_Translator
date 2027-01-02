"""连不上模型服务时，哪些失败可以换到备用连接（maple 2027-01-02 定）。

- 连接根本没建立（拒绝、域名查不到、连接超时、证书不对）：请求没发出去，换备用连接不会重复付费。回答慢、
  回答到一半断了的不在此列，服务端可能已经算过、收过费。
- 正在用的模型在这台电脑上时，备用连接只认同在这台电脑上的：换到别处等于把客户的文字发出去
  （``core.local_endpoint.switchable_connections``）。
"""

from __future__ import annotations

from core.api_concurrency_control import http_status_of
from core.batch_errors import PartialBatchError
from core.network_wait import FAULT_CERTIFICATE, FAULT_UNSENT, network_fault


def never_connected(exc: BaseException) -> bool:
    """这次请求连服务器都没连上，肯定没发出去。"""
    if isinstance(exc, PartialBatchError):
        # 补问缺的几条时没连上：前面那几条已经付过钱，不能当成整批没发。
        return False
    if getattr(exc, "kind", "") == "cancelled" or http_status_of(exc):
        return False
    return network_fault(exc) in (FAULT_UNSENT, FAULT_CERTIFICATE)

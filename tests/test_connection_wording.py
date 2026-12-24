"""连接出错时的提示：网络断断续续不怪代理，证书有问题才提系统时间和安全软件。"""

from __future__ import annotations

import httpx
import pytest

from core.user_facing_errors import user_facing_reason


@pytest.mark.parametrize("error, said, not_said", [
    ("[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol", "网络不稳定", "代理"),
    ("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: certificate has expired", "安全证书", "网络不稳定"),
])
def test_a_cut_off_handshake_does_not_blame_a_proxy(error, said, not_said):
    message = user_facing_reason(httpx.ConnectError(error), fallback="")
    assert said in message and not_said not in message

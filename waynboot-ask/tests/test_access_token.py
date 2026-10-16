"""访问令牌闸门（``ASK_ACCESS_TOKEN``）的测试。

不搭 TestClient：这道闸门就是一个**依赖函数**，直接拿它当普通函数调最省事，
也不用为了测它把整个容器（Qdrant / ES / LLM）都装起来。

要钉住的行为只有四条，但每条都有具体的坏结果：
- 没配令牌时放行（否则本地开发打个页面就被 401 挡住）
- 配了令牌后：不带 / 带错 → 401；带对 → 放行
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api import require_access_token
from app.config import Settings

# 这道闸门是 async 依赖函数，必须 await。项目里其它测试都是同步的（图用 .invoke()），
# 所以没配 asyncio_mode=auto，这里用模块级标记声明——比每个测试上面加一行干净，
# 也比引入全局 pytest 配置改动面小。
pytestmark = pytest.mark.asyncio


def _request(access_token: str, headers: dict[str, str]):
    """最小可用的假 Request——这道依赖只用到 app.state.settings、headers、url.path。"""
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(settings=Settings(access_token=access_token))),
        headers=headers,
        url=SimpleNamespace(path="/api/ask"),
    )


async def test_disabled_when_token_not_configured() -> None:
    """没配令牌 = 闸门关闭。本地开发和演示要能直接打开页面就用。"""
    await require_access_token(_request("", {}))          # 不抛就是通过
    await require_access_token(_request("   ", {"X-Ask-Token": "随便"}))


async def test_rejects_missing_header() -> None:
    with pytest.raises(HTTPException) as exc:
        await require_access_token(_request("s3cret", {}))
    assert exc.value.status_code == 401


async def test_rejects_wrong_token() -> None:
    with pytest.raises(HTTPException) as exc:
        await require_access_token(_request("s3cret", {"X-Ask-Token": "nope"}))
    assert exc.value.status_code == 401


async def test_accepts_correct_token() -> None:
    await require_access_token(_request("s3cret", {"X-Ask-Token": "s3cret"}))


async def test_whitespace_in_config_is_ignored() -> None:
    """配置里手滑多打的空格不该让人登不进来——两边都 strip 掉再比。"""
    await require_access_token(_request("  s3cret  ", {"X-Ask-Token": "s3cret"}))

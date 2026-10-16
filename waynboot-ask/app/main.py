"""FastAPI 入口。

    cd waynboot-ask
    .venv/Scripts/python.exe -m uvicorn app.main:app --port 8400

浏览器打开 http://localhost:8400 有自测页面。
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api import router
from app.config import get_settings
from app.container import get_container

settings = get_settings()
logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)

@asynccontextmanager
async def lifespan(_: FastAPI):
    """启动时就把容器建好，别让**第一个请求**付这笔钱。

    第一次 ``get_container()`` 要做几件不便宜的事：读表结构快照、推 join 图、
    装配 Qdrant / ES / Embedding 三个客户端。实测约 2.4 秒。

    原来它是懒加载的——这笔钱由第一个用户付，而且**被算在"问数耗时"之外**，
    表现是"第一次问特别慢、后面就快了"，很难跟人解释。

    这里只是构造对象，**不发任何网络请求**（httpx 客户端是懒连接的），
    所以放在启动时是安全的：mall/DeepSeek 挂了也不会导致起不来。
    """
    get_container()
    yield


app = FastAPI(
    title="waynboot-ask 电商问数",
    description="自然语言 → 多路召回 → SQL 生成 → 校验 → 执行。跑在 wayn_shop 上。",
    version="0.1.0",
    lifespan=lifespan,
)
# 访问令牌闸门（app/api.py 的 require_access_token）从 app.state 读配置。
# 这里显式挂上去，而不是让它去 import 单例——依赖通过 request.app 拿，
# 测试里换 app.state 就能换配置，不用清缓存也不用 monkeypatch 全局。
app.state.settings = settings
app.include_router(router)


# 前端页面全部走静态文件（app/static/），不再内联在 Python 里。
#
# 为什么从内联改成静态文件：内联版是"能跑就行"的自测页，混在一个 400 行的 main.py 里，
# HTML/CSS/JS 三种语言挤在一个字符串中——改个样式要在 Python 字符串里找标签。
# 拆开之后前端就是前端，和商城页、客服页同一套组织方式。
_WEBUI_DIR = Path(__file__).parent / "static"

#: 前端资源"用之前先跟服务端确认一下"。
#: 理由与客服 Agent 那边相同（见 waynboot-agent/app/main.py）：静态文件默认只发
#: etag/last-modified、不发 Cache-Control，浏览器会按启发式缓存直接用旧的，
#: 表现是"改了样式但页面没变"，而用户根本不知道该强刷。
_NO_CACHE = {"Cache-Control": "no-cache"}


class _NoCacheStaticFiles(StaticFiles):
    """在 StaticFiles 基础上补一个 Cache-Control。

    重写 ``get_response`` 而不是 ``file_response``：前者在各个 Starlette 版本都稳定，
    后者的签名变过。
    """

    async def get_response(self, path: str, scope):  # type: ignore[override]
        response = await super().get_response(path, scope)
        response.headers.update(_NO_CACHE)
        return response


@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    """问数页面。"""
    return FileResponse(_WEBUI_DIR / "ask.html", headers=_NO_CACHE)


app.mount("/ui", _NoCacheStaticFiles(directory=_WEBUI_DIR, html=True), name="ui")

"""配置绑定。

取值优先级：**环境变量 > 本服务 .env > 兜底来源 > 默认值**。

## 为什么有"兜底来源"这一层

真密钥只应该存在**一份**，复制到第二个文件就一定会漂移（改了一处忘了另一处）。
本机已经有两处既存的密钥文件，本服务直接复用，不再抄一份：

- MySQL 口令 → 根目录 ``local-env.bat``（启动 mall 时已经在用）
- Embedding Key → ``waynboot-agent/.env``（用户注册硅基流动后写在这里）

两个文件都在 .gitignore 里。本模块**只读取、不打印**，日志里出现密钥是安全事故。
"""

from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# waynboot-ask/app/config.py → 上溯两级是仓库根目录 D:\agent-project\mall
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
AGENT_ENV_FILE = REPO_ROOT / "waynboot-agent" / ".env"
ROOT_LOCAL_ENV = REPO_ROOT / "local-env.bat"


def _read_dotenv_value(path: Path, key: str) -> str:
    """从 .env 里按 key 取值；文件不存在或没这一项就返回空串。

    只做极简解析（``KEY=VALUE`` 行），不引第三方 dotenv：
    需求就是取一个值，多加一个依赖不划算。
    """
    if not path.exists():
        return ""
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        if k.strip() == key:
            return v.strip().strip('"').strip("'")
    return ""


def _read_bat_value(path: Path, key: str) -> str:
    """从 Windows 批处理的 ``set "KEY=VALUE"`` 行里取值。"""
    if not path.exists():
        return ""
    pattern = re.compile(rf'^\s*set\s+"?{re.escape(key)}=([^"]*)"?\s*$', re.IGNORECASE)
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = pattern.match(line)
        if m:
            return m.group(1).strip()
    return ""


class Settings(BaseSettings):
    """问数服务配置。字段名即配置项，注释给出对应的环境变量名。"""

    model_config = SettingsConfigDict(
        env_prefix="ASK_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- 服务自身 ---
    host: str = "0.0.0.0"  # ASK_HOST
    port: int = 8400  # ASK_PORT：与 mall(81/82/85)、客服 Agent(8300) 错开
    log_level: str = "INFO"  # ASK_LOG_LEVEL

    # 访问令牌（可选闸门）：非空时 `/api/ask` 与 `/api/metrics` 要求带 `X-Ask-Token`。
    #
    # **为什么这个闸门值得有**：这个服务能查**全库**（11 个指标 + 16 张表任意组合），
    # 而且每问一次都要花 LLM 的钱。裸奔到公网等于把两样东西一起送出去。
    #
    # **为什么默认是关的**：本地开发/演示要能直接打开页面就用，强制配 token 是纯粹的摩擦。
    # 而且这只是"不裸奔向公网"的最低成本做法——**生产应把服务放在网关/内网之后**，
    # 真正的鉴权在那一层做。
    #
    # 探针 `/api/health` 刻意不设闸门：编排系统（k8s/负载均衡）要用它判断实例是否活着，
    # 那时候还没有业务凭证。它也不返回任何业务数据。
    access_token: str = ""  # ASK_ACCESS_TOKEN

    # --- MySQL（复用 mall 的 wayn_shop，只读）---
    mysql_host: str = "127.0.0.1"  # ASK_MYSQL_HOST
    mysql_port: int = 3306  # ASK_MYSQL_PORT
    mysql_user: str = "root"  # ASK_MYSQL_USER
    mysql_password: str = ""  # ASK_MYSQL_PASSWORD（留空则回退读 local-env.bat）
    mysql_database: str = "wayn_shop"  # ASK_MYSQL_DATABASE

    # --- Elasticsearch（复用 mall 的 7.17.29，只用全文索引，不碰商品索引）---
    es_url: str = "http://127.0.0.1:9200"  # ASK_ES_URL

    # --- Qdrant（元数据向量库）---
    qdrant_url: str = "http://127.0.0.1:6333"  # ASK_QDRANT_URL
    # 集合名带 ask_ 前缀：mall 将来若也用 Qdrant，互不干扰
    qdrant_collection: str = "ask_meta"  # ASK_QDRANT_COLLECTION

    # --- Embedding（硅基流动，OpenAI 兼容）---
    embedding_base_url: str = "https://api.siliconflow.cn/v1"  # ASK_EMBEDDING_BASE_URL
    embedding_model: str = "BAAI/bge-m3"  # ASK_EMBEDDING_MODEL
    # 留空则回退读 waynboot-agent/.env 的 AGENT_EMBEDDING_API_KEY
    embedding_api_key: str = ""  # ASK_EMBEDDING_API_KEY
    embedding_dim: int = 1024  # ASK_EMBEDDING_DIM：bge-m3 是 1024 维
    embedding_batch_size: int = 32  # ASK_EMBEDDING_BATCH_SIZE
    embedding_timeout_seconds: float = 30.0  # ASK_EMBEDDING_TIMEOUT_SECONDS

    # --- LLM（DeepSeek，与客服 Agent 同一个 key）---
    llm_base_url: str = "https://api.deepseek.com/v1"  # ASK_LLM_BASE_URL
    llm_api_key: str = ""  # ASK_LLM_API_KEY（留空则回退 DEEPSEEK_API_KEY 环境变量）
    llm_model: str = "deepseek-flash"  # ASK_LLM_MODEL
    llm_timeout_seconds: float = 60.0  # ASK_LLM_TIMEOUT_SECONDS：生成 SQL 比聊天慢
    llm_temperature: float = 0.0  # ASK_LLM_TEMPERATURE：写 SQL 要确定性，不要"发挥"

    # --- 查询保护 ---
    # 兜底 LIMIT：LLM 忘了写 LIMIT 时由执行层补上，避免一条 SELECT * 把库拖垮
    query_default_limit: int = 200  # ASK_QUERY_DEFAULT_LIMIT
    # 单条 SQL 的最长执行时间（秒），MySQL 侧用 max_execution_time 强制
    query_timeout_seconds: int = 10  # ASK_QUERY_TIMEOUT_SECONDS

    @property
    def mysql_dsn(self) -> str:
        """给日志用的脱敏 DSN（**不含口令**）。"""
        return (
            f"mysql://{self.mysql_user}@{self.mysql_host}:{self.mysql_port}"
            f"/{self.mysql_database}"
        )

    @property
    def resolved_mysql_password(self) -> str:
        """口令：优先本服务配置，否则回退根目录 local-env.bat。"""
        if self.mysql_password.strip():
            return self.mysql_password.strip()
        return _read_bat_value(ROOT_LOCAL_ENV, "MYSQL_PASSWORD")

    @property
    def resolved_embedding_api_key(self) -> str:
        """Embedding Key：优先本服务配置，否则回退 waynboot-agent/.env。"""
        if self.embedding_api_key.strip():
            return self.embedding_api_key.strip()
        return _read_dotenv_value(AGENT_ENV_FILE, "AGENT_EMBEDDING_API_KEY")

    @property
    def resolved_llm_api_key(self) -> str:
        """LLM Key：本服务配置 > 系统环境变量 DEEPSEEK_API_KEY（与客服 Agent 一致）。"""
        if self.llm_api_key.strip():
            return self.llm_api_key.strip()
        return os.environ.get("DEEPSEEK_API_KEY", "").strip()

    @property
    def embedding_configured(self) -> bool:
        return bool(self.resolved_embedding_api_key)

    @property
    def llm_configured(self) -> bool:
        return bool(self.resolved_llm_api_key)


@lru_cache
def get_settings() -> Settings:
    """进程级单例。测试里要换配置先调 ``get_settings.cache_clear()``。"""
    return Settings()

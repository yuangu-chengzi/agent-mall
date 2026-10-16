"""把 Qdrant 与 waynboot-ask 接进根目录的 start-all.bat。

**这个脚本必须自己跑一次、跑完可以删**，不是长期资产。

之所以不直接用编辑器改：`start-all.bat` 是 **GBK 编码**的，
编辑器默认按 UTF-8 写回，中文注释会当场变成乱码，而 cmd 读乱码的批处理
可能干出任何事。所以这里显式 ``encoding="gbk"`` 读写。

同时它是幂等的：已经插入过的段落会跳过。
"""

from __future__ import annotations

import pathlib
import sys

BAT = pathlib.Path(__file__).resolve().parent.parent.parent / "start-all.bat"

MARKER = "waynboot-ask"


def main() -> int:
    raw = BAT.read_bytes()
    # 探测换行风格，写回时保持一致（批处理对换行不敏感，但没必要改动无关字节）
    newline = "\r\n" if b"\r\n" in raw else "\n"
    text = raw.decode("gbk")

    if MARKER in text:
        print("已经接过了，跳过。")
        return 0

    def nl(block: str) -> str:
        return block.replace("\n", newline)

    # ---- 1) 环境变量 ----
    anchor = 'set "AGENT_DIR=%ROOT%waynboot-agent"'
    assert anchor in text, "找不到 AGENT_DIR 那一行"
    text = text.replace(
        anchor,
        nl('set "QDRANT_HOME=D:\\qdrant"\n'
           'set "ASK_DIR=%ROOT%waynboot-ask"\n') + anchor,
        1,
    )

    # ---- 2) 分发 ----
    anchor = 'if /i "%~1"=="agent" goto run_agent'
    assert anchor in text, "找不到 agent 分发那一行"
    text = text.replace(
        anchor,
        anchor + nl('\nif /i "%~1"=="qdrant" goto run_qdrant'
                    '\nif /i "%~1"=="ask" goto run_ask'),
        1,
    )

    # ---- 3) 运行块 ----
    anchor = ":main"
    assert nl("REM " + "=" * 76 + "\n" + anchor) in text or anchor in text
    blocks = nl(
        ":run_qdrant\n"
        'cd /d "%QDRANT_HOME%"\n'
        "REM Qdrant 会在【工作目录】下建 storage\\，所以必须先 cd 再启动，\n"
        "REM 否则数据会落在当前目录里，下次从别处启动就“看不见”了。\n"
        '"%QDRANT_HOME%\\bin\\qdrant.exe" > "%WAYN_LOGS%\\7-qdrant.log" 2>&1\n'
        "goto :eof\n"
        "\n"
        ":run_ask\n"
        'cd /d "%ASK_DIR%"\n'
        '"%ASK_DIR%\\.venv\\Scripts\\python.exe" -m uvicorn app.main:app --port 8400 '
        '> "%WAYN_LOGS%\\8-ask.log" 2>&1\n'
        "goto :eof\n"
        "\n"
    )
    # 插到 :main 之前。
    # ⚠️ 必须连着那个前导换行一起替换，否则新块的第一个字符会被拼到上一行末尾——
    # 表现是 `REM =====:run_qdrant`，标签和注释粘在一起，`goto` 直接找不到目标（踩过）。
    #
    # 锚点带上 :main 上面那行 REM 分隔线，是为了让分隔线**留在 :main 头顶**；
    # 只锚 `:main` 的话，新块会插到分隔线上面，看起来像分隔线在给新块当标题。
    sep = "REM " + "=" * 76
    joined = nl(sep + "\n" + anchor)
    assert joined in text, "找不到 :main 前面的分隔线"
    text = text.replace(joined, blocks + sep + nl("\n" + anchor), 1)

    # ---- 4) 主流程里加启动块 ----
    anchor = 'start "mall-6-Agent-8300" cmd /k "%~f0" agent'
    assert anchor in text, "找不到 agent 的启动块"
    # 找到这个 if 块的结尾（对应 agent 那段的 ")"）。注意换行风格要跟着文件走，
    # 直接找 ")\n" 在 CRLF 文件里是找不到的（踩过）。
    end = text.index(nl(")\n"), text.index(anchor))
    inserted = nl(
        "\n\n"
        'if not exist "%QDRANT_HOME%\\bin\\qdrant.exe" (\n'
        '  echo   [x] 找不到 Qdrant：%QDRANT_HOME%\\bin\\qdrant.exe\n'
        ") else (\n"
        '  start "mall-7-Qdrant-6333" cmd /k "%~f0" qdrant\n'
        "  echo   [OK] Qdrant             6333\n"
        ")\n\n"
        'if not exist "%ASK_DIR%\\.venv\\Scripts\\python.exe" (\n'
        '  echo   [x] 找不到问数服务虚拟环境：%ASK_DIR%\\.venv\n'
        ") else (\n"
        '  start "mall-8-Ask-8400" cmd /k "%~f0" ask\n'
        "  echo   [OK] 电商问数           8400\n"
        ")"
    )
    # end 指向 agent 块的 ")"; 用该位置后的换行插入
    text = text[: end + len(")")] + inserted + text[end + len(")") :]

    # ---- 5) 汇总里加地址 ----
    anchor = "http://localhost:8300/readyz"
    assert anchor in text, "找不到汇总里的地址"
    line_end = text.index(nl("\n"), text.index(anchor))
    # ⚠️ 别忘了开头的 `echo `。漏了的话这行会被 cmd 当成命令去执行，
    # 窗口里蹦一句"不是内部或外部命令"，而且因为后面还有 pause，很容易被忽略过去。
    text = (
        text[:line_end]
        + nl("\necho     问数服务   http://localhost:8400   （自测页，能看召回和 SQL）")
        + text[line_end:]
    )

    # ⚠️ 必须 write_bytes，不能 write_text。
    # ``Path.write_text`` 在 Windows 上以文本模式打开，会把每个 ``\n`` 翻译成
    # ``os.linesep``（``\r\n``）——而文件里本来就是 ``\r\n``，于是全变成 ``\r\r\n``，
    # 每一行后面多出一个空行，文件凭空从 146 行涨到 352 行（踩过）。
    BAT.write_bytes(text.encode("gbk"))
    print(f"已写入 {BAT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

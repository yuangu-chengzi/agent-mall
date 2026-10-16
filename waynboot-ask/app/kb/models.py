"""元数据知识库的数据模型。

知识库里装三类东西，对应三种不同的召回需求：

| 类型 | 回答什么问题 | 存哪 |
|---|---|---|
| ``TableInfo`` | "销售额该查哪张表" —— 语义相似 | Qdrant 向量 + 原文给 LLM |
| ``MetricInfo`` | "销售额到底怎么算" —— **口径必须固定，不能每次让模型自由发挥** | Qdrant 向量 + 直接拼进提示词 |
| ``FieldValue`` | "茶具是哪一类" —— 字面匹配，向量反而不准 | Elasticsearch 全文 |

``to_text()`` 系列方法是关键：**向量化的是这段文本，召回质量好坏基本由它决定**。
写得含糊（只丢一个表名）就召回不准；写清楚"这是什么、什么时候用它"才有用。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from app.kb.questions import embedding_text_for, questions_for


@dataclass
class ColumnInfo:
    """一个字段。字段注释是元数据里最值钱的部分——中文注释就是现成的业务词典。"""

    name: str
    type: str
    nullable: bool = True
    key: str = ""          # PRI / UNI / MUL
    comment: str = ""
    default: str | None = None

    @property
    def is_primary(self) -> bool:
        return self.key == "PRI"

    def to_text(self) -> str:
        """给 LLM 看的字段描述。没注释的字段也要列出来（模型至少知道它存在）。"""
        parts = [f"{self.name} {self.type}"]
        if self.comment:
            parts.append(self.comment)
        if self.is_primary:
            parts.append("主键")
        return " ".join(parts)


@dataclass
class TableInfo:
    """一张表。"""

    name: str
    comment: str = ""
    columns: list[ColumnInfo] = field(default_factory=list)
    row_count: int | None = None

    def column(self, name: str) -> ColumnInfo | None:
        for col in self.columns:
            if col.name == name:
                return col
        return None

    @property
    def column_names(self) -> set[str]:
        return {c.name for c in self.columns}

    def to_text(self) -> str:
        """给 **LLM** 看的完整表卡片（含全部字段）。"""
        lines = [f"数据表 {self.name}（{self.comment or '无注释'}）"]
        if self.comment:
            lines.append(f"用途：{self.comment}")
        if self.row_count is not None:
            lines.append(f"数据量：约 {self.row_count} 行")
        questions = questions_for(self.name)
        if questions:
            lines.append("常用于回答：" + "；".join(questions))
        lines.append("字段：")
        lines.extend(f"  {col.to_text()}" for col in self.columns)
        return "\n".join(lines)

    def to_embedding_text(self) -> str:
        """给**向量模型**看的文本。

        这份文本的演化过程值得记一笔，因为它踩了两次坑：

        **第一版**用了完整表卡片（表名 + 全部字段 + 注释）。结果召回几乎失效：
        问「上个月销售额」，排第一的是 `shop_goods`，`shop_order` 只排第 6，
        16 张表分数全挤在 0.34~0.56。原因是每张卡片都长着同一副样子
        （"数据表 X（Y）用途：… 字段：…"），共享的模板词占了绝大部分。

        **第二版**把模板话术砍掉、只留表注释和带注释的字段名。分数略好，但排序还是错的
        ——因为剩下的仍然是**关键词堆**，而用户输入的是**问句**，两者不同类。

        **第三版（现在这版）**换成问句清单（见 ``app/kb/questions.py``）。
        同一个查询的相似度从 0.49 跳到 0.67，排序也正确了。
        **检索的本质是问句配问句**。
        """
        return embedding_text_for(self.name, self.name, self.comment)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return data


@dataclass
class MetricInfo:
    """一个业务指标的口径定义。

    **这是整套问数里最重要的东西**：同一句"销售额"，不同人算出来能差一倍——
    算不算退款？算不算取消单？用 ``order_amount`` 还是 ``actual_price``？
    把口径写死在这里，模型就没有"自由发挥"的空间，不同人问同一个问题答案才一致。
    """

    key: str                       # 唯一标识，如 gmv
    name: str                      # 中文名，如 成交总额
    aliases: list[str] = field(default_factory=list)   # 用户可能怎么问
    definition: str = ""           # 自然语言口径（含排除规则）
    formula: str = ""              # 标准 SQL 片段
    tables: list[str] = field(default_factory=list)
    dimension_hints: list[str] = field(default_factory=list)  # 常用维度
    notes: str = ""

    def to_text(self) -> str:
        """给 **LLM** 看的完整指标定义（含可执行 SQL）。"""
        lines = [f"业务指标 {self.name}（{self.key}）"]
        if self.aliases:
            lines.append("常见问法：" + "、".join(self.aliases))
        if self.definition:
            lines.append(f"口径：{self.definition}")
        if self.formula:
            lines.append(f"标准算法：\n{self.formula}")
        if self.tables:
            lines.append("涉及表：" + "、".join(self.tables))
        if self.dimension_hints:
            lines.append("常用维度：" + "、".join(self.dimension_hints))
        if self.notes:
            lines.append(f"注意：{self.notes}")
        return "\n".join(lines)

    def to_embedding_text(self) -> str:
        """给**向量模型**看的短文本——理由同 ``TableInfo.to_embedding_text()``。

        指标这边尤其要短：定义里含一大段 SQL，SQL 的 token 形态和用户提问
        差别极大，塞进向量只会把语义信号冲淡。**别名是这里最重要的部分**，
        因为它们就是用户的原话。
        """
        parts = [self.name, *self.aliases]
        if self.definition:
            parts.append(self.definition)
        return "　".join(parts)


@dataclass
class FieldValue:
    """字段里真实出现过的一个值。

    为什么要单独建一份："茶具""床品"这种词，向量召回**帮不上忙**——
    用户问"茶具卖得怎么样"，模型需要知道 ``shop_category.name='茶具'`` 是精确
    取值，而不是去模糊匹配。这类"值 → 它属于哪个表哪个字段"的映射只能靠字面索引。
    """

    table: str
    column: str
    value: str
    label: str = ""          # 值的中文语义（如状态码 201 → 待发货）
    extra: dict[str, Any] = field(default_factory=dict)

    def to_text(self) -> str:
        label = f"（{self.label}）" if self.label else ""
        return f"{self.table}.{self.column} 的取值：{self.value}{label}"

"""
Skills Ebooks (skills.ops_ebooks).
电子书检索技能薄入口；业务与查询位于 features/content_ops/ebooks_service.py。
只读：guest_ok=False，side_effect=False，不提供 dry_run（无写入）。
"""
import sys, os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from lite_agent.core.skill_engine import skill
from lite_agent.features.content_ops import ebooks_service


@skill(
    name="search_ebooks",
    description=(
        "检索个人电子书库（书名/作者/译者/出版社/ISBN/分类/档位），"
        "数据来自 Mac 本机索引，只读。返回 book_id、书名、作者、格式、大小和档位。"
    ),
    params={
        "q": {"type": "string", "description": "检索关键词，可为书名、作者、译者、出版社或 ISBN", "default": ""},
        "limit": {"type": "integer", "description": "返回条数，1-50", "default": 20},
        "author": {"type": "string", "description": "作者关键词，并入全文检索（非精确过滤；作者字段常带国籍前缀）", "default": ""},
        "publisher": {"type": "string", "description": "精确过滤出版社", "default": ""},
        "tier": {"type": "string", "description": "精确过滤高价值档位（S/A/B/C）", "default": ""},
        "llm_category": {"type": "string", "description": "精确过滤主题分类", "default": ""},
        "primary_format": {"type": "string", "description": "精确过滤主格式，如 epub/pdf/mobi", "default": ""},
    },
    tags=["kb", "ebooks", "readonly"],
    guest_ok=False,
    guard_keywords=["电子书", "找本书", "搜书", "书库", "book"],
    guard_prompt="检索个人电子书库请调用 search_ebooks；不要臆测书名或书目信息。",
    guard_threshold=1,
    side_effect=False,
)
def search_ebooks(q: str = "", limit: int = 20, author: str = "", publisher: str = "",
                  tier: str = "", llm_category: str = "",
                  primary_format: str = "") -> str:
    return __import__("json").dumps(
        ebooks_service.search_ebooks(
            q=q, limit=limit, author=author, publisher=publisher,
            tier=tier, llm_category=llm_category, primary_format=primary_format,
        ),
        ensure_ascii=False,
        indent=2,
    )


__all__ = ["search_ebooks"]

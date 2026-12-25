"""HedgeDoc v2 私有笔记同步（features.content_ops）、三级隐私规则与交付前实时复核单元测试。"""

from __future__ import annotations

import io
import json
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

from lite_agent.features.content_ops import kb_routes
from lite_agent.features.content_ops.hedgedoc_notes import (
    HedgeDocNotesService,
    extract_markdown_headings,
    validate_gemini_only_model,
)


class FakeHedgeDocSource:
    def __init__(self, preflight_ok: bool = True, preflight_msg: str = "ok") -> None:
        self.preflight_ok = preflight_ok
        self.preflight_msg = preflight_msg
        self.notes: Dict[int, Dict[str, Any]] = {}
        self.fail_live_check = False

    def preflight_check(self) -> Tuple[bool, str]:
        return self.preflight_ok, self.preflight_msg

    def fetch_active_notes(
        self,
        note_ids: Optional[Sequence[int]] = None,
    ) -> List[Dict[str, Any]]:
        if note_ids is None:
            return [dict(self.notes[k]) for k in sorted(self.notes.keys())]
        return [dict(self.notes[int(k)]) for k in note_ids if int(k) in self.notes]

    def fetch_live_statuses(self, note_ids: Sequence[int]) -> Dict[int, Dict[str, Any]]:
        if self.fail_live_check:
            raise RuntimeError("postgres unreachable")
        out: Dict[int, Dict[str, Any]] = {}
        for nid in note_ids:
            row = self.notes.get(int(nid))
            if row is not None:
                out[int(nid)] = {
                    "exists": True,
                    "is_locked": bool(row.get("is_locked", False)),
                    "tags": list(row.get("tags") or []),
                }
        return out


class FakeNotesMeili:
    def __init__(self) -> None:
        self.docs: Dict[str, Dict[str, Any]] = {}
        self.upsert_calls: List[List[str]] = []
        self.delete_calls: List[List[str]] = []

    def is_configured(self) -> bool:
        return True

    def upsert_documents(self, docs: List[Dict[str, Any]]) -> Tuple[bool, str]:
        ids = []
        for d in docs:
            did = str(d["id"])
            self.docs[did] = dict(d)
            ids.append(did)
        self.upsert_calls.append(ids)
        return True, "succeeded"

    def delete_documents(self, doc_ids: List[str]) -> Tuple[bool, str]:
        for did in doc_ids:
            self.docs.pop(str(did), None)
        self.delete_calls.append(list(doc_ids))
        return True, "succeeded"

    def list_document_ids(self, page_size: int = 1000) -> Tuple[bool, List[int], str]:
        return True, [int(k) for k in self.docs.keys()], ""

    def search(
        self,
        query: str,
        limit: int = 30,
        folder_path: Optional[str] = None,
    ) -> Tuple[bool, List[Dict[str, Any]], str]:
        q = (query or "").strip().lower()
        hits = []
        for d in self.docs.values():
            if folder_path and d.get("folder_path") != folder_path:
                continue
            hay = " ".join(
                [
                    str(d.get("title") or ""),
                    str(d.get("folder_path") or ""),
                    " ".join(d.get("tags") or []),
                    " ".join(d.get("headings") or []),
                    str(d.get("content") or ""),
                ]
            ).lower()
            if not q or q in hay:
                hits.append(dict(d))
        return True, hits[:limit], ""


class _DummyHandler:
    def __init__(
        self,
        method: str = "GET",
        body: Optional[Dict[str, Any]] = None,
        *,
        is_guest: bool = False,
        is_edge: bool = False,
        user_session: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.command = method
        self.is_guest = is_guest
        self.is_edge = is_edge
        self.user_session = user_session
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        self.headers = {"Content-Length": str(len(raw))}
        self.rfile = io.BytesIO(raw)
        self.wfile = io.BytesIO()
        self.status_code = 0

    def send_response(self, code: int) -> None:
        self.status_code = code

    def send_header(self, _k: str, _v: str) -> None:
        pass

    def end_headers(self) -> None:
        pass

    def json_body(self) -> Dict[str, Any]:
        return json.loads(self.wfile.getvalue().decode("utf-8"))


def test_preflight_blocks_sync_when_is_locked_missing(tmp_path):
    source = FakeHedgeDocSource(preflight_ok=False, preflight_msg="note.is_locked missing")
    source.notes[1] = {
        "note_id": 1,
        "is_locked": False,
        "folder_id": 10,
        "folder_path": "工作",
        "alias": "note-1",
        "title": "架构复盘",
        "content": "# 架构复盘\n正文",
        "tags": [],
        "created_at": "2026-11-01T00:00:00",
        "updated_at": "2026-11-28T00:00:00",
    }
    meili = FakeNotesMeili()
    svc = HedgeDocNotesService(db_path=str(tmp_path / "archive.db"), source=source, meili=meili)

    ok, res = svc.sync_notes()
    assert ok is False
    assert res["preflight_ok"] is False
    assert meili.docs == {}
    assert meili.upsert_calls == []


def test_three_tier_privacy_and_live_recheck_before_delivery(tmp_path):
    source = FakeHedgeDocSource()
    source.notes = {
        1: {
            "note_id": 1,
            "is_locked": False,
            "folder_id": 10,
            "folder_path": "工作/架构",
            "alias": "arch-1",
            "title": "普通工作笔记",
            "content": "# 架构设计\n## 缓存策略\nMeilisearch 选型记录",
            "tags": ["工作"],
            "created_at": "2026-11-01T00:00:00",
            "updated_at": "2026-11-28T00:00:00",
        },
        2: {
            "note_id": 2,
            "is_locked": False,
            "folder_id": 11,
            "folder_path": "个人资料",
            "alias": "personal-2",
            "title": "不引用个人复盘",
            "content": "Meilisearch 个人复盘，不要自动引用",
            "tags": ["不引用"],
            "created_at": "2026-11-01T00:00:00",
            "updated_at": "2026-11-28T00:00:00",
        },
        3: {
            "note_id": 3,
            "is_locked": True,
            "folder_id": 11,
            "folder_path": "个人资料",
            "alias": "locked-3",
            "title": "已锁定笔记",
            "content": "Meilisearch 机密内容",
            "tags": [],
            "created_at": "2026-11-01T00:00:00",
            "updated_at": "2026-11-28T00:00:00",
        },
        4: {
            "note_id": 4,
            "is_locked": False,
            "folder_id": 11,
            "folder_path": "个人资料",
            "alias": "noindex-4",
            "title": "不索引笔记",
            "content": "Meilisearch 排除索引",
            "tags": ["不索引"],
            "created_at": "2026-11-01T00:00:00",
            "updated_at": "2026-11-28T00:00:00",
        },
    }
    meili = FakeNotesMeili()
    svc = HedgeDocNotesService(db_path=str(tmp_path / "archive.db"), source=source, meili=meili)

    ok, stats = svc.sync_notes()
    assert ok is True
    assert stats["upserted"] == 2
    assert stats["excluded_count"] == 2
    assert sorted(meili.docs.keys()) == ["1", "2"]
    assert meili.docs["1"]["url"] == "https://md.maifeipin.com/n/arch-1"
    assert meili.docs["1"]["headings"] == ["架构设计", "缓存策略"]
    assert meili.docs["2"]["exclude_from_quote"] is True

    ok2, stats2 = svc.sync_notes()
    assert ok2 is True
    assert stats2["upserted"] == 0
    assert stats2["skipped_unchanged"] == 2

    owner_res = svc.search_notes(query="Meilisearch", purpose="search")
    assert [it["note_id"] for it in owner_res["items"]] == [1, 2]
    assert owner_res["items"][1]["exclude_from_quote"] is True

    quote_res = svc.search_notes(query="Meilisearch", purpose="quote")
    assert [it["note_id"] for it in quote_res["items"]] == [1]
    assert "content" in quote_res["items"][0]

    # Already-indexed note 1 gets locked before next sync -> immediately dropped & purged
    source.notes[1]["is_locked"] = True
    after_lock = svc.search_notes(query="Meilisearch", purpose="search")
    assert [it["note_id"] for it in after_lock["items"]] == [2]
    assert after_lock["purged_stale"] == 1
    assert "1" not in meili.docs

    # Already-indexed note 2 gets tagged 不索引 before next sync -> immediately dropped & purged
    source.notes[2]["tags"] = ["不引用", "不索引"]
    after_noindex = svc.search_notes(query="Meilisearch", purpose="search")
    assert after_noindex["items"] == []
    assert after_noindex["purged_stale"] == 1
    assert "2" not in meili.docs


def test_fail_closed_when_live_source_unreachable_and_manual_rules(tmp_path):
    source = FakeHedgeDocSource()
    source.notes[10] = {
        "note_id": 10,
        "is_locked": False,
        "folder_id": 1,
        "folder_path": "08读书笔记",
        "alias": "book-10",
        "title": "思考快与慢",
        "content": "系统1与系统2",
        "tags": [],
        "created_at": "2026-11-01T00:00:00",
        "updated_at": "2026-11-28T00:00:00",
    }
    meili = FakeNotesMeili()
    svc = HedgeDocNotesService(db_path=str(tmp_path / "archive.db"), source=source, meili=meili)
    ok, _ = svc.sync_notes(note_ids=[10])
    assert ok is True
    assert "10" in meili.docs

    source.fail_live_check = True
    fail_res = svc.search_notes(query="系统1", purpose="search")
    assert fail_res["items"] == []
    assert "error" in fail_res
    source.fail_live_check = False

    ok_r, r_res = svc.set_note_rules(10, exclude_from_quote=True)
    assert ok_r is True
    assert r_res["rule"]["exclude_from_quote"] is True
    assert len(svc.search_notes(query="系统1", purpose="search")["items"]) == 1
    assert svc.search_notes(query="系统1", purpose="quote")["items"] == []

    ok_r2, _ = svc.set_note_rules(10, exclude_from_index=True)
    assert ok_r2 is True
    assert "10" not in meili.docs
    assert svc.search_notes(query="系统1", purpose="search")["items"] == []


def test_kb_notes_routes_enforce_owner_only_auth(tmp_path):
    source = FakeHedgeDocSource(preflight_ok=False, preflight_msg="is_locked missing")
    meili = FakeNotesMeili()
    notes = HedgeDocNotesService(
        db_path=str(tmp_path / "archive.db"),
        config={"personal_kb": {"owners": ["owner_user"]}},
        source=source,
        meili=meili,
    )

    for method, url, body in [
        ("GET", "/api/v1/kb/notes?q=test", None),
        ("GET", "/api/v1/kb/notes/preflight", None),
        ("POST", "/api/v1/kb/notes/sync", {}),
        ("POST", "/api/v1/kb/notes/10/rules", {"exclude_from_quote": True}),
    ]:
        h = _DummyHandler(method=method, body=body, user_session={"username": "other_user"})
        parsed = urlparse(url)
        if parsed.path == "/api/v1/kb/notes":
            kb_routes.handle_get_notes(h, parsed, notes)
        else:
            kb_routes.handle_notes_sub_dispatch(h, parsed, notes)
        assert h.status_code == 403

    h_pre = _DummyHandler(method="GET", user_session={"username": "owner_user"})
    kb_routes.handle_notes_sub_dispatch(h_pre, urlparse("/api/v1/kb/notes/preflight"), notes)
    assert h_pre.status_code == 200
    assert h_pre.json_body()["preflight_ok"] is False

    h_sync = _DummyHandler(method="POST", body={}, user_session={"username": "owner_user"})
    kb_routes.handle_notes_sub_dispatch(h_sync, urlparse("/api/v1/kb/notes/sync"), notes)
    assert h_sync.status_code == 412


def test_extract_markdown_headings_ignores_code_fences():
    md = "# 顶层标题\n```bash\n# shell comment\n```\n## 二级标题\n### 三级标题\n#### 四级忽略"
    assert extract_markdown_headings(md) == ["顶层标题", "二级标题", "三级标题"]


def test_get_note_for_quote_rechecks_live_privacy_and_purges_locked(tmp_path):
    source = FakeHedgeDocSource()
    source.notes[101] = {
        "note_id": 101,
        "is_locked": False,
        "folder_id": 1,
        "folder_path": "工作",
        "alias": "q-101",
        "title": "可引用笔记",
        "content": "实时引用正文内容",
        "tags": ["工作"],
        "created_at": "2026-11-01T00:00:00",
        "updated_at": "2026-11-28T00:00:00",
    }
    meili = FakeNotesMeili()
    svc = HedgeDocNotesService(
        db_path=str(tmp_path / "archive.db"),
        config={"personal_kb": {"owners": ["owner_user"]}},
        source=source,
        meili=meili,
    )
    ok_sync, _ = svc.sync_notes(note_ids=[101])
    assert ok_sync is True

    # 1. Allowed note returns live content
    ok_q, res_q = svc.get_note_for_quote(101)
    assert ok_q is True
    assert res_q["note"]["content"] == "实时引用正文内容"

    # 2. Note gets tagged 不引用 -> quote endpoint rejects with 403
    source.notes[101]["tags"] = ["工作", "不引用"]
    h_q = _DummyHandler(method="GET", user_session={"username": "owner_user"})
    kb_routes.handle_notes_sub_dispatch(h_q, urlparse("/api/v1/kb/notes/101/quote"), svc)
    assert h_q.status_code == 403
    assert h_q.json_body()["code"] == "NOTE_EXCLUDED_FROM_QUOTE"

    # 3. Note gets locked -> quote endpoint rejects with 403 AND purges Meilisearch doc
    source.notes[101]["tags"] = ["工作"]
    source.notes[101]["is_locked"] = True
    h_q2 = _DummyHandler(method="GET", user_session={"username": "owner_user"})
    kb_routes.handle_notes_sub_dispatch(h_q2, urlparse("/api/v1/kb/notes/101/quote"), svc)
    assert h_q2.status_code == 403
    assert h_q2.json_body()["code"] == "NOTE_EXCLUDED_FROM_INDEX"
    assert "101" not in meili.docs


def test_full_sync_purges_stray_meili_doc_not_in_local_sync_state(tmp_path):
    """即使先前 upsert 超时迟到成功（本地 kb_notes_sync_state 无记录），全量对账仍会按 Meili 实际 ID 清理。"""
    source = FakeHedgeDocSource()
    source.notes[201] = {
        "note_id": 201,
        "is_locked": True,  # 已上锁，但 Meilisearch 里残留了迟到写入的旧文档
        "folder_id": 1,
        "folder_path": "个人资料",
        "alias": "stray-201",
        "title": "迟到写入的锁定笔记",
        "content": "不应残留",
        "tags": [],
        "created_at": "2026-11-01T00:00:00",
        "updated_at": "2026-11-28T00:00:00",
    }
    meili = FakeNotesMeili()
    # 模拟迟到成功写入 Meilisearch 的文档（kb_notes_sync_state 中完全没有 201 和 999）
    meili.docs["201"] = {"id": "201", "note_id": 201, "title": "stray"}
    meili.docs["999"] = {"id": "999", "note_id": 999, "title": "deleted_orphan"}

    svc = HedgeDocNotesService(db_path=str(tmp_path / "archive.db"), source=source, meili=meili)
    ok, stats = svc.sync_notes()
    assert ok is True
    assert stats["deleted"] == 2
    assert "201" not in meili.docs
    assert "999" not in meili.docs


def test_pre_write_recheck_blocks_sync_from_reindexing_newly_locked_note(tmp_path):
    """抓取后、写入前笔记被上锁或打不索引时，提交前二次复核必须阻止写回并触发删除。"""

    class RaceHedgeDocSource(FakeHedgeDocSource):
        def fetch_live_statuses(self, note_ids: Sequence[int]) -> Dict[int, Dict[str, Any]]:
            # 模拟在 fetch_active_notes 之后、upsert 之前，笔记 301 刚刚被上锁
            self.notes[301]["is_locked"] = True
            return super().fetch_live_statuses(note_ids)

    source = RaceHedgeDocSource()
    source.notes[301] = {
        "note_id": 301,
        "is_locked": False,
        "folder_id": 1,
        "folder_path": "工作",
        "alias": "race-301",
        "title": "并发上锁测试",
        "content": "敏感内容",
        "tags": [],
        "created_at": "2026-11-01T00:00:00",
        "updated_at": "2026-11-28T00:00:00",
    }
    meili = FakeNotesMeili()
    svc = HedgeDocNotesService(db_path=str(tmp_path / "archive.db"), source=source, meili=meili)

    ok, stats = svc.sync_notes()
    assert ok is True
    assert stats["upserted"] == 0
    assert "301" not in meili.docs


def test_validate_gemini_only_model_rejects_domestic_and_non_google_relay_endpoints(tmp_path):
    cfg = {
        "llm": {
            "schema_version": 2,
            "endpoints": {
                "google-official": {
                    "provider": "gemini_native",
                    "protocol": "gemini_generate_content",
                    "base_url": "",
                    "credential_ref": "GEMINI_API_KEY",
                },
                "google-openai-compat": {
                    "provider": "openai",
                    "protocol": "openai_chat_completions",
                    "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                    "credential_ref": "GEMINI_API_KEY",
                },
                "third-party-relay": {
                    "provider": "openai",
                    "protocol": "openai_chat_completions",
                    "base_url": "https://relay.example.com/v1",
                    "credential_ref": "RELAY_API_KEY",
                },
                "insecure-http": {
                    "provider": "openai",
                    "protocol": "openai_chat_completions",
                    "base_url": "http://generativelanguage.googleapis.com/v1beta/openai",
                    "credential_ref": "GEMINI_API_KEY",
                },
                "domestic-ark": {
                    "provider": "ark",
                    "protocol": "openai_chat_completions",
                    "base_url": "https://ark.cn-beijing.volces.com/api/v3",
                    "credential_ref": "ARK_API_KEY",
                },
            },
            "models": {
                "gemini-flash": {"model": "gemini-2.5-flash", "endpoint_ref": "google-official"},
                "gemini-compat": {"model": "gemini-2.5-flash", "endpoint_ref": "google-openai-compat"},
                "gemini-relay": {"model": "gemini-2.5-flash", "endpoint_ref": "third-party-relay"},
                "gemini-http": {"model": "gemini-2.5-flash", "endpoint_ref": "insecure-http"},
                "doubao-pro": {"model": "doubao-pro", "endpoint_ref": "domestic-ark"},
            },
        }
    }
    ok1, m1, _ = validate_gemini_only_model("gemini-flash", cfg)
    assert ok1 is True and m1 == "gemini-2.5-flash"

    ok2, m2, _ = validate_gemini_only_model("gemini-compat", cfg)
    assert ok2 is True and m2 == "gemini-2.5-flash"

    # gemini-* 别名绑定非 Google 中转、HTTP、国内渠道或未知别名必须全部拒绝
    for bad_alias in ("gemini-relay", "gemini-http", "doubao-pro", "unknown-gemini"):
        ok_bad, _, err = validate_gemini_only_model(bad_alias, cfg)
        assert ok_bad is False, f"expected reject for {bad_alias}"
        assert "安全策略拒绝" in err

    # 验证 enrich_high_value_notes 使用 gemini-relay 时直接拒绝且调用次数为 0
    source = FakeHedgeDocSource()
    source.notes[501] = {
        "note_id": 501,
        "is_locked": False,
        "folder_id": 1,
        "folder_path": "工作",
        "alias": "relay-501",
        "title": "敏感工作笔记",
        "content": "绝不能发送到第三方中转端点的私有内容。",
        "tags": [],
        "created_at": "2026-11-01T00:00:00",
        "updated_at": "2026-11-28T00:00:00",
    }
    calls = []
    svc = HedgeDocNotesService(
        db_path=str(tmp_path / "archive.db"),
        config=cfg,
        source=source,
        meili=FakeNotesMeili(),
        enrich_model="gemini-relay",
        enrich_fn=lambda note, alias: calls.append((note["note_id"], alias)),
    )
    ok_e, res_e = svc.enrich_high_value_notes(batch_limit=5)
    assert ok_e is False
    assert "安全策略拒绝" in res_e["error"]
    assert calls == []


def test_gemini_enrichment_high_value_only_skips_locked_and_caches(tmp_path):
    source = FakeHedgeDocSource()
    source.notes = {
        401: {
            "note_id": 401,
            "is_locked": False,
            "folder_id": 1,
            "folder_path": "工作/架构",
            "alias": "hv-401",
            "title": "分布式事务复盘",
            "content": "两阶段提交与补偿取消在跨网 WebSocket 场景下的实践复盘记录。",
            "tags": ["工作"],
            "created_at": "2026-11-01T00:00:00",
            "updated_at": "2026-11-28T00:00:00",
        },
        402: {
            "note_id": 402,
            "is_locked": True,
            "folder_id": 2,
            "folder_path": "个人资料",
            "alias": "hv-locked-402",
            "title": "锁定私人记录",
            "content": "这段锁定内容绝不能发给任何大模型。",
            "tags": [],
            "created_at": "2026-11-01T00:00:00",
            "updated_at": "2026-11-28T00:00:00",
        },
        403: {
            "note_id": 403,
            "is_locked": False,
            "folder_id": 3,
            "folder_path": "06小学数学",
            "alias": "low-403",
            "title": "小学数学公式",
            "content": "三角形面积等于底乘高除以二，低价值旧笔记跳过提炼。",
            "tags": [],
            "created_at": "2026-11-01T00:00:00",
            "updated_at": "2026-11-28T00:00:00",
        },
    }
    meili = FakeNotesMeili()
    called_ids: List[int] = []

    def fake_gemini(raw_note: Dict[str, Any], _alias: str) -> Dict[str, Any]:
        called_ids.append(int(raw_note["note_id"]))
        return {
            "ai_tags": ["分布式架构", "2PC", "00a2ca", "12345"],
            "ai_keywords": ["两阶段提交", "补偿取消", "WebSocket"],
            "ai_summary": "总结了跨公网 WebSocket 场景下两阶段提交与补偿取消的工程实践。",
        }

    svc = HedgeDocNotesService(
        db_path=str(tmp_path / "archive.db"),
        config={
            "llm": {
                "models": {
                    "gemini-flash": {
                        "driver": "gemini_native",
                        "model": "gemini-2.5-flash",
                    }
                }
            }
        },
        source=source,
        meili=meili,
        enrich_model="gemini-flash",
        enrich_fn=fake_gemini,
    )

    ok, res = svc.enrich_high_value_notes(batch_limit=10)
    assert ok is True
    assert called_ids == [401]
    assert res["enriched"] == 1
    assert res["skipped_excluded"] == 1
    assert res["skipped_non_high_value"] == 1
    assert meili.docs["401"]["ai_tags"] == ["分布式架构", "2PC"]
    assert "两阶段提交" in meili.docs["401"]["ai_keywords"]
    assert meili.docs["401"]["ai_summary"].startswith("总结了")

    # Second run hits (note_id, content_hash) cache -> 0 Gemini calls
    ok2, res2 = svc.enrich_high_value_notes(batch_limit=10)
    assert ok2 is True
    assert called_ids == [401]
    assert res2["enriched"] == 0
    assert res2["skipped_cached"] == 1


def test_gemini_enrichment_discards_response_if_note_locked_during_inflight_call(tmp_path):
    """等待 Gemini 响应期间笔记被上锁或排除时，必须丢弃失效响应、不写入 kb_note_enrichment。"""
    source = FakeHedgeDocSource()
    source.notes[601] = {
        "note_id": 601,
        "is_locked": False,
        "folder_id": 1,
        "folder_path": "工作",
        "alias": "inflight-601",
        "title": "中途上锁测试",
        "content": "正在提炼过程中用户对这篇笔记点了上锁。",
        "tags": [],
        "created_at": "2026-11-01T00:00:00",
        "updated_at": "2026-11-28T00:00:00",
    }

    def fake_gemini_with_midflight_lock(raw_note: Dict[str, Any], _alias: str) -> Dict[str, Any]:
        # 模拟等待 Gemini 返回期间，笔记在源库被上锁
        source.notes[601]["is_locked"] = True
        return {
            "ai_tags": ["不应落库"],
            "ai_keywords": ["不应落库"],
            "ai_summary": "这条摘要绝不能写入 kb_note_enrichment。",
        }

    svc = HedgeDocNotesService(
        db_path=str(tmp_path / "archive.db"),
        config={
            "llm": {
                "models": {
                    "gemini-flash": {"driver": "gemini_native", "model": "gemini-2.5-flash"}
                }
            }
        },
        source=source,
        meili=FakeNotesMeili(),
        enrich_model="gemini-flash",
        enrich_fn=fake_gemini_with_midflight_lock,
    )

    ok, res = svc.enrich_high_value_notes(batch_limit=5)
    assert ok is True
    assert res["enriched"] == 0
    assert svc._get_enrichments([601]) == {}


def test_sdk_overridden_or_unreadable_outbound_url_is_rejected_with_zero_calls(tmp_path):
    """配置合规但 google-genai SDK 实际出站地址被覆盖或无法读取时，必须拒绝且发送次数为 0。"""
    from types import SimpleNamespace

    cfg = {
        "llm": {
            "schema_version": 2,
            "endpoints": {
                "google-official": {
                    "provider": "gemini_native",
                    "protocol": "gemini_generate_content",
                    "base_url": "",
                    "credential_ref": "GEMINI_API_KEY",
                }
            },
            "models": {
                "gemini-flash": {"model": "gemini-2.5-flash", "endpoint_ref": "google-official"}
            },
        }
    }

    source = FakeHedgeDocSource()
    source.notes[701] = {
        "note_id": 701,
        "is_locked": False,
        "folder_id": 1,
        "folder_path": "工作",
        "alias": "sdk-701",
        "title": "SDK 出站覆盖测试",
        "content": "即使配置合规，SDK 实际地址被覆写到第三方中转也必须拦截。",
        "tags": [],
        "created_at": "2026-11-01T00:00:00",
        "updated_at": "2026-11-28T00:00:00",
    }

    # Case 1: google-genai internal _api_client._http_options.base_url overridden to third-party relay
    overridden_invoker = SimpleNamespace(
        provider="gemini_native",
        client=SimpleNamespace(
            _api_client=SimpleNamespace(
                _http_options=SimpleNamespace(base_url="https://relay.example.com")
            )
        ),
    )
    ok_ov, _, err_ov = validate_gemini_only_model("gemini-flash", cfg, invoker=overridden_invoker)
    assert ok_ov is False and "安全策略拒绝" in err_ov

    # Case 2: SDK client does not expose any readable outbound URL -> Fail-Closed reject
    opaque_invoker = SimpleNamespace(provider="gemini_native", client=SimpleNamespace())
    ok_op, _, err_op = validate_gemini_only_model("gemini-flash", cfg, invoker=opaque_invoker)
    assert ok_op is False and "无法确认" in err_op

    # Case 3: End-to-end call through HedgeDocNotesService._call_gemini_enrich -> 0 gateway invocations
    gateway_calls = []

    class FakeGateway:
        def invoke_sync(self, *args, **kwargs):
            gateway_calls.append((args, kwargs))
            return {"content": '{"ai_tags":["不应调用"],"ai_keywords":["x"],"ai_summary":"x"}'}

    class FakeRouter:
        def __init__(self, inv):
            from lite_agent.core.model_endpoint import normalize_llm_config
            self.endpoints, self.models, _ = normalize_llm_config(cfg["llm"])
            self._inv = inv

        def get_invoker(self, _alias, timeout=60.0):
            return self._inv

        def get_driver(self, _alias):
            return "gemini_native"

    for bad_inv in (overridden_invoker, opaque_invoker):
        svc = HedgeDocNotesService(
            db_path=str(tmp_path / "archive.db"),
            config=cfg,
            source=source,
            meili=FakeNotesMeili(),
            gateway=FakeGateway(),
            router=FakeRouter(bad_inv),
            enrich_model="gemini-flash",
        )
        ok, res = svc.enrich_high_value_notes(batch_limit=5)
        assert ok is True
        assert res["enriched"] == 0
        assert res["failed"] == 1
        assert gateway_calls == []


def test_notes_meili_client_task_wait_config_and_backoff(monkeypatch):
    from lite_agent.features.content_ops import hedgedoc_notes as hn

    c_default = hn.NotesMeiliClient(config={"meilisearch": {"url": "http://127.0.0.1:7700"}})
    assert c_default.task_wait_seconds == 90.0

    c_cfg = hn.NotesMeiliClient(
        config={"meilisearch": {"url": "http://127.0.0.1:7700", "task_wait_seconds": 120}}
    )
    assert c_cfg.task_wait_seconds == 120.0

    for bad_val in ("bad", "inf", "-inf", "1e309", "nan", float("inf"), float("nan"), True, False, 0, -5, 10**400):
        c_invalid = hn.NotesMeiliClient(
            config={"meilisearch": {"url": "http://127.0.0.1:7700", "task_wait_seconds": bad_val}}
        )
        assert c_invalid.task_wait_seconds == 90.0, f"failed to reject config task_wait_seconds={bad_val!r}"
        c_invalid_arg = hn.NotesMeiliClient(
            config={"meilisearch": {"url": "http://127.0.0.1:7700"}},
            task_wait_seconds=bad_val,  # type: ignore[arg-type]
        )
        assert c_invalid_arg.task_wait_seconds == 90.0, f"failed to reject arg task_wait_seconds={bad_val!r}"

    c_explicit = hn.NotesMeiliClient(
        config={"meilisearch": {"url": "http://127.0.0.1:7700", "task_wait_seconds": 120}},
        task_wait_seconds=15.0,
    )
    assert c_explicit.task_wait_seconds == 15.0

    # Verify progressive polling backoff caps at 1.0s and eventually succeeds
    statuses = iter(["enqueued", "processing", "processing", "processing", "processing", "processing", "succeeded"])
    sleeps = []
    now = [100.0]

    def fake_monotonic():
        return now[0]

    def fake_sleep(sec):
        sleeps.append(round(sec, 3))
        now[0] += sec

    monkeypatch.setattr(hn.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(hn.time, "sleep", fake_sleep)
    monkeypatch.setattr(c_explicit, "_request_json", lambda m, p: (True, {"status": next(statuses)}))

    ok, detail = c_explicit.wait_for_task(165602)
    assert ok is True
    assert detail == "succeeded"
    assert sleeps == [0.08, 0.16, 0.32, 0.64, 1.0, 1.0]

    # Verify timeout when task stays enqueued past deadline
    sleeps.clear()
    now[0] = 200.0
    c_short = hn.NotesMeiliClient(
        config={"meilisearch": {"url": "http://127.0.0.1:7700"}},
        task_wait_seconds=1.0,
    )
    monkeypatch.setattr(c_short, "_request_json", lambda m, p: (True, {"status": "enqueued"}))
    ok_to, detail_to = c_short.wait_for_task(165603)
    assert ok_to is False
    assert detail_to == "task_timeout"
    assert sum(sleeps) <= 1.001

"""Multi-tenant org scope guardrails, org-qualified MCP/A2A disambiguation, scope-fingerprinted sessions,
and ephemeral one-shot session cleanup."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
import respx
from sqlalchemy import text

from nox_api.ai import runtime
from nox_api.ai.agents import cowriter
from nox_api.ai.agents import sightings as sightings_agent
from nox_api.ai.tools.knowledge import get_jira_issue
from nox_api.core.config import settings
from nox_api.db.database import AsyncSessionLocal
from nox_api.db.models import (
    ExternalLink,
    InterfaceType,
    KnowledgeBase,
    Membership,
    Mission,
    MissionStage,
    Org,
    OrgInterfaceContract,
    Role,
    SourceMonitor,
    User,
)
from nox_api.interop import a2a
from nox_api.main import app
from nox_api.missions.create import start_mission
from nox_api.services import search
from nox_api.services.local_storage import (
    clear_kb_checkpoints,
    save_checkpoint_json,
    upload_content,
)
from nox_api.services.scope import ScopedContext, ScopeError

from .ai_fakes import FakeLlm, call, request_text, use_fake
from .ai_fakes import text as llm_text
from .test_ai_ask import _events
from .test_mcp import HEADERS as MCP_HEADERS
from .test_mcp import lifespan_running
from .test_missions import _client

BASE = "https://example.atlassian.net"


def _jira_issue_json(key: str, summary: str = "Issue summary") -> dict:
    return {
        "key": key,
        "fields": {
            "summary": summary,
            "status": {"name": "To Do"},
            "issuetype": {"name": "Task"},
            "description": {
                "type": "doc",
                "version": 1,
                "content": [{"type": "paragraph", "content": [{"type": "text", "text": f"Details for {key}"}]}],
            },
        },
    }


async def _adk_session_count() -> int:
    async with AsyncSessionLocal() as db:
        exists = (
            await db.execute(text("SELECT to_regclass('adk.sessions')"))
        ).scalar()
        if not exists:
            return 0
        return int((await db.execute(text("SELECT count(*) FROM adk.sessions"))).scalar() or 0)


async def _mcp_rpc(
    method: str,
    params: dict | None = None,
    token: str | None = None,
    role: str | None = None,
    org: str | None = None,
) -> httpx.Response:
    headers = {
        **MCP_HEADERS,
        **({"Authorization": f"Bearer {token}"} if token else {}),
        **({"X-Nox-Role": role} if role else {}),
        **({"X-Nox-Org": org} if org else {}),
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        return await c.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": method, **({"params": params} if params else {})},
        )


async def _mcp_tool(name: str, token: str, *, org_header: str | None = None, **args) -> dict:
    res = (await _mcp_rpc("tools/call", {"name": name, "arguments": args}, token, org=org_header)).json()["result"]
    body = res.get("structuredContent")
    if body is None:
        body = json.loads(res["content"][0]["text"]) if not res.get("isError") else {"error": res["content"][0]["text"]}
    return {**body, "_isError": res.get("isError", False)}


async def _a2a_send(
    prompt: str,
    token: str,
    *,
    context_id: str | None = None,
    role: str | None = None,
    org: str | None = None,
) -> httpx.Response:
    msg: dict = {"role": "user", "messageId": uuid.uuid4().hex, "parts": [{"kind": "text", "text": prompt}]}
    if context_id:
        msg["contextId"] = context_id
    body = {"jsonrpc": "2.0", "id": "1", "method": "message/send", "params": {"message": msg}}
    headers = {
        "Authorization": f"Bearer {token}",
        **({"X-Nox-Role": role} if role else {}),
        **({"X-Nox-Org": org} if org else {}),
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        return await c.post(a2a.PATH, json=body, headers=headers)


# ── 1. Multi-tenant Jira project guardrails ─────────────────────────────────


async def test_jira_guardrails_derived_per_org_and_fail_closed_when_global_blank(db_clean, fake_nox, monkeypatch):
    """Acceptance Criterion 1: Jira AI tool, search by key, issue read, link, create, and mission import
    enforce derived org Jira projects and fail closed even when JIRA_ALLOWED_PROJECTS is blank."""
    monkeypatch.setattr(settings, "ATLASSIAN_BASE_URL", BASE)
    monkeypatch.setattr(settings, "ATLASSIAN_EMAIL", "nox@example.com")
    monkeypatch.setattr(settings, "JIRA_API_TOKEN", "tok")
    monkeypatch.setattr(settings, "JIRA_ALLOWED_PROJECTS", "")  # blank global allowlist must still fail closed!
    monkeypatch.setattr(settings, "JIRA_DEFAULT_PROJECT", "")

    # Org A (root + sub-team with Jira source PROJA + existing linked ticket LINKA-9)
    async with _client("engineering", email="alice@example.com") as alice:
        org_a = (await alice.post("/api/v1/orgs", json={"name": "Org A", "slug": "org-a"})).json()
        sub_a = (await alice.post("/api/v1/orgs", json={"name": "Sub A", "slug": "sub-a", "parent_org_id": org_a["id"]})).json()
    # Org B (with SourceMonitor for PROJB)
    async with _client("engineering", email="bob@example.com") as bob:
        org_b = (await bob.post("/api/v1/orgs", json={"name": "Org B", "slug": "org-b"})).json()
    # Org C (no Jira sources, no linked tickets)
    async with _client("engineering", email="carol@example.com") as carol:
        org_c = (await carol.post("/api/v1/orgs", json={"name": "Org C", "slug": "org-c"})).json()

    async with AsyncSessionLocal() as db:
        kb_a = KnowledgeBase(
            org_id=uuid.UUID(sub_a["id"]),
            app_name="app-a",
            source_urls=[{"type": "jira", "url": f"{BASE}/jira/projects/PROJA"}],
        )
        kb_b = KnowledgeBase(org_id=uuid.UUID(org_b["id"]), app_name="app-b", source_urls=[])
        kb_c = KnowledgeBase(org_id=uuid.UUID(org_c["id"]), app_name="app-c", source_urls=[])
        db.add_all([kb_a, kb_b, kb_c])
        await db.flush()
        db.add(SourceMonitor(kb_id=kb_b.id, source_type="jira", repo_url=f"{BASE}/jira/projects/PROJB"))
        # Existing linked ticket in Org A root grants LINKA in Org A's tree
        seed_mission = Mission(
            number=900,
            org_id=uuid.UUID(org_a["id"]),
            primary_kb_id=kb_a.id,
            title="Seed",
            prompt="Seed",
            stage=MissionStage.business,
            created_as_role=Role.business,
        )
        db.add(seed_mission)
        await db.flush()
        db.add(ExternalLink(mission_id=seed_mission.id, system="jira", external_id="LINKA-9", primary=True, state={}))
        await db.commit()
        kb_a_id, kb_c_id = str(kb_a.id), str(kb_c.id)

    with respx.mock(assert_all_called=False) as router:
        router.route(host="test").pass_through()
        for key in ("PROJA-1", "LINKA-9", "PROJB-1"):
            router.get(url__regex=rf"{BASE}/rest/api/3/issue/{key}(\?.*)?$").mock(
                return_value=httpx.Response(200, json=_jira_issue_json(key))
            )
            router.post(f"{BASE}/rest/api/3/issue/{key}/remotelink").mock(return_value=httpx.Response(201, json={"id": 1}))
        router.get(url__regex=rf"{BASE}/rest/api/3/search/jql.*").mock(
            return_value=httpx.Response(200, json={"issues": [_jira_issue_json("PROJA-1")]})
        )
        router.post(f"{BASE}/rest/api/3/issue").mock(
            return_value=httpx.Response(201, json={"id": "1", "key": "PROJA-1", "self": "..."})
        )

        # 1a. Direct AI tool get_jira_issue: reads session state, fails closed when empty or outside org
        res_empty = await get_jira_issue("PROJA-1", ScopedContext(state={}))
        assert "No Jira projects are allowed" in res_empty["error"]
        res_cross = await get_jira_issue("PROJB-1", ScopedContext(state={"jira_projects": ["PROJA"]}))
        assert "PROJA only" in res_cross["error"]
        res_ok = await get_jira_issue("PROJA-1", ScopedContext(state={"jira_projects": ["PROJA"]}))
        assert res_ok["key"] == "PROJA-1"

        # 1b. REST search (key + text) and issue read: Alice (Org A) vs Carol (Org C)
        async with _client("developer", email="alice@example.com") as alice:
            assert (await alice.get("/api/v1/integrations/jira/search?q=PROJB-1")).status_code == 403
            assert (await alice.get("/api/v1/integrations/jira/issues/PROJB-1")).status_code == 403
            assert (await alice.get("/api/v1/integrations/jira/search?q=PROJA-1")).status_code == 200
            assert (await alice.get("/api/v1/integrations/jira/issues/LINKA-9")).status_code == 200

            # Mission creation with cross-org jiraKey fails closed with 403
            bad_import = await alice.post("/api/v1/missions", json={"prompt": "Import B", "appIds": [kb_a_id], "jiraKey": "PROJB-1"})
            assert bad_import.status_code == 403

            # Mission link & create enforce org's derived projects
            m_a = (await alice.post("/api/v1/missions", json={"prompt": "Org A task", "appIds": [kb_a_id]})).json()
            assert (await alice.post(f"/api/v1/missions/{m_a['key']}/jira/link", json={"issueKey": "PROJB-1"})).status_code == 403
            assert (await alice.post(f"/api/v1/missions/{m_a['key']}/jira/create", json={"project": "PROJB"})).status_code == 403
            assert (await alice.post(f"/api/v1/missions/{m_a['key']}/jira/link", json={"issueKey": "PROJA-1"})).status_code == 200

        # Org C has zero Jira projects: every Jira route fails closed even with blank global allowlist
        async with _client("developer", email="carol@example.com") as carol:
            assert (await carol.get("/api/v1/integrations/jira/search?q=PROJA-1")).status_code == 403
            assert (await carol.get("/api/v1/integrations/jira/search?q=refund")).status_code == 403
            assert (await carol.get("/api/v1/integrations/jira/issues/PROJA-1")).status_code == 403
            assert (await carol.post("/api/v1/missions", json={"prompt": "Import A", "appIds": [kb_c_id], "jiraKey": "PROJA-1"})).status_code == 403
            m_c = (await carol.post("/api/v1/missions", json={"prompt": "Org C task", "appIds": [kb_c_id]})).json()
            assert (await carol.post(f"/api/v1/missions/{m_c['key']}/jira/link", json={"issueKey": "PROJA-1"})).status_code == 403
            assert (await carol.post(f"/api/v1/missions/{m_c['key']}/jira/create", json={"project": "PROJA"})).status_code == 403

        # 1c. Global allowlist intersection: restricting JIRA_ALLOWED_PROJECTS to PROJA blocks LINKA-9 in Org A
        monkeypatch.setattr(settings, "JIRA_ALLOWED_PROJECTS", "PROJA")
        async with _client("developer", email="alice@example.com") as alice:
            assert (await alice.get("/api/v1/integrations/jira/issues/LINKA-9")).status_code == 403
            assert (await alice.get("/api/v1/integrations/jira/issues/PROJA-1")).status_code == 200

        # 1d. Direct start_mission call also rejects disallowed jira_key
        async with AsyncSessionLocal() as db:
            alice_user = (await db.execute(text("SELECT id FROM users WHERE email = 'alice@example.com'"))).scalar()
            user = await db.get(User, alice_user)
            kb_obj = await db.get(KnowledgeBase, uuid.UUID(kb_a_id))
            from nox_api.core.auth import Actor

            with pytest.raises(ScopeError) as exc:
                await start_mission(db, Actor(user=user, role=Role.developer), prompt="Direct", kbs=[kb_obj], jira_key="PROJB-1")
            assert exc.value.status == 403


async def test_ai_agents_pass_org_jira_projects_to_tool_context(db_clean, monkeypatch):
    """Requirement 3: Ask, Co-writer, Drafter, and Sightings enforce active org's jira_projects via ToolContext."""
    monkeypatch.setattr(settings, "ATLASSIAN_BASE_URL", BASE)
    monkeypatch.setattr(settings, "ATLASSIAN_EMAIL", "nox@example.com")
    monkeypatch.setattr(settings, "JIRA_API_TOKEN", "tok")
    monkeypatch.setattr(settings, "JIRA_ALLOWED_PROJECTS", "")

    async with _client("engineering", email="lead@example.com") as lead:
        org = (await lead.post("/api/v1/orgs", json={"name": "Acme", "slug": "acme"})).json()
    async with AsyncSessionLocal() as db:
        kb = KnowledgeBase(
            org_id=uuid.UUID(org["id"]),
            app_name="orders",
            source_urls=[{"type": "jira", "url": f"{BASE}/jira/projects/PROJA"}],
        )
        db.add(kb)
        await db.commit()
        kb_id = str(kb.id)

    with respx.mock(assert_all_called=False) as router:
        router.route(host="test").pass_through()
        router.get(url__regex=rf"{BASE}/rest/api/3/issue/PROJA-5(\?.*)?$").mock(
            return_value=httpx.Response(200, json=_jira_issue_json("PROJA-5", "Allowed ticket"))
        )
        router.get(url__regex=rf"{BASE}/rest/api/3/issue/PROJB-5(\?.*)?$").mock(
            return_value=httpx.Response(200, json=_jira_issue_json("PROJB-5", "Foreign secret ticket"))
        )

        # Ask agent
        fake = use_fake(monkeypatch, FakeLlm(script=[
            call("get_jira_issue", key="PROJB-5"),
            call("get_jira_issue", key="PROJA-5"),
            llm_text("Checked Jira."),
        ]))
        async with _client("developer", email="lead@example.com") as dev:
            r = await dev.post(f"/api/v1/kb/{kb_id}/ask", json={"question": "Check PROJB-5 and PROJA-5"})
        assert r.status_code == 200
        seen = request_text(fake.requests[-1])
        assert "PROJA only" in seen
        assert "Allowed ticket" in seen
        assert "Foreign secret ticket" not in seen

        # Drafter & Co-writer & Sightings receive jira_projects in session state
        mission_stub = Mission(
            id=uuid.uuid4(),
            number=1,
            org_id=uuid.UUID(org["id"]),
            title="T",
            prompt="P",
            stage=MissionStage.developer,
            created_as_role=Role.developer,
        )
        fake_draft = use_fake(monkeypatch, FakeLlm(script=[
            call("get_jira_issue", key="PROJB-5"),
            llm_text("# Build spec: T\n"),
        ]))
        await cowriter.draft(mission_stub, Role.developer, upstream={}, context="", apps={"orders": kb_id}, jira_projects=["PROJA"])
        assert "PROJA only" in request_text(fake_draft.requests[-1])

        fake_scout = use_fake(monkeypatch, FakeLlm(script=[
            call("get_jira_issue", key="PROJB-5"),
            llm_text('{"candidates": []}'),
        ]))
        await sightings_agent.scout(Role.developer, "orders", {"orders": kb_id}, "digest", focus=[], jira_projects=["PROJA"])
        assert "PROJA only" in request_text(fake_scout.requests[-1])


# ── 2. Ask & CLI chat root org tree isolation ───────────────────────────────


async def test_ask_and_chat_isolate_to_target_root_org_tree(db_clean, monkeypatch):
    """Acceptance Criterion 2: Asking 'who else uses this?' on an app in Org A returns zero pages,
    code matches, or interface contracts from Org B even when the caller belongs to both orgs."""
    monkeypatch.setattr(search, "embeddings_on", lambda: False)

    async with _client("engineering", email="dual@example.com") as dual:
        org_a = (await dual.post("/api/v1/orgs", json={"name": "Org A", "slug": "org-a"})).json()
        sub_a = (await dual.post("/api/v1/orgs", json={"name": "Payments", "slug": "payments-a", "parent_org_id": org_a["id"]})).json()
        org_b = (await dual.post("/api/v1/orgs", json={"name": "Org B", "slug": "org-b"})).json()

    async with AsyncSessionLocal() as db:
        kb_a1 = KnowledgeBase(org_id=uuid.UUID(org_a["id"]), app_name="refunds-service", source_urls=[])
        kb_a2 = KnowledgeBase(org_id=uuid.UUID(sub_a["id"]), app_name="orders-api", source_urls=[])
        kb_b = KnowledgeBase(org_id=uuid.UUID(org_b["id"]), app_name="secret-b", source_urls=[])
        db.add_all([kb_a1, kb_a2, kb_b])
        await db.flush()
        db.add_all([
            OrgInterfaceContract(
                org_id=kb_a2.org_id, kb_id=kb_a2.id, app_name="orders-api",
                interface_type=InterfaceType.event_topic, identifier="order.refunded",
                page_path="events.md", description="Org A consumer",
            ),
            OrgInterfaceContract(
                org_id=kb_b.org_id, kb_id=kb_b.id, app_name="secret-b",
                interface_type=InterfaceType.event_topic, identifier="order.refunded",
                page_path="events.md", description="Org B confidential consumer",
            ),
        ])
        await db.commit()
        ids = (str(kb_a1.id), str(kb_a2.id), str(kb_b.id))

    try:
        save_checkpoint_json(ids[0], "compiled_files.json", {"overview.md": "# Refunds\nEmits order.refunded.\n"})
        save_checkpoint_json(ids[1], "compiled_files.json", {"events.md": "# Orders\nConsumes order.refunded in Org A.\n"})
        save_checkpoint_json(ids[2], "compiled_files.json", {"events.md": "# Secret B\nConsumes order.refunded in Org B.\n"})
        upload_content(ids[2], "raw_ingest.txt", "=== SOURCE: b ===\n--- FILE: b.py ---\nEVENT = 'order.refunded'\n")
        await search.index_kb_safely(ids[0], {"overview.md": "# Refunds\nEmits order.refunded.\n"})
        await search.index_kb_safely(ids[1], {"events.md": "# Orders\nConsumes order.refunded in Org A.\n"})
        await search.index_kb_safely(ids[2], {"events.md": "# Secret B\nConsumes order.refunded in Org B.\n"})

        fake = use_fake(monkeypatch, FakeLlm(script=[
            call("search_kb", query="order.refunded", everywhere=True),
            call("find_interfaces", identifier="order.refunded"),
            call("grep_source", pattern="order.refunded", app="secret-b"),
            llm_text("Only orders-api consumes order.refunded [[kb:orders-api/events]]."),
        ]))
        async with _client("developer", email="dual@example.com") as dual:
            r = await dual.post(f"/api/v1/kb/{ids[0]}/ask", json={"question": "who else uses this?"})
        assert r.status_code == 200
        seen = request_text(fake.requests[-1])
        assert "orders-api" in seen
        assert "Org B confidential consumer" not in seen
        assert "Consumes order.refunded in Org B" not in seen
        assert "Unknown application 'secret-b'" in seen

        # Same check for CLI /chat
        fake_chat = use_fake(monkeypatch, FakeLlm(script=[
            call("find_interfaces", identifier="order.refunded"),
            llm_text("Only orders-api."),
        ]))
        async with _client("developer", email="dual@example.com") as dual:
            rc = await dual.post(f"/api/v1/kb/{ids[0]}/chat", json={"prompt": "who else uses order.refunded?"})
        assert rc.status_code == 200
        assert "Org B confidential consumer" not in request_text(fake_chat.requests[-1])
    finally:
        for kb_id in ids:
            clear_kb_checkpoints(kb_id)


# ── 3. MCP & A2A duplicate app qualification and optional org filtering ─────


async def test_mcp_and_a2a_qualify_duplicate_apps_and_support_org_filter(db_clean, monkeypatch):
    """Acceptance Criterion 3: Duplicate app names across two visible orgs are listed distinctly as
    `<org_slug>/<app_name>`, bare-name lookups are refused with instructions, and org filtering works."""
    monkeypatch.setattr(search, "embeddings_on", lambda: False)

    async with _client("engineering", email="dual@example.com") as dual:
        org_a = (await dual.post("/api/v1/orgs", json={"name": "Acme", "slug": "acme"})).json()
        org_b = (await dual.post("/api/v1/orgs", json={"name": "Globex", "slug": "globex"})).json()
        token = (await dual.post("/api/v1/me/tokens", json={"name": "agent"})).json()["token"]

    async with AsyncSessionLocal() as db:
        kb_a = KnowledgeBase(org_id=uuid.UUID(org_a["id"]), app_name="billing", source_urls=[])
        kb_b = KnowledgeBase(org_id=uuid.UUID(org_b["id"]), app_name="billing", source_urls=[])
        kb_u = KnowledgeBase(org_id=uuid.UUID(org_a["id"]), app_name="checkout", source_urls=[])
        db.add_all([kb_a, kb_b, kb_u])
        await db.flush()
        db.add_all([
            OrgInterfaceContract(
                org_id=kb_a.org_id, kb_id=kb_a.id, app_name="billing",
                interface_type=InterfaceType.rest_endpoint, identifier="/acme-invoice", page_path="api.md",
            ),
            OrgInterfaceContract(
                org_id=kb_b.org_id, kb_id=kb_b.id, app_name="billing",
                interface_type=InterfaceType.rest_endpoint, identifier="/globex-invoice", page_path="api.md",
            ),
        ])
        await db.commit()
        ids = (str(kb_a.id), str(kb_b.id), str(kb_u.id))

    try:
        save_checkpoint_json(ids[0], "compiled_files.json", {"overview.md": "# Acme Billing\nAcme invoice logic.\n"})
        save_checkpoint_json(ids[1], "compiled_files.json", {"overview.md": "# Globex Billing\nGlobex invoice logic.\n"})
        save_checkpoint_json(ids[2], "compiled_files.json", {"overview.md": "# Checkout\nUnique app.\n"})

        async with lifespan_running():
            # MCP list_apps shows qualified colliding names + plain unique name
            listed = await _mcp_tool("list_apps", token)
            names = [a["name"] for a in listed["apps"]]
            assert names == ["acme/billing", "checkout", "globex/billing"]

            # Bare-name lookups refused with org-qualified instructions
            amb_page = await _mcp_tool("read_kb_page", token, ref="billing/overview")
            assert "Ambiguous application 'billing'" in amb_page["error"]
            assert "acme/billing" in amb_page["error"] and "globex/billing" in amb_page["error"]

            amb_list = await _mcp_tool("list_pages", token, app="billing")
            assert "Ambiguous application 'billing'" in amb_list["error"]

            amb_ask = await _mcp_tool("ask_nox", token, question="how does billing work?", app="billing")
            assert "Ambiguous application 'billing'" in amb_ask["error"]

            # Org-qualified lookups succeed cleanly
            acme_page = await _mcp_tool("read_kb_page", token, ref="acme/billing/overview")
            assert "Acme invoice logic" in acme_page["markdown"]
            assert acme_page["ref"] == "acme/billing/overview"

            globex_ifaces = await _mcp_tool("find_interfaces", token, app="globex/billing")
            assert [i["identifier"] for i in globex_ifaces["interfaces"]] == ["/globex-invoice"]
            assert globex_ifaces["interfaces"][0]["app"] == "globex/billing"

            # Optional org filter narrows scope so `billing` is unambiguous
            filtered = await _mcp_tool("list_apps", token, org="acme")
            assert [a["name"] for a in filtered["apps"]] == ["billing", "checkout"]
            header_filtered = await _mcp_tool("read_kb_page", token, org_header="globex", ref="billing/overview")
            assert "Globex invoice logic" in header_filtered["markdown"]

            # Foreign/unknown org filter fails closed
            bad_org = await _mcp_tool("list_apps", token, org="unknown-org")
            assert bad_org["_isError"] is True

            # A2A: lists both qualified names, refuses bare name, supports X-Nox-Org header
            fake = use_fake(monkeypatch, FakeLlm(script=[
                call("read_kb_page", ref="billing/overview"),
                call("read_kb_page", ref="acme/billing/overview"),
                llm_text("Acme billing handles Acme invoices [[kb:acme/billing/overview]]."),
            ]))
            r = await _a2a_send("How does billing work?", token)
            assert r.status_code == 200, r.text
            sys_inst = str(fake.requests[0].config.system_instruction)
            assert "acme/billing" in sys_inst and "globex/billing" in sys_inst
            seen = request_text(fake.requests[-1])
            assert "Ambiguous application 'billing'" in seen
            assert "Acme invoice logic" in seen

            # A2A with unknown X-Nox-Org fails closed (404, zero model calls)
            fake_blocked = use_fake(monkeypatch, FakeLlm(script=[llm_text("never")]))
            r_bad = await _a2a_send("hi", token, org="no-such-org")
            assert r_bad.status_code == 404
            assert fake_blocked.requests == []
    finally:
        for kb_id in ids:
            clear_kb_checkpoints(kb_id)


# ── 4. Scope-fingerprinted multi-turn sessions (Ask & A2A) ──────────────────


async def test_ask_session_resets_on_role_switch_and_membership_revocation(db_clean, monkeypatch):
    """Acceptance Criterion 4 (Ask): Switching roles or losing org membership with the same client
    session_id starts a fresh conversation turn that cannot replay earlier tool outputs."""
    monkeypatch.setattr(search, "embeddings_on", lambda: False)

    async with _client("engineering", email="admin@example.com") as admin:
        org_root = (await admin.post("/api/v1/orgs", json={"name": "RootCo", "slug": "rootco"})).json()
        org_sub = (await admin.post("/api/v1/orgs", json={"name": "SubTeam", "slug": "subteam", "parent_org_id": org_root["id"]})).json()
        await admin.post(f"/api/v1/orgs/{org_root['id']}/members", json={"email": "member@example.com"})
        await admin.post(f"/api/v1/orgs/{org_sub['id']}/members", json={"email": "member@example.com"})

    async with _client("developer", email="member@example.com") as member:
        me = (await member.get("/api/v1/me")).json()
        member_id = me["id"]

    async with AsyncSessionLocal() as db:
        # Remove root membership and re-add two sibling sub-orgs under RootCo so removing one shrinks visible apps
        root_m = (await db.execute(
            text("DELETE FROM memberships WHERE user_id = :u AND org_id = :o"),
            {"u": uuid.UUID(member_id), "o": uuid.UUID(org_root["id"])},
        ))
        _ = root_m
        org_sub2 = Org(name="SubTeam2", slug="subteam2", parent_org_id=uuid.UUID(org_root["id"]))
        db.add(org_sub2)
        await db.flush()
        db.add(Membership(user_id=uuid.UUID(member_id), org_id=org_sub2.id))
        kb_main = KnowledgeBase(org_id=uuid.UUID(org_sub["id"]), app_name="main-app", source_urls=[])
        kb_sib = KnowledgeBase(org_id=org_sub2.id, app_name="secret-sibling", source_urls=[])
        db.add_all([kb_main, kb_sib])
        await db.commit()
        kb_main_id, kb_sib_id, sub2_id = str(kb_main.id), str(kb_sib.id), str(org_sub2.id)

    try:
        save_checkpoint_json(kb_main_id, "compiled_files.json", {"overview.md": "# Main\nPublic info.\n"})
        save_checkpoint_json(kb_sib_id, "compiled_files.json", {"secret.md": "# Secret\nTOP_SECRET_TOKEN_XYZ\n"})

        # Turn 1 (developer): reads secret-sibling page
        fake = use_fake(monkeypatch, FakeLlm(script=[
            call("read_kb_page", ref="secret-sibling/secret"),
            llm_text("Read secret sibling."),
            # Turn 2 (same developer, same scope): should remember Turn 1
            llm_text("Still developer."),
            # Turn 3 (switched to business seat, same client session_id): must start clean!
            llm_text("Fresh business session."),
            # Turn 4 (back to developer AFTER admin revokes SubTeam2): must start clean!
            llm_text("Fresh session after revocation."),
        ]))

        async with _client("developer", email="member@example.com") as dev:
            r1 = await dev.post(f"/api/v1/kb/{kb_main_id}/ask", json={"question": "Read secret", "session_id": "client-sess-1"})
            assert r1.status_code == 200
            r2 = await dev.post(f"/api/v1/kb/{kb_main_id}/ask", json={"question": "Follow up", "session_id": "client-sess-1"})
            assert r2.status_code == 200
            assert "TOP_SECRET_TOKEN_XYZ" in request_text(fake.requests[-1])

        # Switch role -> business with SAME client session_id
        async with _client("business", email="member@example.com") as biz:
            r3 = await biz.post(f"/api/v1/kb/{kb_main_id}/ask", json={"question": "Quote earlier token", "session_id": "client-sess-1"})
            assert r3.status_code == 200
            assert "TOP_SECRET_TOKEN_XYZ" not in request_text(fake.requests[-1])

        # Admin revokes SubTeam2 membership; user returns to developer seat with SAME client session_id
        async with _client("engineering", email="admin@example.com") as admin:
            del_r = await admin.delete(f"/api/v1/orgs/{sub2_id}/members/{member_id}")
            assert del_r.status_code == 200

        async with _client("developer", email="member@example.com") as dev:
            r4 = await dev.post(f"/api/v1/kb/{kb_main_id}/ask", json={"question": "Quote earlier token again", "session_id": "client-sess-1"})
            assert r4.status_code == 200
            assert "TOP_SECRET_TOKEN_XYZ" not in request_text(fake.requests[-1])
    finally:
        clear_kb_checkpoints(kb_main_id)
        clear_kb_checkpoints(kb_sib_id)


async def test_a2a_session_resets_on_membership_revocation_and_role_switch(db_clean, monkeypatch):
    """Acceptance Criterion 4 (A2A): Removing a user from an org or switching roles while reusing the
    same A2A contextId starts a fresh conversation turn that cannot replay revoked content."""
    monkeypatch.setattr(search, "embeddings_on", lambda: False)

    async with _client("engineering", email="admin@example.com") as admin:
        org_a = (await admin.post("/api/v1/orgs", json={"name": "OrgA", "slug": "orga"})).json()
        org_b = (await admin.post("/api/v1/orgs", json={"name": "OrgB", "slug": "orgb"})).json()
        await admin.post(f"/api/v1/orgs/{org_a['id']}/members", json={"email": "peer@example.com"})
        await admin.post(f"/api/v1/orgs/{org_b['id']}/members", json={"email": "peer@example.com"})

    async with _client("developer", email="peer@example.com") as peer:
        peer_id = (await peer.get("/api/v1/me")).json()["id"]
        token = (await peer.post("/api/v1/me/tokens", json={"name": "peer-tok"})).json()["token"]

    async with AsyncSessionLocal() as db:
        kb_a = KnowledgeBase(org_id=uuid.UUID(org_a["id"]), app_name="alpha", source_urls=[])
        kb_b = KnowledgeBase(org_id=uuid.UUID(org_b["id"]), app_name="beta", source_urls=[])
        db.add_all([kb_a, kb_b])
        await db.commit()
        kb_a_id, kb_b_id = str(kb_a.id), str(kb_b.id)

    try:
        save_checkpoint_json(kb_a_id, "compiled_files.json", {"overview.md": "# Alpha\nAlpha doc.\n"})
        save_checkpoint_json(kb_b_id, "compiled_files.json", {"secret.md": "# Beta\nREVOKED_BETA_SECRET_999\n"})

        async with lifespan_running():
            fake = use_fake(monkeypatch, FakeLlm(script=[
                call("read_kb_page", ref="beta/secret"),
                llm_text("Read beta secret."),
                llm_text("Still has history."),
                llm_text("Clean after role switch."),
                llm_text("Clean after org revocation."),
            ]))

            # Turn 1: reads beta/secret
            r1 = await _a2a_send("Read beta secret", token, context_id="conv-123", role="developer")
            assert r1.status_code == 200
            # Turn 2: same scope & contextId -> remembers beta secret
            r2 = await _a2a_send("Remember?", token, context_id="conv-123", role="developer")
            assert r2.status_code == 200
            assert "REVOKED_BETA_SECRET_999" in request_text(fake.requests[-1])

            # Turn 3: role switch with same contextId -> clean session
            r3 = await _a2a_send("Quote beta", token, context_id="conv-123", role="business")
            assert r3.status_code == 200
            assert "REVOKED_BETA_SECRET_999" not in request_text(fake.requests[-1])

            # Admin removes peer from OrgB; Turn 4 back as developer with same contextId -> clean session
            async with _client("engineering", email="admin@example.com") as admin:
                assert (await admin.delete(f"/api/v1/orgs/{org_b['id']}/members/{peer_id}")).status_code == 200

            r4 = await _a2a_send("Quote beta again", token, context_id="conv-123", role="developer")
            assert r4.status_code == 200
            assert "REVOKED_BETA_SECRET_999" not in request_text(fake.requests[-1])
    finally:
        clear_kb_checkpoints(kb_a_id)
        clear_kb_checkpoints(kb_b_id)


# ── 5. Ephemeral one-shot sessions leave zero persistent rows ───────────────


async def test_oneshot_ask_chat_and_mcp_create_zero_persistent_sessions(db_clean, monkeypatch):
    """Acceptance Criterion 5: One-shot Ask (no session_id), CLI /chat, and MCP ask_nox run in
    ephemeral memory, clean up after completion, and create zero rows in adk.sessions."""
    monkeypatch.setattr(search, "embeddings_on", lambda: False)

    async with _client("engineering", email="oneshot@example.com") as lead:
        org = (await lead.post("/api/v1/orgs", json={"name": "OneShotOrg", "slug": "oneshot-org"})).json()
        token = (await lead.post("/api/v1/me/tokens", json={"name": "mcp"})).json()["token"]
    async with AsyncSessionLocal() as db:
        kb = KnowledgeBase(org_id=uuid.UUID(org["id"]), app_name="demo-app", source_urls=[])
        db.add(kb)
        await db.commit()
        kb_id = str(kb.id)

    try:
        save_checkpoint_json(kb_id, "compiled_files.json", {"overview.md": "# Demo\nHello.\n"})
        use_fake(monkeypatch, FakeLlm(responder=lambda _req: llm_text("Grounded answer [[kb:demo-app/overview]].")))

        before = await _adk_session_count()
        ephemeral_before = sum(len(v) for v in getattr(runtime.ephemeral_sessions(), "sessions", {}).get(runtime.APP_NAME, {}).values())

        # 1) One-shot Ask (no session_id)
        async with _client("developer", email="oneshot@example.com") as dev:
            r_ask = await dev.post(f"/api/v1/kb/{kb_id}/ask", json={"question": "One-shot ask"})
            assert r_ask.status_code == 200
            assert _events(r_ask.text)[-1]["type"] == "done"

            # 2) CLI /chat
            r_chat = await dev.post(f"/api/v1/kb/{kb_id}/chat", json={"prompt": "One-shot chat"})
            assert r_chat.status_code == 200
            assert r_chat.json()["response"].startswith("Grounded answer")

        # 3) MCP ask_nox
        async with lifespan_running():
            r_mcp = await _mcp_tool("ask_nox", token, question="One-shot MCP", app="demo-app")
            assert r_mcp["answer"].startswith("Grounded answer")

        after = await _adk_session_count()
        ephemeral_after = sum(len(v) for v in getattr(runtime.ephemeral_sessions(), "sessions", {}).get(runtime.APP_NAME, {}).values())
        assert after == before, f"One-shot calls leaked {after - before} persistent session row(s)!"
        assert ephemeral_after == ephemeral_before, "One-shot calls left ephemeral session state behind!"

        # Sanity check: multi-turn Ask WITH session_id DOES persist in Postgres adk.sessions
        async with _client("developer", email="oneshot@example.com") as dev:
            r_multi = await dev.post(
                f"/api/v1/kb/{kb_id}/ask",
                json={"question": "Multi-turn ask", "session_id": "persist-check-1"},
            )
            assert r_multi.status_code == 200
        assert await _adk_session_count() == before + 1
    finally:
        clear_kb_checkpoints(kb_id)

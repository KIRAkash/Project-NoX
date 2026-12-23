"""What a caller may see, resolved once and shared by the CLI, MCP and A2A.

Principle 3: scope is set by NoX, never by the model. External agents authenticate with a personal API token
(`nox_…`); the applications they can reach come from the token owner's memberships, and the acting seat from
`X-Nox-Role` or the owner's last pick, exactly as `core/auth.current_actor` does for the app.

The knowledge tools (`ai/tools/knowledge.py`) read scope from an ADK `ToolContext.state`. Outside an ADK run,
`ScopedContext` stands in for it: a plain object with the same `state` dict, built per request.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections import defaultdict
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..connectors.jira_source import _parse_jira_url
from ..core.auth import Actor, hash_api_token, visible_org_ids
from ..core.config import settings
from ..core.time_utils import now_utc_naive
from ..db.models import ApiToken, ExternalLink, KnowledgeBase, Mission, Org, Role, SourceMonitor, User

LOGIN_HINT = "Sign in with a NoX token: run `nox login`, then `nox mcp` for ready-to-paste settings."
JIRA_PROJECT_RE = re.compile(r"^[A-Z][A-Z0-9]+$")
JIRA_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")


class ScopeError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# ── Organization trees ──────────────────────────────────────────────────────


async def _org_parents(db: AsyncSession) -> dict[uuid.UUID, uuid.UUID | None]:
    return dict((await db.execute(select(Org.id, Org.parent_org_id))).all())


def _root_of(parents: dict[uuid.UUID, uuid.UUID | None], org_id: uuid.UUID) -> uuid.UUID:
    node = org_id
    while parents.get(node) is not None:
        node = parents[node]  # type: ignore[assignment]
    return node


def _subtree(parents: dict[uuid.UUID, uuid.UUID | None], root: uuid.UUID) -> set[uuid.UUID]:
    out: set[uuid.UUID] = set()
    for oid in parents:
        node: uuid.UUID | None = oid
        while node is not None:
            if node == root:
                out.add(oid)
                break
            node = parents.get(node)
    return out


async def org_tree_ids(db: AsyncSession, org_id: uuid.UUID) -> set[uuid.UUID]:
    """Every organization in the root organization tree containing `org_id`."""
    parents = await _org_parents(db)
    if org_id not in parents:
        return set()
    return _subtree(parents, _root_of(parents, org_id))


async def subtree_org_ids(db: AsyncSession, org_id: uuid.UUID) -> set[uuid.UUID]:
    """`org_id` and every sub-organization beneath it."""
    parents = await _org_parents(db)
    if org_id not in parents:
        return set()
    return _subtree(parents, org_id)


async def resolve_org_filter(db: AsyncSession, user: User, org: str | None = None) -> set[uuid.UUID]:
    """Caller's visible org IDs, optionally narrowed to a specific visible org (by UUID or slug) and its sub-orgs."""
    visible = await visible_org_ids(db, user)
    if not org or not org.strip():
        return visible
    ref = org.strip()
    target: Org | None = None
    try:
        target = await db.get(Org, uuid.UUID(ref))
    except ValueError:
        target = (await db.execute(select(Org).where(Org.slug == ref))).scalars().first()
    if target is None or target.id not in visible:
        raise ScopeError(404, f"Unknown organization '{ref}'.")
    return await subtree_org_ids(db, target.id) & visible


# ── Jira project allowlist derivation ───────────────────────────────────────


def global_jira_allowed_projects() -> list[str]:
    """Deployment-wide Jira project allowlist (empty means no global restriction, still bound by org derivation)."""
    return sorted({p.strip().upper() for p in (settings.JIRA_ALLOWED_PROJECTS or "").split(",") if p.strip()})


def _extract_project_key(raw: str | None) -> str | None:
    if not raw:
        return None
    val = str(raw).strip().upper()
    if JIRA_KEY_RE.fullmatch(val):
        val = val.split("-", 1)[0]
    if JIRA_PROJECT_RE.fullmatch(val):
        return val
    return None


async def derive_org_jira_projects(db: AsyncSession, org_ids: set[uuid.UUID]) -> list[str]:
    """Derive allowed Jira project keys from Jira sources and linked mission tickets in `org_ids`,
    intersected with any non-empty deployment-wide `JIRA_ALLOWED_PROJECTS` allowlist.

    Returns an empty list when no Jira projects are registered or linked for these orgs (fail closed).
    """
    if not org_ids:
        return []
    derived: set[str] = set()

    kbs = (await db.execute(select(KnowledgeBase).where(KnowledgeBase.org_id.in_(org_ids)))).scalars().all()
    kb_ids = [kb.id for kb in kbs]
    for kb in kbs:
        for src in kb.source_urls or []:
            if not isinstance(src, dict):
                continue
            stype = str(src.get("type") or src.get("source_type") or "").lower()
            if stype != "jira":
                continue
            cfg = src.get("config") if isinstance(src.get("config"), dict) else None
            if cfg and cfg.get("project_key"):
                if pk := _extract_project_key(cfg.get("project_key")):
                    derived.add(pk)
            url = str(src.get("url") or "").strip()
            if url:
                _, pk_raw = _parse_jira_url(url, cfg)
                if pk := _extract_project_key(pk_raw):
                    derived.add(pk)

    if kb_ids:
        monitors = (
            await db.execute(select(SourceMonitor).where(SourceMonitor.kb_id.in_(kb_ids), SourceMonitor.source_type == "jira"))
        ).scalars().all()
        for mon in monitors:
            cfg = mon.config if isinstance(mon.config, dict) else None
            if cfg and cfg.get("project_key"):
                if pk := _extract_project_key(cfg.get("project_key")):
                    derived.add(pk)
            if isinstance(mon.last_sync_state, dict) and mon.last_sync_state.get("project_key"):
                if pk := _extract_project_key(mon.last_sync_state.get("project_key")):
                    derived.add(pk)
            if mon.target_url:
                _, pk_raw = _parse_jira_url(mon.target_url, cfg)
                if pk := _extract_project_key(pk_raw):
                    derived.add(pk)

    linked_ids = (
        await db.execute(
            select(ExternalLink.external_id)
            .join(Mission, Mission.id == ExternalLink.mission_id)
            .where(Mission.org_id.in_(org_ids), ExternalLink.system == "jira")
        )
    ).scalars().all()
    for ext_id in linked_ids:
        if pk := _extract_project_key(ext_id):
            derived.add(pk)

    global_allowed = global_jira_allowed_projects()
    if global_allowed:
        derived &= set(global_allowed)
    return sorted(derived)


async def allowed_jira_projects_for_org(db: AsyncSession, org_id: uuid.UUID) -> list[str]:
    """Allowed Jira project keys for the root organization tree containing `org_id`."""
    return await derive_org_jira_projects(db, await org_tree_ids(db, org_id))


def assert_jira_project_allowed(project: str, allowed: list[str]) -> str:
    proj = (project or "").strip().upper()
    if not JIRA_PROJECT_RE.fullmatch(proj):
        raise ScopeError(400, f"Invalid Jira project key '{project}'.")
    if not allowed:
        raise ScopeError(403, "No Jira projects are configured for this organization. Connect a Jira source first.")
    if proj not in allowed:
        raise ScopeError(403, f"Jira project '{proj}' is not allowed for this organization. Allowed projects: {', '.join(allowed)}.")
    return proj


def assert_jira_key_allowed(issue_key: str, allowed: list[str]) -> str:
    key = (issue_key or "").strip().upper()
    if not JIRA_KEY_RE.fullmatch(key):
        raise ScopeError(400, f"Invalid Jira issue key '{issue_key}'.")
    assert_jira_project_allowed(key.split("-", 1)[0], allowed)
    return key


# ── Applications & session fingerprinting ───────────────────────────────────


def build_app_scope(
    kbs: list[KnowledgeBase],
    home_kb_id: uuid.UUID | None = None,
) -> tuple[dict[str, str], dict[str, list[str]], str]:
    """Build `{display_name: kb_id}`, `{bare_name: [qualified_names]}`, and `home_app`.

    Unique application names stay plain (`refunds-service`). When multiple visible organizations
    share an application name, each entry is qualified with its organization slug (`acme/billing`,
    `globex/billing`) and the bare name is recorded as ambiguous.
    """
    by_name: dict[str, list[KnowledgeBase]] = defaultdict(list)
    for kb in kbs:
        by_name[kb.app_name].append(kb)

    apps: dict[str, str] = {}
    ambiguous: dict[str, list[str]] = {}
    home_app = ""

    for app_name, group in sorted(by_name.items()):
        if len(group) == 1:
            kb = group[0]
            apps[app_name] = str(kb.id)
            if home_kb_id and kb.id == home_kb_id:
                home_app = app_name
            continue

        qualified_names: list[str] = []
        # Detect duplicate names inside the exact same org (rare, defensive fallback)
        slug_counts: dict[str, int] = defaultdict(int)
        for kb in group:
            slug = kb.org.slug if kb.org else str(kb.org_id)[:8]
            slug_counts[slug] += 1
        for kb in sorted(group, key=lambda k: (k.org.slug if k.org else str(k.org_id), str(k.id))):
            slug = kb.org.slug if kb.org else str(kb.org_id)[:8]
            qname = f"{slug}/{app_name}" if slug_counts[slug] == 1 else f"{slug}/{app_name}#{kb.id.hex[:8]}"
            apps[qname] = str(kb.id)
            qualified_names.append(qname)
            if home_kb_id and kb.id == home_kb_id:
                home_app = qname
        ambiguous[app_name] = sorted(qualified_names)

    return apps, ambiguous, home_app


def scope_fingerprint(
    *,
    role: str,
    apps: dict[str, str],
    jira_projects: list[str] | tuple[str, ...] = (),
) -> str:
    """Deterministic fingerprint of a caller's active scope (role, visible apps, allowed Jira projects)."""
    payload = {
        "role": role,
        "apps": sorted((str(name), str(kb_id)) for name, kb_id in apps.items()),
        "jira_projects": sorted({str(p).strip().upper() for p in jira_projects if str(p).strip()}),
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


async def visible_kbs(
    db: AsyncSession,
    user: User,
    app: str | None = None,
    org: str | None = None,
) -> list[KnowledgeBase]:
    """Knowledge bases in the orgs the user belongs to (and their sub-orgs), optionally filtered by org and/or app."""
    orgs = await resolve_org_filter(db, user, org)
    if not orgs:
        return []
    q = select(KnowledgeBase).options(selectinload(KnowledgeBase.org)).where(KnowledgeBase.org_id.in_(orgs))
    if app:
        q = q.where(KnowledgeBase.app_name == app)
    return list((await db.execute(q)).scalars().all())


async def actor_from_token(db: AsyncSession, authorization: str | None, role_header: str | None) -> Actor:
    """Resolve `Authorization: Bearer nox_…` (+ optional `X-Nox-Role`) to an Actor, or raise ScopeError(401/400)."""
    scheme, _, credential = (authorization or "").partition(" ")
    credential = credential.strip()
    if scheme != "Bearer" or not credential.startswith("nox_"):
        raise ScopeError(401, LOGIN_HINT)
    row = (await db.execute(select(ApiToken).where(ApiToken.token_hash == hash_api_token(credential)))).scalars().first()
    user = await db.get(User, row.user_id) if row else None
    if user is None:
        raise ScopeError(401, "Invalid or revoked NoX token. " + LOGIN_HINT)
    row.last_used_at = now_utc_naive()
    await db.commit()
    raw = role_header or (user.last_role.value if user.last_role else "developer")
    try:
        return Actor(user=user, role=Role(raw))
    except ValueError as e:
        raise ScopeError(400, f"Unknown role '{raw}'. Use business, product, engineering or developer.") from e


@dataclass
class ScopedContext:
    """Stands in for ADK's ToolContext when NoX calls a knowledge tool directly (MCP)."""

    state: dict = field(default_factory=dict)


async def tool_state(db: AsyncSession, actor: Actor, home_app: str = "", org: str | None = None) -> dict:
    """The session state the knowledge tools read: {apps, ambiguous_apps, home_app, role, jira_projects, cited}."""
    orgs = await resolve_org_filter(db, actor.user, org)
    kbs = (
        list((await db.execute(select(KnowledgeBase).options(selectinload(KnowledgeBase.org)).where(KnowledgeBase.org_id.in_(orgs)))).scalars().all())
        if orgs else []
    )
    apps, ambiguous, _ = build_app_scope(kbs)
    jira_projects = await derive_org_jira_projects(db, orgs)
    return {
        "apps": apps,
        "ambiguous_apps": ambiguous,
        "home_app": home_app if home_app in apps else "",
        "role": actor.role.value,
        "jira_projects": jira_projects,
        "cited": [],
    }

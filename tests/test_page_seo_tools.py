"""Unit tests for the website page SEO metadata tools (get_page_seo / update_page_seo).

These use an in-memory FakeOdoo that mimics Odoo 19's website.seo.metadata mixin on
website.page: translatable website_meta_title/description/keywords and a plain
(non-translatable) website_meta_og_img, so they run without a live instance.
"""
import pytest

from odoo_mcp.auth import MCPUser, ROLE_TOOLS, current_mcp_user
from odoo_mcp.config import OdooInstance
from odoo_mcp.odoo_api import OdooApiError
from odoo_mcp.server import create_server


def tools_for(server):
    return {tool.name: tool.fn for tool in server._tool_manager.list_tools()}


def mcp_user(role):
    return MCPUser("tester", "digest", frozenset({role}), frozenset({"demo"}))


def _patch(fake, monkeypatch):
    """Make OdooJson2 return this specific fake instance for every connection."""
    class _Factory:
        def __call__(self, *args, **kwargs):
            return fake
    monkeypatch.setattr("odoo_mcp.server.OdooJson2", _Factory())


class FakeOdoo:
    """Minimal website.page stand-in that records writes and returns per-lang SEO values."""

    def __init__(self, instance, company=None, *, has_website=True, og_img_translatable=False,
                 page_website=None):
        self.instance = instance
        self.has_website = has_website
        self.page_website = [1, "Demo Website"] if has_website else page_website
        self.writes: list[dict] = []
        self.seo = {
            "en_US": {
                "website_meta_title": "Old Title",
                "website_meta_description": "Old description text",
                "website_meta_keywords": "old, keywords",
                "website_meta_og_img": "/web/image/og.png",
            },
            "es_ES": {
                "website_meta_title": "Título viejo",
                "website_meta_description": "Vieja descripción",
                "website_meta_keywords": "viejo, palabras",
                "website_meta_og_img": "/web/image/og.png",
            },
        }
        self.fields = {
            "website_meta_title": {"type": "char", "translate": True},
            "website_meta_description": {"type": "text", "translate": True},
            "website_meta_keywords": {"type": "char", "translate": True},
        }
        # Odoo 17-19 declare website_meta_og_img as a non-translatable Char.
        self.fields["website_meta_og_img"] = {"type": "char", "translate": og_img_translatable}

    async def read(self, model, record_id, fields, context=None):
        if model == "website.page":
            if set(fields) == {"id", "name", "url", "is_published", "website_id"}:
                return {
                    "id": record_id, "name": "Impressum", "url": "/impressum",
                    "is_published": True, "website_id": self.page_website,
                }
            lang = (context or {}).get("lang")
            return {field: self.seo.get(lang, {}).get(field) for field in fields}
        if model == "website":
            return {"language_ids": [[1, "en_US"], [2, "es_ES"]], "default_lang_id": 1}
        raise AssertionError(f"FakeOdoo.read: unexpected model {model!r} fields {fields!r}")

    async def search_read(self, model, domain, fields, limit, **kwargs):
        if model == "res.lang":
            return [{"id": 1, "code": "en_US"}, {"id": 2, "code": "es_ES"}]
        raise AssertionError(f"FakeOdoo.search_read: unexpected model {model!r}")

    async def fields_get(self, model, attributes=None):
        return dict(self.fields)

    async def write(self, model, record_id, values, context=None):
        self.writes.append({"record_id": record_id, "values": dict(values), "context": context})
        lang = (context or {}).get("lang")
        for field, value in values.items():
            if self.fields[field]["translate"]:
                self.seo.setdefault(lang, {})[field] = value
            else:  # one value shared by every language
                for lang_values in self.seo.values():
                    lang_values[field] = value
        return True

    async def close(self):
        pass


def _server(monkeypatch, fake):
    _patch(fake, monkeypatch)
    return create_server({"demo": OdooInstance("demo", "https://odoo.example.test")})


def test_seo_tools_roles():
    assert "get_page_seo" in ROLE_TOOLS["viewer"]
    assert {"get_page_seo", "update_page_seo"} <= ROLE_TOOLS["website_editor"]
    assert "update_page_seo" not in ROLE_TOOLS["viewer"]


@pytest.mark.asyncio
async def test_get_page_seo_reads_all_active_langs(monkeypatch):
    server = _server(monkeypatch, FakeOdoo(None))
    tools = tools_for(server)
    reset = current_mcp_user.set(mcp_user("website_editor"))
    try:
        result = await tools["get_page_seo"](instance="demo", page_id=11, ctx=None)
    finally:
        current_mcp_user.reset(reset)
    assert result["source_language"] == "en_US"
    assert set(result["languages"]) == {"en_US", "es_ES"}
    assert set(result["fields"]) == {
        "website_meta_title", "website_meta_description",
        "website_meta_keywords", "website_meta_og_img",
    }
    assert result["seo"]["en_US"]["website_meta_title"] == "Old Title"
    assert result["seo"]["es_ES"]["website_meta_title"] == "Título viejo"
    assert result["page"] == {"id": 11, "name": "Impressum", "url": "/impressum",
                              "is_published": True}


@pytest.mark.asyncio
async def test_get_page_seo_with_requested_langs(monkeypatch):
    server = _server(monkeypatch, FakeOdoo(None))
    tools = tools_for(server)
    reset = current_mcp_user.set(mcp_user("viewer"))
    try:
        result = await tools["get_page_seo"](instance="demo", page_id=11, ctx=None, langs="es_ES")
    finally:
        current_mcp_user.reset(reset)
    assert set(result["languages"]) == {"en_US", "es_ES"}
    assert result["seo"]["es_ES"]["website_meta_keywords"] == "viejo, palabras"


@pytest.mark.asyncio
async def test_get_page_seo_rejects_inactive_language(monkeypatch):
    server = _server(monkeypatch, FakeOdoo(None))
    tools = tools_for(server)
    reset = current_mcp_user.set(mcp_user("viewer"))
    try:
        with pytest.raises(ValueError, match="not active"):
            await tools["get_page_seo"](instance="demo", page_id=11, ctx=None, langs="de_DE")
    finally:
        current_mcp_user.reset(reset)


@pytest.mark.asyncio
async def test_get_page_seo_requires_website(monkeypatch):
    server = _server(monkeypatch, FakeOdoo(None, has_website=False, page_website=None))
    tools = tools_for(server)
    reset = current_mcp_user.set(mcp_user("viewer"))
    try:
        with pytest.raises(ValueError, match="no website"):
            await tools["get_page_seo"](instance="demo", page_id=11, ctx=None)
    finally:
        current_mcp_user.reset(reset)


@pytest.mark.asyncio
async def test_update_page_seo_dry_run_writes_nothing(monkeypatch):
    fake = FakeOdoo(None)
    server = _server(monkeypatch, fake)
    tools = tools_for(server)
    reset = current_mcp_user.set(mcp_user("website_editor"))
    try:
        result = await tools["update_page_seo"](
            instance="demo", page_id=11, ctx=None, dry_run=True,
            changes=[{"lang": "es_ES", "field": "website_meta_title",
                      "old_value": "Título viejo", "new_value": "Título nuevo"}],
        )
    finally:
        current_mcp_user.reset(reset)
    assert result["dry_run"] is True
    assert result["count"] == 1
    assert result["proposed"][0] == {"index": 0, "lang": "es_ES", "field": "website_meta_title",
                                     "old_value": "Título viejo", "new_value": "Título nuevo"}
    assert fake.writes == []


@pytest.mark.asyncio
async def test_update_page_seo_applies_grouped_by_language(monkeypatch):
    fake = FakeOdoo(None)
    server = _server(monkeypatch, fake)
    tools = tools_for(server)
    reset = current_mcp_user.set(mcp_user("website_editor"))
    try:
        result = await tools["update_page_seo"](
            instance="demo", page_id=11, ctx=None, dry_run=False,
            changes=[
                {"lang": "es_ES", "field": "website_meta_title",
                 "old_value": "Título viejo", "new_value": "Impressum 2026"},
                {"lang": "en_US", "field": "website_meta_title",
                 "old_value": "Old Title", "new_value": "Impressum 2026"},
            ],
        )
    finally:
        current_mcp_user.reset(reset)
    assert result["dry_run"] is False and result["updated"] is True
    assert result["count"] == 2
    # one write per language, each language's fields bundled into a single write
    assert len(fake.writes) == 2
    es_write = next(w for w in fake.writes if w["context"].get("lang") == "es_ES")
    assert es_write["values"] == {"website_meta_title": "Impressum 2026"}
    assert fake.seo["es_ES"]["website_meta_title"] == "Impressum 2026"
    assert fake.seo["en_US"]["website_meta_title"] == "Impressum 2026"


@pytest.mark.asyncio
async def test_update_page_seo_rejects_value_mismatch(monkeypatch):
    fake = FakeOdoo(None)
    server = _server(monkeypatch, fake)
    tools = tools_for(server)
    reset = current_mcp_user.set(mcp_user("website_editor"))
    try:
        with pytest.raises(ValueError, match="does not match"):
            await tools["update_page_seo"](
                instance="demo", page_id=11, ctx=None, dry_run=True,
                changes=[{"lang": "es_ES", "field": "website_meta_title",
                          "old_value": "no existe", "new_value": "x"}],
            )
        assert fake.writes == []
    finally:
        current_mcp_user.reset(reset)


@pytest.mark.asyncio
async def test_update_page_seo_rejects_unknown_field_and_empty_changes(monkeypatch):
    fake = FakeOdoo(None)
    server = _server(monkeypatch, fake)
    tools = tools_for(server)
    reset = current_mcp_user.set(mcp_user("website_editor"))
    try:
        with pytest.raises(ValueError, match="must be one of"):
            await tools["update_page_seo"](
                instance="demo", page_id=11, ctx=None, dry_run=True,
                changes=[{"lang": "es_ES", "field": "name",
                          "old_value": "x", "new_value": "y"}],
            )
        with pytest.raises(ValueError, match="non-empty list"):
            await tools["update_page_seo"](
                instance="demo", page_id=11, ctx=None, dry_run=True, changes=[])
    finally:
        current_mcp_user.reset(reset)


@pytest.mark.asyncio
async def test_update_page_seo_warns_on_long_title(monkeypatch):
    fake = FakeOdoo(None)
    server = _server(monkeypatch, fake)
    tools = tools_for(server)
    reset = current_mcp_user.set(mcp_user("website_editor"))
    long_title = "A" * 75
    try:
        result = await tools["update_page_seo"](
            instance="demo", page_id=11, ctx=None, dry_run=True,
            changes=[{"lang": "es_ES", "field": "website_meta_title",
                      "old_value": "Título viejo", "new_value": long_title}],
        )
    finally:
        current_mcp_user.reset(reset)
    assert result["dry_run"] is True
    assert result["count"] == 1
    assert any("75 characters" in w for w in result["warnings"])


@pytest.mark.asyncio
async def test_update_page_seo_requires_translatable_fields(monkeypatch):
    class MissingField(FakeOdoo):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            del self.fields["website_meta_keywords"]

    fake = MissingField(None)
    server = _server(monkeypatch, fake)
    tools = tools_for(server)
    reset = current_mcp_user.set(mcp_user("website_editor"))
    try:
        with pytest.raises(OdooApiError, match="missing or not translatable"):
            await tools["get_page_seo"](instance="demo", page_id=11, ctx=None)
    finally:
        current_mcp_user.reset(reset)


async def _update(fake, monkeypatch, changes, dry_run=False):
    server = _server(monkeypatch, fake)
    tools = tools_for(server)
    reset = current_mcp_user.set(mcp_user("website_editor"))
    try:
        return await tools["update_page_seo"](
            instance="demo", page_id=11, ctx=None, dry_run=dry_run, changes=changes)
    finally:
        current_mcp_user.reset(reset)


@pytest.mark.asyncio
async def test_get_page_seo_marks_og_img_not_translatable(monkeypatch):
    fake = FakeOdoo(None)
    server = _server(monkeypatch, fake)
    tools = tools_for(server)
    reset = current_mcp_user.set(mcp_user("viewer"))
    try:
        result = await tools["get_page_seo"](instance="demo", page_id=11, ctx=None)
    finally:
        current_mcp_user.reset(reset)
    assert "website_meta_og_img" in result["fields"]
    assert "website_meta_og_img" not in result["translatable_fields"]
    assert result["seo"]["es_ES"]["website_meta_og_img"] == "/web/image/og.png"


@pytest.mark.asyncio
async def test_update_page_seo_writes_og_img_without_lang(monkeypatch):
    fake = FakeOdoo(None)
    result = await _update(fake, monkeypatch, [
        {"lang": "es_ES", "field": "website_meta_og_img",
         "old_value": "/web/image/og.png", "new_value": "/web/image/new.png"},
        {"lang": "es_ES", "field": "website_meta_title",
         "old_value": "Título viejo", "new_value": "Título nuevo"},
    ])
    assert {"lang": None, "field": "website_meta_og_img",
            "new_value": "/web/image/new.png"} in result["applied"]
    og_write = next(w for w in fake.writes if "website_meta_og_img" in w["values"])
    assert og_write["context"] is None
    assert og_write["values"] == {"website_meta_og_img": "/web/image/new.png"}
    es_write = next(w for w in fake.writes if (w["context"] or {}).get("lang") == "es_ES")
    assert es_write["values"] == {"website_meta_title": "Título nuevo"}
    assert fake.seo["en_US"]["website_meta_og_img"] == "/web/image/new.png"


@pytest.mark.asyncio
async def test_update_page_seo_rejects_inactive_language(monkeypatch):
    fake = FakeOdoo(None)
    with pytest.raises(ValueError, match="'de_DE' is not active"):
        await _update(fake, monkeypatch, [
            {"lang": "de_DE", "field": "website_meta_title",
             "old_value": "Old Title", "new_value": "Neuer Titel"},
        ])
    assert fake.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("second", [
    {"lang": "es_ES", "field": "website_meta_title",
     "old_value": "Título viejo", "new_value": "Otro título"},
    {"lang": "en_US", "field": "website_meta_og_img",
     "old_value": "/web/image/og.png", "new_value": "/web/image/b.png"},
])
async def test_update_page_seo_rejects_repeated_change(monkeypatch, second):
    fake = FakeOdoo(None)
    first = {"lang": "es_ES", "field": second["field"],
             "old_value": second["old_value"], "new_value": "first"}
    with pytest.raises(ValueError, match=r"changes\[1\] repeats .*changes\[0\]"):
        await _update(fake, monkeypatch, [first, second])
    assert fake.writes == []


@pytest.mark.asyncio
async def test_update_page_seo_non_string_value_names_the_change(monkeypatch):
    fake = FakeOdoo(None)
    with pytest.raises(ValueError, match=r"changes\[0\]\.old_value"):
        await _update(fake, monkeypatch, [
            {"lang": "es_ES", "field": "website_meta_title", "old_value": None, "new_value": "x"},
        ])


@pytest.mark.asyncio
async def test_update_page_seo_accepts_empty_old_value_for_unset_field(monkeypatch):
    fake = FakeOdoo(None)
    fake.seo["es_ES"]["website_meta_title"] = False
    result = await _update(fake, monkeypatch, [
        {"lang": "es_ES", "field": "website_meta_title",
         "old_value": "", "new_value": "Nuevo título"},
    ])
    assert result["updated"] is True
    assert any(w["values"].get("website_meta_title") == "Nuevo título" for w in fake.writes)

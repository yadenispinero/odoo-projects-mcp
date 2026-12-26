import pytest

from odoo_mcp.auth import MCPUser, current_mcp_user
from odoo_mcp.config import OdooInstance
from odoo_mcp.mail_content import TemplateContentError, check_template_content
from odoo_mcp.server import create_server

SAFE_BODY = '<p>Hello <t t-out="object.partner_id.name"/>,</p><p><a href="https://www.example.com/terms">Terms</a></p>'


@pytest.mark.parametrize("body", [
    '<p>Hi</p><script>alert(1)</script>',
    '<SCRIPT src="https://cdn.example.com/x.js"></SCRIPT>',
    '<img src="logo.png" onerror="alert(1)">',
    '<a href="#" ONCLICK="steal()">x</a>',
    '<a t-attf-onclick="run({{ object.id }})">x</a>',
    '<div t-att-onmouseover="object.name">x</div>',
    '<a href="javascript:alert(1)">x</a>',
    '<a href="  JaVa&#x09;Script:alert(1)">x</a>',
    '<a href="java\tscript:alert(1)">x</a>',
    '<a href="vbscript:msgbox(1)">x</a>',
    '<iframe src="https://evil.example.com"></iframe>',
    '<object data="x.swf"></object>',
    '<embed src="x.swf">',
    '<form action="https://evil.example.com/login"><input name="password"></form>',
    '<meta http-equiv="refresh" content="0;url=https://evil.example.com">',
    '<base href="https://evil.example.com/">',
    '<link rel="stylesheet" href="https://track.example.net/s.css">',
    '<a href="data:text/html;base64,PHNjcmlwdD4=">x</a>',
    '<a t-attf-href="javascript:{{ object.id }}">x</a>',
    '<div style="width: expression(alert(1))">x</div>',
    '<style>body { background: url(javascript:alert(1)) }</style>',
])
def test_unsafe_body_content_is_refused(body):
    with pytest.raises(TemplateContentError) as error:
        check_template_content({"body_html": body})
    assert error.value.code == "unsafe_content"
    assert str(error.value).startswith("unsafe_content: body_html contains")


def test_ordinary_template_has_only_the_dynamic_expression_warning():
    warnings = check_template_content({"body_html": SAFE_BODY, "subject": "Your order"})
    assert warnings == [{"code": "dynamic_expression", "field": "body_html",
                         "detail": warnings[0]["detail"]}]
    assert "t-out" in warnings[0]["detail"]


def test_plain_static_template_has_no_warnings():
    body = '<p>Thank you.</p><img src="/web/image/res.company/1/logo"><img src="data:image/png;base64,AAAA">'
    assert check_template_content({"body_html": body, "subject": "Thanks", "email_to": "info@example.com"}) == []


def test_external_images_and_css_are_reported_with_their_hosts():
    body = ('<img src="https://track.example.net/pixel.gif?id=1" width="1">'
            '<td background="//img.example.org/bg.png"></td>'
            '<div style="background-image: url(\'https://cdn.example.com/a.png\')"></div>'
            '<style>.x { background: url(http://css.example.com/b.png) }</style>'
            '<a href="https://www.example.com/">a normal link is not reported</a>')
    warnings = check_template_content({"body_html": body})
    assert warnings == [{"code": "external_image", "field": "body_html",
                         "hosts": ["cdn.example.com", "css.example.com", "img.example.org", "track.example.net"],
                         "detail": warnings[0]["detail"]}]


def test_dynamic_expressions_are_reported_per_field():
    warnings = check_template_content({
        "body_html": '<p t-if="object.state == \'sale\'">{{ object.name }}</p><t t-raw="object.note"/>',
        "subject": "Order {{ object.name }}",
        "email_to": "{{ object.partner_id.email }}",
        "reply_to": "${object.user_id.email}",
        "email_from": "sales@example.com",
    })
    assert [(w["code"], w["field"]) for w in warnings] == [
        ("dynamic_expression", "body_html"), ("unescaped_output", "body_html"),
        ("dynamic_expression", "subject"), ("dynamic_expression", "email_to"),
        ("dynamic_expression", "reply_to"),
    ]
    assert "t-if" in warnings[0]["detail"] and "t-raw" in warnings[0]["detail"] and "{{ }}" in warnings[0]["detail"]


def tools_for(server):
    return {tool.name: tool.fn for tool in server._tool_manager.list_tools()}


def fake_odoo(calls):
    class FakeOdoo:
        def __init__(self, instance, company=None):
            pass

        async def read(self, model, record_id, fields, context=None):
            calls.append(("read", model))
            return {"id": record_id}

        async def search_read(self, model, domain, fields, limit, offset=0, context=None):
            return [{"code": "de_DE"}]

        async def create(self, model, values):
            calls.append(("create", values))
            return 11

        async def write(self, model, record_id, values, context=None):
            calls.append(("write", values))
            return True

        async def close(self):
            pass

    return FakeOdoo


async def run(monkeypatch, tool, **kwargs):
    calls = []
    monkeypatch.setattr("odoo_mcp.server.OdooJson2", fake_odoo(calls))
    tools = tools_for(create_server({"demo": OdooInstance("demo", "https://odoo.example.test")}))
    user = MCPUser("editor", "digest", frozenset({"mail_template_editor", "mail_template_translator"}),
                   frozenset({"demo"}))
    reset = current_mcp_user.set(user)
    try:
        return await tools[tool](instance="demo", ctx=None, **kwargs), calls
    finally:
        current_mcp_user.reset(reset)


UNSAFE = '<p>Hi</p><img src="x" onerror="alert(1)">'


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, kwargs", [
    ("create_mail_template", {"name": "Welcome", "model_id": 5, "subject": "Hi", "body_html": UNSAFE}),
    ("update_mail_template", {"template_id": 3, "body_html": UNSAFE}),
    ("update_mail_template_translation", {"template_id": 3, "lang": "de_DE", "body_html": UNSAFE}),
])
async def test_template_tools_refuse_unsafe_bodies_before_calling_odoo(monkeypatch, tool, kwargs):
    calls = []
    with pytest.raises(TemplateContentError, match="unsafe_content"):
        _, calls = await run(monkeypatch, tool, **kwargs)
    assert calls == []


@pytest.mark.asyncio
async def test_create_mail_template_returns_warnings(monkeypatch):
    result, calls = await run(monkeypatch, "create_mail_template", name="Welcome", model_id=5,
                              subject="Hello {{ object.name }}", body_html=SAFE_BODY)
    assert result["template_id"] == 11
    assert [(w["code"], w["field"]) for w in result["warnings"]] == [
        ("dynamic_expression", "body_html"), ("dynamic_expression", "subject")]
    assert calls[-1][0] == "create" and calls[-1][1]["body_html"] == SAFE_BODY


@pytest.mark.asyncio
async def test_update_tools_return_an_empty_warning_list_for_static_content(monkeypatch):
    result, _ = await run(monkeypatch, "update_mail_template", template_id=3, subject="Thanks")
    assert result == {"updated": True, "warnings": []}
    result, _ = await run(monkeypatch, "update_mail_template_translation", template_id=3, lang="de_DE",
                          body_html='<p>Danke <img src="https://track.example.net/p.gif"></p>')
    assert result["updated"] is True
    assert [w["code"] for w in result["warnings"]] == ["external_image"]

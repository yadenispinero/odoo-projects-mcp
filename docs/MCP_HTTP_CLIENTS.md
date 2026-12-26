# HTTP clients: n8n and Apps Script

The MCP endpoint is `/mcp`. It uses Streamable HTTP with stateless requests and one JSON response per POST (`FastMCP(stateless_http=True, json_response=True)`). No `initialize` request or session ID is needed. The bearer token is validated on every POST. Tool handlers use no `ctx.session` or other state carried between calls.

## curl: one authenticated tool call

Replace the URL, token, and Odoo instance with values configured for the deployment and user.

```sh
export MCP_URL='https://mcp.example.test/mcp'
export MCP_TOKEN='replace-with-a-user-token'

curl --fail-with-body --silent --show-error "$MCP_URL" \
  -H "Authorization: Bearer $MCP_TOKEN" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -H 'MCP-Protocol-Version: 2025-11-25' \
  --data '{
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {
      "name": "search_pages",
      "arguments": {"instance": "demo", "query": "news", "limit": 20}
    }
  }'
```

The response body is a JSON-RPC envelope. A successful tool result is in `result`; tool-level failures set `result.isError` to `true`.

Permission and company failures start their message with a stable code that a workflow can branch on: `MCP_PERMISSION_DENIED` (the MCP user lacks the role or instance: fix it on the admin page), `ODOO_PERMISSION_DENIED` (the connection's Odoo user lacks the right: fix it in Odoo), or `MCP_COMPANY_RESTRICTED` (the connection is limited to another company). A missing or invalid bearer token returns HTTP 401 before any tool runs.

Call the MCP port. The admin page has its own port, which serves only `/admin`; `/mcp` returns 404 there.

## Google Apps Script: `UrlFetchApp`

Store the MCP URL and bearer token in Script Properties. This function makes one POST and returns the MCP `result` object.

```javascript
function searchPages() {
  const properties = PropertiesService.getScriptProperties();
  const url = properties.getProperty('MCP_URL');
  const token = properties.getProperty('MCP_TOKEN');
  const payload = {
    jsonrpc: '2.0',
    id: 1,
    method: 'tools/call',
    params: {
      name: 'search_pages',
      arguments: {instance: 'demo', query: 'news', limit: 20}
    }
  };
  const response = UrlFetchApp.fetch(url, {
    method: 'post',
    contentType: 'application/json',
    headers: {
      Authorization: 'Bearer ' + token,
      Accept: 'application/json, text/event-stream',
      'MCP-Protocol-Version': '2025-11-25'
    },
    payload: JSON.stringify(payload),
    muteHttpExceptions: true
  });

  const status = response.getResponseCode();
  const body = JSON.parse(response.getContentText());
  if (status < 200 || status >= 300) {
    throw new Error('MCP HTTP ' + status + ': ' + response.getContentText());
  }
  if (body.error) {
    throw new Error('MCP ' + body.error.code + ': ' + body.error.message);
  }
  if (body.result && body.result.isError) {
    throw new Error('MCP tool call failed: ' + JSON.stringify(body.result.content));
  }
  return body.result;
}
```

## n8n MCP Client

Configure the MCP Client node with the Streamable HTTP URL ending in `/mcp` and a bearer token in its authorization settings. The node manages the MCP request format; no session setup is required by this server. The HTTP endpoint can also be called directly by n8n's HTTP Request node using the same JSON body and headers shown above.

### Editorial Desk: find scheduled work and record a publication

Give the n8n user the `editorial_viewer` and `editorial_publisher` roles. Configure the first MCP Client tool call as `search_editorial_variants` with the publisher's Odoo dispatcher ID:

```json
{
  "instance": "demo",
  "dispatcher_id": 7,
  "states": ["scheduled"],
  "limit": 20
}
```

Use the returned variant IDs in the publishing workflow. After that workflow has successfully published a specific variant, call `mark_editorial_variant_published` with the result fields:

```json
{
  "instance": "demo",
  "variant_id": 42,
  "published_url": "https://example.com/posts/demo-story",
  "external_post_id": "demo-post-42"
}
```

If the connection's Odoo user can access several companies, add `"company": "Demo Company"` (the exact Odoo company name) to every Editorial Desk call. Repeating `mark_editorial_variant_published` to correct the URL or post ID keeps the recorded publication time unless `published_datetime` is passed.

The search selects only the records matching the supplied dispatcher and state. The MCP tool does not decide which result to publish or invoke an external platform; n8n owns those choices and actions.

# Vendored admin page assets

The local admin page loads these files from the MCP itself (`/admin/static/<file>`), so it needs no CDN or internet access.
They are unmodified copies from the npm registry; npm verified each tarball against the registry's integrity hash.

| File | Package | License |
| --- | --- | --- |
| `react.production.min.js` | `react@18.3.1` (`umd/`) | MIT, `LICENSE-react.txt` |
| `react-dom.production.min.js` | `react-dom@18.3.1` (`umd/`) | MIT, `LICENSE-react-dom.txt` |
| `material-ui.production.min.js` | `@mui/material@5.15.10` (`umd/`) | MIT, `LICENSE-mui-material.txt` |
| `roboto-latin-{300,400,500,700}-normal.woff2` | `@fontsource/roboto@5.1.0` (`files/`) | `LICENSE-roboto.txt` |

Tarball integrity (sha512, from the npm registry):

- `react-18.3.1.tgz`: `sha512-wS+hAgJShR0KhEvPJArfuPVN1+Hz1t0Y6n5jLrGQbkb4urgPE/0Rve+1kMB1v/oWgHgm4WIcV+i7F2pTVj+2iQ==`
- `react-dom-18.3.1.tgz`: `sha512-5m4nQKp+rZRb09LNH59GM4BxTh9251/ylbKIbpe7TpGxfJ+9kv6BLkLBXIjjspbgbnIBNqlI23tRnTWT0snUIw==`
- `mui-material-5.15.10.tgz`: `sha512-YJJGHjwDOucecjDEV5l9ISTCo+l9YeWrho623UajzoHRYxuKUmwrGVYOW4PKwGvCx9SU9oklZnbbi2Clc5XZHw==`
- `fontsource-roboto-5.1.0.tgz`: `sha512-cFRRC1s6RqPygeZ8Uw/acwVHqih8Czjt6Q0MwoUoDe9U3m4dH1HmNDRBZyqlMSFwgNAUKgFImncKdmDHyKpwdg==`

`admin.js` is the page's own script, written for this project; it is served from here so the page needs no inline scripts.

To update one, run `npm pack <package>@<version>`, copy the same file from the tarball, and update this table and `ADMIN_ASSETS` in `odoo_mcp/admin.py`.

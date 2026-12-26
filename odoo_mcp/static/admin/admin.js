// Admin page script, served from /admin/static/admin.js so the CSP needs no inline scripts.
(() => {
  // Earlier versions kept the owner token here; it is removed on load.
  const LEGACY_TOKEN_KEY = 'odoo-mcp-admin-token';
  const { ThemeProvider, createTheme, CssBaseline, Box, AppBar, Toolbar, Tabs, Tab, Typography, Button, Paper, Divider, List, ListItem, ListItemIcon, ListItemText, Checkbox, Snackbar, Alert, Dialog, DialogTitle, DialogContent, DialogContentText, DialogActions, TextField, FormControl, InputLabel, Select, MenuItem, Accordion, AccordionSummary, AccordionDetails, Chip, useMediaQuery } = window.MaterialUI;
  const ReactW = window.React;
  const React = ReactW;
  const h = ReactW.createElement;
  const UIContext = ReactW.createContext(null);
  const DataContext = ReactW.createContext(null);

  const THEME_KEY = 'odoo-mcp-admin-theme';
  // Light keeps the original palette; dark uses lighter accents so they keep their contrast on dark surfaces.
  const makeTheme = (mode) => createTheme({
    palette: mode === 'dark'
      ? { mode, primary: { main: '#8ab4f8' }, secondary: { main: '#aab4c3' }, background: { default: '#0f141a', paper: '#171d25' } }
      : { mode, primary: { main: '#185abd' }, secondary: { main: '#566273' }, background: { default: '#f3f5f8' } },
    shape: { borderRadius: 8 },
    typography: { fontFamily: 'Roboto, system-ui, sans-serif' },
  });
  // Shown token: a soft success surface in either mode.
  const tokenBoxSx = { bgcolor: (t) => t.palette.mode === 'dark' ? 'rgba(102, 187, 106, 0.14)' : '#edf7ed', border: '1px solid', borderColor: 'success.main', borderRadius: 1 };

  // The session lives in an HttpOnly cookie that this script cannot read; the header marks same-page requests.
  let onSessionEnded = null;
  const api = async (path, options = {}) => {
    const response = await fetch('/admin/api' + path, {
      ...options,
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-Odoo-MCP-Admin': '1', ...(options.headers || {}) },
    });
    const data = response.status === 204 ? null : await response.json().catch(() => ({}));
    if (response.status === 401 && path !== '/session' && onSessionEnded) onSessionEnded();
    if (!response.ok) throw new Error(data.detail || ('Request failed (' + response.status + ')'));
    return data;
  };

  const choiceSx = { display: 'flex', gap: '9px', alignItems: 'flex-start', p: '10px', m: 0, border: '1px solid', borderColor: 'divider', borderRadius: '7px', bgcolor: 'background.default', fontWeight: 400, cursor: 'pointer' };
  const choiceNoteSx = { display: 'block', color: 'text.secondary' };

  const RoleGrid = ({ chosen, onToggle }) => {
    const { groups, labels } = ReactW.useContext(DataContext);
    return h('div', { style: { display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(260px, 1fr))', gap: 12, margin: '12px 0' } },
      groups.map((group) => h(Paper, { elevation: 1, key: group.module, sx: { p: 2, height: '100%', boxSizing: 'border-box' } },
        h(Typography, { variant: 'h6', sx: { mb: 0.5, fontWeight: 600 } }, group.module),
        h(Divider, { sx: { mb: 1 } }),
        h(List, { dense: true, disablePadding: true },
          group.roles.map((role) => {
            const checked = chosen.includes(role);
            return h(ListItem, {
              component: 'label', disablePadding: true, key: role, dense: true,
              sx: {
                cursor: 'pointer',
                display: 'flex', alignItems: 'flex-start', gap: 1, py: 0.75, px: 1,
                borderRadius: 1, my: 0.5,
                borderLeft: (checked ? '3px solid' : '3px solid transparent'),
                borderLeftColor: 'primary.main',
                // Dark mode tints the selected row instead of filling it with the bright accent.
                bgcolor: checked ? ((t) => t.palette.mode === 'dark' ? 'rgba(138, 180, 248, 0.18)' : t.palette.primary.main) : 'transparent',
                color: checked ? ((t) => t.palette.mode === 'dark' ? t.palette.text.primary : t.palette.primary.contrastText) : 'inherit',
              },
            },
              h(ListItemIcon, { sx: { minWidth: 36 } },
                h(Checkbox, {
                  edge: 'start', checked: checked, size: 'small',
                  onChange: () => onToggle(role),
                  sx: checked ? { color: 'inherit', '&.Mui-checked': { color: 'inherit' } } : undefined,
                })),
              h(ListItemText, {
                primary: role,
                secondary: labels[role] || 'No description',
                primaryTypographyProps: { fontWeight: checked ? 700 : 500 },
                secondaryTypographyProps: checked ? { color: 'inherit' } : undefined,
              }));
          })))));
  };

  const InstancePicker = ({ selected, onChange }) => {
    const { records, instances } = ReactW.useContext(DataContext);
    const names = Array.from(new Set([...(instances || []), ...selected.filter((s) => s !== '*')]));
    const specific = names.filter((n) => n !== '*');
    return h('div', { style: { display: 'grid', gap: 8, margin: '8px 0 14px' } },
      h(Box, { component: 'label', sx: choiceSx },
        h('input', { type: 'checkbox', checked: selected.includes('*'), onChange: (e) => onChange(e.target.checked ? ['*'] : selected.filter((s) => s !== '*')) }),
        h('span', null, h('strong', null, 'All instances'), h(Box, { component: 'small', sx: choiceNoteSx }, 'Includes current and future connections'))),
      specific.length === 0 ? h(Typography, { color: 'text.secondary' }, 'No configured Odoo instances yet.') : null,
      specific.map((n) => {
        const rec = records.find((r) => r.name === n);
        const availability = rec ? (rec.active ? 'Active' : 'Inactive · ' + rec.base_url) : 'Not currently configured';
        return h(Box, { component: 'label', key: n, sx: choiceSx },
          h('input', { type: 'checkbox', checked: selected.includes(n), onChange: (e) => {
            if (e.target.checked) onChange(selected.filter((s) => s !== '*').concat(n));
            else onChange(selected.filter((s) => s !== n));
          } }),
          h('span', null, n, h(Box, { component: 'small', sx: choiceNoteSx }, availability)));
      }));
  };

  const Login = ({ onEnter, loading, error }) => {
    const [token, setToken] = ReactW.useState('');
    return h(Box, { sx: { maxWidth: 420, mx: 'auto', py: 6 } },
      h(Paper, { elevation: 3, sx: { p: 4 } },
        h(Typography, { variant: 'h5', sx: { mb: 1 } }, 'Odoo MCP administration'),
        h(Typography, { variant: 'body2', color: 'text.secondary', sx: { mb: 3 } }, 'Enter the existing owner Bearer token. The page trades it for a session that ends after 8 hours or when you sign out, and does not keep the token.'),
        h(TextField, { fullWidth: true, label: 'Owner token', type: 'password', autoComplete: 'current-password', value: token, onChange: (e) => setToken(e.target.value), onKeyDown: (e) => { if (e.key === 'Enter') onEnter(token); }, sx: { mb: 2 }, autoFocus: true }),
        h(Button, { variant: 'contained', fullWidth: true, onClick: () => onEnter(token), disabled: loading }, 'Sign in'),
        error ? h(Typography, { color: 'error', sx: { mt: 2, whiteSpace: 'pre-wrap' } }, error) : null));
  };

  const ConfirmDialog = ({ req, onDone }) => {
    if (!req) return null;
    return h(Dialog, { open: true, onClose: () => onDone(false) },
      h(DialogTitle, null, 'Confirm'),
      h(DialogContent, null, h(DialogContentText, null, req.message)),
      h(DialogActions, null,
        h(Button, { onClick: () => onDone(false) }, 'Cancel'),
        h(Button, { color: 'error', autoFocus: true, onClick: () => onDone(true) }, 'Confirm')));
  };

  const InstanceForm = ({ editingInstance, onReload, onCancel }) => {
    const { notify, confirm } = ReactW.useContext(UIContext);
    const { records, wildcardUsers } = ReactW.useContext(DataContext);
    const isEdit = !!editingInstance;
    const editingActive = isEdit ? (records.find((r) => r.name === editingInstance) || {}).active !== false : true;
    const emptyForm = { name: '', base_url: '', database: '', username: '', company: '', api_key: '' };
    const [f, setF] = ReactW.useState(emptyForm);
    const [apiType, setApiType] = ReactW.useState('json2');
    const apiTypeRequired = apiType === 'xmlrpc';
    const [clearKey, setClearKey] = ReactW.useState(false);
    const [testedKey, setTestedKey] = ReactW.useState(null);
    const [testMsg, setTestMsg] = ReactW.useState('');
    const [testDisabled, setTestDisabled] = ReactW.useState(false);
    const [testing, setTesting] = ReactW.useState(false);
    const [saving, setSaving] = ReactW.useState(false);

    ReactW.useEffect(() => {
      if (isEdit) {
        const r = records.find((x) => x.name === editingInstance) || {};
        setF({ name: editingInstance, base_url: r.base_url || '', database: r.database || '', username: r.username || '', company: r.company || '', api_key: '' });
        setApiType(r.api_type || 'json2'); setClearKey(false);
      } else {
        setF(emptyForm);
        setApiType('json2'); setClearKey(false);
      }
      setTestDisabled(false);
      suggestCompanies([]);
      invalidateTest();
    }, [editingInstance]);

    const invalidateTest = () => { setTestedKey(null); setTestMsg(''); };
    const set = (k) => (e) => { invalidateTest(); setF((s) => ({ ...s, [k]: e.target.value })); };
    const payload = () => ({
      name: f.name.trim(), base_url: f.base_url.trim(), api_type: apiType,
      database: f.database.trim(), username: f.username.trim(),
      company: f.company.trim(), api_key: f.api_key || '', clear_api_key: clearKey,
    });
    const payloadKey = () => JSON.stringify(payload());
    const suggestCompanies = (names) => {
      const dl = document.getElementById('company-suggestions');
      if (!dl) return;
      dl.innerHTML = (names || []).map((n) => '<option value="' + String(n).replace(/"/g, '&quot;') + '"></option>').join('');
    };

    const test = async () => {
      if (!f.name.trim() || !f.base_url.trim() || (apiTypeRequired && (!f.database.trim() || !f.username.trim())) || (!isEdit && !f.api_key)) {
        notify('Fill in all required fields.', 'error'); return;
      }
      const started = payloadKey();
      setTesting(true); setTestMsg('');
      try {
        const res = await api('/instances/test', { method: 'POST', body: JSON.stringify(payload()) });
        if (started !== payloadKey()) throw new Error('Settings changed during the test. Test again before saving.');
        setTestedKey(started);
        suggestCompanies(res.companies || []);
        const msg = (res.message || '') + (res.warning ? ' Warning: ' + res.warning : '');
        setTestMsg(msg);
        notify(msg, res.warning ? 'warning' : 'success');
      } catch (e) { notify(e.message, 'error'); setTestedKey(null); }
      finally { setTesting(false); }
    };

    const onClearChange = (checked) => {
      setClearKey(checked);
      invalidateTest();
      const disabled = checked && !editingActive;
      setTestDisabled(disabled);
      if (checked && !editingActive) {
        setTestedKey(JSON.stringify({ ...payload(), clear_api_key: true }));
        notify('This inactive instance can have its saved key removed without a connection test.', 'success');
      }
    };

    const save = async () => {
      const p = payload();
      if (testedKey !== payloadKey()) { invalidateTest(); notify('Test the current connection settings successfully before saving.', 'error'); return; }
      if (!isEdit && wildcardUsers > 0) {
        const ok = await confirm('Users with * access will also gain access to this new Odoo instance. Add it anyway?');
        if (!ok) return;
      }
      if (p.clear_api_key && isEdit && !editingActive) {
        const ok = await confirm('Remove the saved API key from this inactive instance?');
        if (!ok) return;
      }
      setSaving(true);
      try {
        if (isEdit) await api('/instances/' + encodeURIComponent(editingInstance), { method: 'PUT', body: JSON.stringify(p) });
        else await api('/instances', { method: 'POST', body: JSON.stringify(p) });
        notify('Instance saved.', 'success');
        setF(emptyForm); setApiType('json2'); setClearKey(false); setTestDisabled(false); invalidateTest();
        onCancel();
        await onReload();
      } catch (e) { notify(e.message, 'error'); }
      finally { setSaving(false); }
    };

    const title = isEdit ? 'Edit instance' : 'Add an instance';
    const keyDisabled = clearKey && !editingActive;
    return h(Paper, { elevation: 1, component: 'section', 'aria-label': title, sx: { p: 3 } },
      h(Typography, { variant: 'h6', component: 'h2', sx: { mb: 2 } }, title),
      h(TextField, { label: 'Instance key', value: f.name, onChange: set('name'), required: !isEdit, disabled: isEdit, inputProps: { maxLength: 64, autoComplete: 'off' }, helperText: 'Letters, numbers, hyphens, or underscores; no spaces.', fullWidth: true, sx: { mb: 2 } }),
      h(TextField, { label: 'Odoo base URL (HTTPS)', placeholder: 'https://odoo.example.com', value: f.base_url, onChange: set('base_url'), required: true, fullWidth: true, sx: { mb: 2 } }),
      h(FormControl, { fullWidth: true, sx: { mb: 2 } },
        h(InputLabel, { id: 'api-type-label' }, 'API mode'),
        h(Select, { labelId: 'api-type-label', label: 'API mode', value: apiType, onChange: (e) => { setApiType(e.target.value); invalidateTest(); } },
          h(MenuItem, { value: 'json2' }, 'JSON-2 (Odoo 19+)'),
          h(MenuItem, { value: 'xmlrpc' }, 'XML-RPC (Odoo 15/18)'))),
      h(TextField, { label: 'Database', value: f.database, onChange: set('database'), required: apiTypeRequired, helperText: apiTypeRequired ? 'Required for XML-RPC' : 'Optional for JSON-2', fullWidth: true, sx: { mb: 2 } }),
      h(TextField, { label: 'Odoo username/login', value: f.username, onChange: set('username'), required: apiTypeRequired, fullWidth: true, sx: { mb: 2 } }),
      h(TextField, { label: 'Company (optional)', value: f.company, onChange: set('company'), inputProps: { list: 'company-suggestions', maxLength: 255, autoComplete: 'off' }, helperText: 'Restrict this connection to an exact Odoo company name. Leave blank for all companies.', fullWidth: true, sx: { mb: 2 } }),
      h(TextField, { label: 'API key', type: 'password', autoComplete: 'new-password', value: f.api_key, onChange: set('api_key'), required: !isEdit, disabled: keyDisabled, helperText: isEdit ? 'Leave blank to keep the saved key.' : 'The MCP uses this Odoo API key to connect. It is never displayed after saving.', fullWidth: true, sx: { mb: 1 } }),
      h('label', { style: { display: 'flex', alignItems: 'center', gap: 8, margin: '8px 0 12px', fontWeight: 600 } },
        h('input', { type: 'checkbox', checked: clearKey, onChange: (e) => onClearChange(e.target.checked) }),
        h('span', null, 'Remove the saved API key')),
      testMsg ? h(Alert, { severity: testMsg.indexOf('Warning') >= 0 ? 'warning' : 'success', sx: { mb: 2 } }, testMsg) : null,
      // In the side panel the actions stay visible at the bottom while the fields scroll.
      h(Box, { sx: { display: 'flex', flexWrap: 'wrap', gap: 1, position: { md: 'sticky' }, bottom: { md: 0 }, zIndex: 1, bgcolor: 'background.paper', pt: 1.5, pb: { md: 3 }, mb: { md: -3 }, borderTop: { md: '1px solid' }, borderColor: { md: 'divider' } } },
        h(Button, { variant: 'contained', onClick: test, disabled: testDisabled || testing }, testing ? 'Testing…' : 'Test connection'),
        h(Button, { variant: 'contained', onClick: save, disabled: testedKey === null || saving }, 'Save instance'),
        isEdit ? h(Button, { variant: 'outlined', onClick: onCancel }, 'Cancel edit') : null));
  };

  const InstanceRecordCard = ({ item, selected, onEdit, onReload }) => {
    const { notify, confirm } = ReactW.useContext(UIContext);
    const [acc, setAcc] = ReactW.useState({ username: item.username || 'not known yet', warning: null });
    ReactW.useEffect(() => {
      if (!item.active) return;
      let cancelled = false;
      api('/instances/' + encodeURIComponent(item.name) + '/access').then((r) => { if (!cancelled) setAcc({ username: r.username || 'unknown', warning: null }); })
        .catch((e) => { if (!cancelled) setAcc((s) => ({ ...s, warning: 'Could not check this connection: ' + e.message })); });
      return () => { cancelled = true; };
    }, [item.name, item.active]);
    const toggle = async () => {
      if (item.active) {
        const ok = await confirm('Deactivate ' + item.name + '? MCP requests to this instance will stop. Existing user access assignments are retained.');
        if (!ok) return;
      }
      try {
        await api('/instances/' + encodeURIComponent(item.name) + '/status', { method: 'PUT', body: JSON.stringify({ active: !item.active }) });
        await onReload();
        notify(item.active ? 'Instance deactivated.' : 'Instance reactivated.', 'success');
      } catch (e) { notify(e.message, 'error'); }
    };
    const detail = (label, value) => h(Typography, { variant: 'body2', color: 'text.secondary', sx: { overflowWrap: 'anywhere' } },
      h('strong', { style: { fontWeight: 500 } }, label + ': '), value);
    return h(Paper, {
      variant: 'outlined', component: 'article', 'aria-current': selected ? 'true' : undefined,
      sx: { p: 2, mb: 2, borderColor: selected ? 'primary.main' : undefined, boxShadow: selected ? (t) => '0 0 0 1px ' + t.palette.primary.main : 'none' },
    },
      h(Box, { sx: { display: 'flex', alignItems: 'center', gap: 1, flexWrap: 'wrap', mb: 1 } },
        h(Typography, { variant: 'h6', component: 'h3', sx: { overflowWrap: 'anywhere' } }, item.name),
        h(Chip, { size: 'small', label: item.active ? 'active' : 'inactive', color: item.active ? 'success' : 'default', variant: 'outlined' }),
        selected ? h(Chip, { size: 'small', label: 'editing', color: 'primary' }) : null),
      detail('URL', item.base_url),
      h(Box, { sx: { display: 'grid', gridTemplateColumns: { xs: '1fr', sm: '1fr 1fr' }, columnGap: 2 } },
        detail('Database', item.database || 'not specified'),
        detail('Connection mode', item.api_type),
        detail('API key', item.api_key_configured ? 'configured' : 'not configured'),
        detail('Odoo user', acc.username)),
      detail(item.company ? 'Company' : 'Companies', item.company ? 'restricted to ' + item.company : 'all enabled for the Odoo user'),
      acc.warning ? h(Typography, { variant: 'body2', color: 'error', sx: { mt: 0.5 } }, acc.warning) : null,
      h(Box, { sx: { display: 'flex', flexWrap: 'wrap', gap: 1, mt: 1.5 } },
        h(Button, { onClick: onEdit, variant: 'outlined', size: 'small', disabled: selected }, 'Edit'),
        h(Button, { onClick: toggle, size: 'small', color: item.active ? 'error' : 'primary' }, item.active ? 'Deactivate' : 'Reactivate')));
  };

  const ConnectionsView = () => {
    const { refresh } = ReactW.useContext(UIContext);
    const { records, wildcardUsers } = ReactW.useContext(DataContext);
    const [editing, setEditing] = ReactW.useState(null);
    const formRef = ReactW.useRef(null);
    const onReload = async () => { await refresh(); };
    const edit = (name) => {
      setEditing(name);
      // On narrow screens the form sits above the list; bring it into view.
      if (formRef.current && window.matchMedia('(max-width: 899.95px)').matches) {
        formRef.current.scrollIntoView({ behavior: 'smooth', block: 'start' });
      }
    };
    return h(ReactW.Fragment, null,
      h(Typography, { variant: 'h5', sx: { mb: 1 } }, 'Odoo connections'),
      h(Typography, { color: 'text.secondary', sx: { mb: 2 } }, 'Instance connections are stored outside the project source, in the private MCP data directory. API keys are never displayed after saving.'),
      wildcardUsers ? h(Alert, { severity: 'warning', sx: { mb: 2 } }, wildcardUsers + ' active user(s) have * access and will also gain access to any new instance. Review their scopes after adding one.') : null,
      // List-detail layout: the list on the left, the add/edit form beside it; stacked, form first, on narrow screens.
      h(Box, { sx: { display: 'grid', gridTemplateColumns: { xs: 'minmax(0, 1fr)', md: 'minmax(0, 1fr) minmax(360px, 420px)' }, gap: 3, alignItems: 'start' } },
        h(Box, { component: 'section', 'aria-labelledby': 'configured-instances', sx: { minWidth: 0, order: { xs: 2, md: 1 } } },
          h(Typography, { id: 'configured-instances', variant: 'h6', component: 'h2', sx: { mb: 1 } }, 'Configured instances'),
          (records || []).length === 0 ? h(Typography, { color: 'text.secondary' }, 'No configured Odoo instances yet.') : null,
          (records || []).map((item) => h(InstanceRecordCard, { key: item.name, item: item, selected: item.name === editing, onEdit: () => edit(item.name), onReload: onReload }))),
        h(Box, { ref: formRef, sx: { order: { xs: 1, md: 2 }, position: { md: 'sticky' }, top: { md: 16 }, maxHeight: { md: 'calc(100vh - 32px)' }, overflowY: { md: 'auto' }, scrollMarginTop: 16 } },
          h(InstanceForm, { editingInstance: editing, onReload: onReload, onCancel: () => setEditing(null) }))));
  };

  const UserCard = ({ user, onReload }) => {
    const { notify, confirm } = ReactW.useContext(UIContext);
    const [roles, setRoles] = ReactW.useState(user.roles || []);
    const [instances, setInstances] = ReactW.useState(user.instances || ['*']);
    const [tokens, setTokens] = ReactW.useState([]);
    const toggleRole = (role) => setRoles((rs) => rs.includes(role) ? rs.filter((r) => r !== role) : [...rs, role]);
    const saveRoles = async () => {
      try { await api('/users/' + encodeURIComponent(user.username), { method: 'PATCH', body: JSON.stringify({ roles }) }); await onReload(); notify('Roles saved.', 'success'); }
      catch (e) { notify(e.message, 'error'); }
    };
    const saveInstances = async () => {
      if (instances.length === 0) { notify('Select at least one Odoo instance or All instances.', 'error'); return; }
      try { await api('/users/' + encodeURIComponent(user.username) + '/instances', { method: 'PUT', body: JSON.stringify({ instances }) }); await onReload(); notify('Instance access saved.', 'success'); }
      catch (e) { notify(e.message, 'error'); }
    };
    const rotate = async () => {
      const ok = await confirm('Replace the token for ' + user.username + '? Their old token will stop working immediately.');
      if (!ok) return;
      try { const res = await api('/users/' + encodeURIComponent(user.username) + '/rotate-token', { method: 'POST' }); setTokens((t) => [...t, res.token]); notify('Token rotated.', 'success'); }
      catch (e) { notify(e.message, 'error'); }
    };
    const revoke = async () => {
      const ok = await confirm('Revoke access for ' + user.username + '? Their token will stop working immediately.');
      if (!ok) return;
      try { await api('/users/' + encodeURIComponent(user.username), { method: 'DELETE' }); await onReload(); notify('Access revoked.', 'success'); }
      catch (e) { notify(e.message, 'error'); }
    };
    return h(Paper, { variant: 'outlined', sx: { p: 3, mb: 2 } },
      h(Typography, { variant: 'h6' }, user.username),
      (roles || []).map((r) => h(Chip, { key: r, label: r, size: 'small', variant: 'outlined', sx: { mr: 0.5, mb: 0.5 } })),
      h(Divider, { sx: { my: 2 } }),
      h(Typography, { variant: 'subtitle1' }, 'Roles and functions'),
      h(RoleGrid, { chosen: roles, onToggle: toggleRole }),
      h(Button, { variant: 'outlined', onClick: saveRoles, sx: { mt: 1 } }, 'Save roles'),
      h(Divider, { sx: { my: 2 } }),
      h(Typography, { variant: 'subtitle1' }, 'Allowed Odoo instances'),
      h(InstancePicker, { selected: instances, onChange: setInstances }),
      h(Button, { variant: 'outlined', onClick: saveInstances, color: 'secondary' }, 'Save instance access'),
      h(Divider, { sx: { my: 2 } }),
      h(Button, { variant: 'outlined', onClick: rotate, color: 'secondary', sx: { mr: 1 } }, 'Rotate token'),
      h(Button, { variant: 'outlined', onClick: revoke, color: 'error' }, 'Revoke access'),
      tokens.map((t) => h(Typography, { key: t, sx: { ...tokenBoxSx, mt: 2, wordBreak: 'break-all', p: 2 } }, 'Copy now; it will not be shown again. ' + t)));
  };

  const UsersView = () => {
    const { notify, refresh } = ReactW.useContext(UIContext);
    const { users } = ReactW.useContext(DataContext);
    const [creating, setCreating] = ReactW.useState(false);
    const [username, setUsername] = ReactW.useState('');
    const [chosenInstances, setChosenInstances] = ReactW.useState([]);
    const [chosenRoles, setChosenRoles] = ReactW.useState(['viewer']);
    const [tokenResult, setTokenResult] = ReactW.useState(null);
    const create = async () => {
      const name = username.trim();
      if (!name) { notify('Enter a username.', 'error'); return; }
      if (chosenInstances.length === 0) { notify('Select at least one Odoo instance or All instances.', 'error'); return; }
      try {
        const res = await api('/users', { method: 'POST', body: JSON.stringify({ username: name, roles: chosenRoles, instances: chosenInstances }) });
        setTokenResult({ username: res.username, token: res.token });
        setUsername(''); setChosenInstances([]); setChosenRoles(['viewer']);
        await refresh();
        notify('User created.', 'success');
      } catch (e) { notify(e.message, 'error'); }
    };
    const copyToken = async () => {
      try { await navigator.clipboard.writeText(tokenResult.token); notify('Token copied.', 'success'); }
      catch (e) { notify('Could not copy the token. Select and copy it manually.', 'error'); }
    };
    const revoked = (users || []).filter((u) => !u.active);
    return h(ReactW.Fragment, null,
      h(Typography, { variant: 'h5', sx: { mb: 1 } }, 'Users and access'),
      h(Typography, { color: 'text.secondary', sx: { mb: 2 } },
      h('span', null, 'Ticket access: ', h('strong', null, 'viewer'), ' grants search/read; add ', h('strong', null, 'support_ticket_editor'), ' to allow changes.')),
      h(Accordion, { expanded: creating, onChange: (e, isOpen) => setCreating(isOpen) },
        h(AccordionSummary, null, h(Typography, null, 'Add a user')),
        h(AccordionDetails, null,
          h(TextField, { label: 'Username', value: username, onChange: (e) => setUsername(e.target.value), required: true, inputProps: { maxLength: 64, autoComplete: 'off' }, fullWidth: true, sx: { mb: 2 } }),
          h(Typography, { variant: 'subtitle1', sx: { mt: 1 } }, 'Allowed Odoo instances'),
          h(InstancePicker, { selected: chosenInstances, onChange: setChosenInstances }),
          h(Typography, { color: 'text.secondary' }, 'Choose one or more active connections. “All instances” also grants access to future connections.'),
          h(Typography, { variant: 'subtitle1', sx: { mt: 2 } }, 'Roles and functions'),
          h(RoleGrid, { chosen: chosenRoles, onToggle: (role) => setChosenRoles((rs) => rs.includes(role) ? rs.filter((r) => r !== role) : [...rs, role]) }),
          h(Button, { variant: 'contained', onClick: create }, 'Create user and generate token'),
          tokenResult ? h(Box, { sx: { ...tokenBoxSx, mt: 2, p: 2 } },
            h(Typography, null, 'Copy this token now. It will not be shown again.'),
            h(Typography, { sx: { mt: 1, mb: 1, wordBreak: 'break-all' } }, tokenResult.token),
            h(Button, { size: 'small', onClick: copyToken }, 'Copy token')) : null)),
      h(Typography, { variant: 'h6', sx: { mt: 3, mb: 1 } }, 'Enabled users'),
      ((users || []).filter((u) => u.active)).map((u) => h(UserCard, { key: u.username, user: u, onReload: refresh })),
      revoked.length ? h(Accordion, null,
        h(AccordionSummary, null, h(Typography, null, 'Revoked users (' + revoked.length + ')')),
        h(AccordionDetails, null, (revoked).map((u) => h(Typography, { key: u.username }, u.username)))) : null);
  };

  const ThemeToggle = ({ mode, onToggle, color }) =>
    h(Button, { color: color || 'inherit', onClick: onToggle, 'aria-pressed': mode === 'dark' },
      mode === 'dark' ? 'Light mode' : 'Dark mode');

  const Main = ({ data, view, setView, signOut, themeToggle }) =>
    h(ReactW.Fragment, null,
      h(AppBar, { position: 'static', color: 'primary' },
        h(Toolbar, { sx: { gap: 1, flexWrap: 'wrap' } },
          h(Typography, { variant: 'h6', component: 'h1', sx: { flexGrow: 1 } }, 'Odoo MCP administration'),
          themeToggle,
          h(Button, { color: 'inherit', onClick: signOut }, 'Sign out'))),
      h(Tabs, { value: view, onChange: (e, v) => v && setView(v) },
        h(Tab, { label: 'Odoo connections', value: 'connections' }),
        h(Tab, { label: 'Users and access', value: 'users' })),
      h(Box, { sx: { mt: 3 } },
        view === 'connections' ? h(ConnectionsView, null) : h(UsersView, null)));

  const App = () => {
    const [ui, setUi] = ReactW.useState({ snackbar: { open: false, message: '', severity: 'success' }, confirm: null, loginError: '' });
    const [data, setData] = ReactW.useState(null);
    const [view, setView] = ReactW.useState('connections');
    const [loading, setLoading] = ReactW.useState(false);
    // Follow the system setting until the administrator picks a mode; the choice is kept in this browser.
    const prefersDark = useMediaQuery('(prefers-color-scheme: dark)', { noSsr: true });
    const [savedMode, setSavedMode] = ReactW.useState(() => localStorage.getItem(THEME_KEY));
    const mode = savedMode === 'light' || savedMode === 'dark' ? savedMode : (prefersDark ? 'dark' : 'light');
    const theme = ReactW.useMemo(() => makeTheme(mode), [mode]);
    const toggleMode = () => {
      const next = mode === 'dark' ? 'light' : 'dark';
      localStorage.setItem(THEME_KEY, next); setSavedMode(next);
    };

    const notify = ReactW.useCallback((message, severity) => { setUi((u) => ({ ...u, snackbar: { open: true, message, severity: severity || 'success' } })); }, []);
    const confirm = ReactW.useCallback((message) => new Promise((resolve) => setUi((u) => ({ ...u, confirm: { message, resolve } }))), []);
    const refresh = ReactW.useCallback(async () => {
      const instances = await api('/instances');
      const users = await api('/users');
      setData((d) => ({ ...d, instances: instances.instances, records: instances.records, wildcardUsers: instances.wildcard_users, users: users.users }));
    }, []);
    const uiCtx = ReactW.useMemo(() => ({ notify, confirm, refresh }), [notify, confirm, refresh]);

    const load = async () => {
      const roles = await api('/roles');
      const instances = await api('/instances');
      const users = await api('/users');
      setData({ groups: roles.groups, labels: roles.labels, instances: instances.instances, records: instances.records, wildcardUsers: instances.wildcard_users, users: users.users });
    };
    onSessionEnded = () => { setData(null); setUi((u) => ({ ...u, loginError: 'The session ended. Sign in again.' })); };
    const enter = async (raw) => {
      const tok = (raw || '').trim();
      if (!tok) { setUi((u) => ({ ...u, loginError: 'Enter the owner token.' })); return; }
      setLoading(true);
      setUi((u) => ({ ...u, loginError: '' }));
      try {
        // The token is sent once, to open the session, and is not kept.
        await api('/session', { method: 'POST', headers: { Authorization: 'Bearer ' + tok } });
        await load();
      } catch (e) {
        setUi((u) => ({ ...u, loginError: e.message }));
      } finally { setLoading(false); }
    };
    ReactW.useEffect(() => {
      sessionStorage.removeItem(LEGACY_TOKEN_KEY);
      // Resume an open session after a reload; without one, the sign-in form stays.
      api('/session').then(load, () => {}).catch((e) => setUi((u) => ({ ...u, loginError: e.message })));
    }, []);
    const signOut = async () => {
      try { await api('/session', { method: 'DELETE' }); } finally { location.reload(); }
    };

    return h(ThemeProvider, { theme: theme },
      h(CssBaseline, { enableColorScheme: true }),
      h(Box, { component: 'main', sx: { maxWidth: 1160, mx: 'auto', py: 4, px: { xs: 2, md: 3 } } },
        !data ? h(ReactW.Fragment, null,
            h(Box, { sx: { display: 'flex', justifyContent: 'flex-end' } }, h(ThemeToggle, { mode, onToggle: toggleMode, color: 'primary' })),
            h(Login, { onEnter: enter, loading: loading, error: ui.loginError }))
          : h(UIContext.Provider, { value: uiCtx },
              h(DataContext.Provider, { value: data },
                h(Main, { data: data, view: view, setView: setView, signOut: signOut, themeToggle: h(ThemeToggle, { mode, onToggle: toggleMode }) })))),
      h(Snackbar, { open: ui.snackbar.open, autoHideDuration: ui.snackbar.severity === 'error' ? null : 6000, onClose: () => setUi((u) => ({ ...u, snackbar: { ...u.snackbar, open: false } })), anchorOrigin: { vertical: 'bottom', horizontal: 'left' } },
        h(Alert, { severity: ui.snackbar.severity, variant: 'filled', sx: { width: '100%' }, onClose: () => setUi((u) => ({ ...u, snackbar: { ...u.snackbar, open: false } })) }, ui.snackbar.message)),
      h(ConfirmDialog, { req: ui.confirm, onDone: (ok) => { if (ui.confirm) ui.confirm.resolve(ok); setUi((u) => ({ ...u, confirm: null })); } }));
  };

  const root = ReactDOM.createRoot(document.getElementById('root'));
  root.render(h(App, null));
})();

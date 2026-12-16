/*
 *  URF dashboard: the admin page. It logs in over the dashboard's WebSocket
 *  with the [Admin] Password from urfd.ini and sends the admin socket's
 *  commands the same way; the login is a token kept for this browser tab.
 */
(function () {
'use strict';

var URF = window.URF, h = URF.h;
var q = function (id) { return document.getElementById(id); };
var TOKEN_KEY = 'urf-admin-token';
// The router provides a fresh root on every mount; auth replies belong to that root.
var mountRoot = null, refreshTimer = null;

// urfd's answer when the login is missing or ran out
function authLost(resp) { return resp.code === 'auth'; }

function getToken() { try { return sessionStorage.getItem(TOKEN_KEY) || ''; } catch (e) { return ''; } }
function setToken(t) { try { if (t) sessionStorage.setItem(TOKEN_KEY, t); else sessionStorage.removeItem(TOKEN_KEY); } catch (e) {} }

// everything shown here may come from outside (hotspot config, node info,
// host names), so it goes into the page escaped
var esc = h;
// a value as a quoted JavaScript argument inside an onclick="..." attribute
function jsArg(v) { return esc(JSON.stringify(String(v === undefined || v === null ? '' : v))); }

// a command for urfd; a login that ran out shows the login again
function adminPost(cmd, args, callback) {
    URF.request(cmd, args).then(function (resp) {
        if (authLost(resp)) { setToken(''); showLogin(); }
        if (callback) callback(resp);
    });
}

// a command of a plugin: {"cmd": "plugin", "name": ..., "command": ..., args}
function pluginPost(name, command, args, callback) {
    var a = Object.assign({}, args || {});
    delete a.cmd; delete a.token; delete a.id; delete a.name; delete a.command;
    a.name = name; a.command = command;
    adminPost('plugin', a, callback);
}

// the plugins of urfd by their protocol name in lower case, from the status
var pluginNames = {};
function pluginProtoName(p) { return pluginNames[p]; }

function display(id, on) { var e = q(id); if (e) e.style.display = on ? '' : 'none'; }
function val(id) { var e = q(id); return e ? e.value : ''; }
function setVal(id, v) { var e = q(id); if (e) e.value = v; }
function tbody(id) { var e = q(id); if (e) e.innerHTML = ''; return e; }
function append(e, html) { if (e) e.insertAdjacentHTML('beforeend', html); }

// a select's options, keeping what was chosen
function fillSelect(id, items) {
    var s = q(id); if (!s) return;
    var cur = s.value;
    s.innerHTML = items.map(function (it) { return '<option value="' + esc(it[0]) + '">' + esc(it[1]) + '</option>'; }).join('');
    if (cur && items.some(function (it) { return String(it[0]) === cur; })) s.value = cur;
}

function showLogin() {
    cancelBMEdit();
    cfgReset();
    urfPeers.reset();
    xlxPeers.reset();
    resetSoftwareUpdate();
    stopRefresh();
    display('admin-content', false);
    display('admin-login', true);
    q('software-update-login-note').textContent = softwareUpdateTarget && !softwareUpdateTarget.dismissed
        ? 'Sign in to check the update result.' : '';
}

function stopRefresh() { if (refreshTimer) { clearInterval(refreshTimer); refreshTimer = null; } }
function activeAdminContent() {
    var content = q('admin-content');
    return mountRoot && content && content.style.display !== 'none' ? content : null;
}

function showAdmin() {
    logLines = []; logSeq = 0; logStart = 0; logFilter = '';
    display('admin-login', false);
    display('admin-content', true);
    refreshStatus();
    refreshTGList();
    refreshDcsMapList();
    refreshYsfMapList();
    urfPeers.activate();
    xlxPeers.activate();
    softwareUpdateView = { serial: 0 };
    q('software-update-status').textContent = 'Checking software update status…';
    refreshSoftwareUpdate();
    refreshSvxsUserList();
    refreshMmdvmUserList();
    refreshAccessLists();
    refreshTCStats();
    refreshCredentials();
    refreshLog();
    refreshBMManager();
    if (!cfgRevision && !cfgBusy) refreshGeneralConfig();

    // Auto-refresh every 10s
    stopRefresh();
    refreshTimer = setInterval(function () {
        if (document.hidden) return;
        var editor = q('bm-edit-panel');

        if (!bmSaving && !bmBridgeBusy &&
            editor && editor.style.display === 'none') {
            refreshBMManager();
        }

        refreshTGList();
        refreshDcsMapList();
        refreshYsfMapList();
        urfPeers.refresh();
        xlxPeers.refresh();
        refreshSoftwareUpdate();
        refreshSvxsUserList();
        refreshMmdvmUserList();
        refreshMmdvmPeerList();
        refreshSvxsPeerList();
        refreshPluginSections();
        refreshTCStats();
        refreshCredentials();
        refreshLog();
    }, 10000);
}

// the login of this tab again, after a reload or a new connection
function resume() {
    var root = mountRoot, t = getToken();
    if (!t) { showLogin(); return; }
    URF.request('auth', { token: t }).then(function (resp) {
        if (mountRoot !== root) return;
        if (resp.status === 'ok') showAdmin();
        else {
            if (authLost(resp)) setToken('');
            showLogin();
            if (resp.message && !authLost(resp)) {
                q('login-error').textContent = resp.message;
                display('login-error', true);
            }
        }
    });
}

function doLogin() {
    var root = mountRoot, pw = val('admin-password');
    URF.request('auth', { user: val('admin-user').trim(), password: pw }).then(function (resp) {
        if (mountRoot !== root) return;
        if (resp.status === 'ok' && resp.token) {
            setToken(resp.token);
            setVal('admin-password', '');
            display('login-error', false);
            showAdmin();
        } else {
            q('login-error').textContent = resp.message || 'Not accepted. Use [Admin] User and Password from urfd.ini.';
            display('login-error', true);
        }
    });
}

function doLogout() {
    cancelBMEdit();
    stopRefresh();
    urfPeers.reset();
    xlxPeers.reset();
    saveSoftwareUpdateTarget(null);
    resetSoftwareUpdate();
    URF.request('logout').then(function () {
        setToken('');
        showLogin();
    });
}

function refreshTGList() {
    adminPost('tg_list', {}, function (resp) {
        var body = tbody('tg-table-body');
        if (resp.status === 'ok' && resp.mappings) {
            resp.mappings.forEach(function (m) {
                var typeLabel;
                if (m['static'] && m['primary']) typeLabel = 'static';
                else if (m['static'] && !m['primary']) typeLabel = '<span class="muted">static, secondary</span>';
                else if (m['primary']) typeLabel = '<span class="state-dyn">dynamic</span>';
                else typeLabel = '<span class="state-dyn">dynamic, secondary</span>';

                var timeoutStr = m['static'] ? '<span class="muted">none</span>' : formatSeconds(m.remaining);
                var actions = '';
                // an MMDVMClient mapping belongs to one connection: "mmdvmclient2" names it
                var proto = m.protocol;
                if (m.protocol === 'mmdvmclient' && m.client > 1) proto = 'mmdvmclient' + parseInt(m.client, 10);
                if (!m['static']) {
                    actions += '<button class="btn small danger" onclick="URFAdmin.removeTG(' + jsArg(proto) + ',' + parseInt(m.tg, 10) + ')">Remove</button> ';
                }
                if (m.protocol === 'mmdvmclient' && !m['static']) {
                    actions += '<button class="btn small" onclick="URFAdmin.doKerchunk(' + parseInt(m.tg, 10) + ',' + parseInt(m.client || 1, 10) + ')" title="Send kerchunk to the master">Kerchunk</button>';
                }
                var dirStr = m['primary'] ? 'TX/RX' : 'RX';
                append(body,
                    '<tr>' +
                    '<td>' + (m.client_name ? esc(m.client_name) + ' <span class="muted">' + esc(m.network || '') + '</span>'
                        : esc({ mmdvmclient: 'MMDVMClient', svxreflector: 'SvxReflector', svx: 'SVX' }[m.protocol] || pluginProtoName(m.protocol) || m.protocol)) + '</td>' +
                    '<td>' + esc(m.tg) + '</td>' +
                    '<td>' + esc(m.module) + '</td>' +
                    '<td>' + esc(m.ts || '-') + '</td>' +
                    '<td>' + typeLabel + '</td>' +
                    '<td>' + dirStr + '</td>' +
                    '<td class="nw">' + timeoutStr + '</td>' +
                    '<td class="nw">' + actions + '</td>' +
                    '</tr>'
                );
            });
        }
        if (resp.mappings && resp.mappings.length === 0) {
            append(body, '<tr class="empty"><td colspan="8">No TG mappings configured</td></tr>');
        }
    });
}

function addTG() {
    var data = {
        protocol: val('add-protocol'),
        tg: parseInt(val('add-tg'), 10),
        module: val('add-module'),
        ttl: parseInt(val('add-ttl'), 10) || 900
    };
    var ts = parseInt(val('add-ts'), 10);
    if (ts) data.ts = ts;
    adminPost('tg_add', data, function (resp) {
        showAlert(resp);
        if (resp.status === 'ok') refreshTGList();
    });
}

function removeTG(protocol, tg) {
    adminPost('tg_remove', { protocol: protocol, tg: tg }, function (resp) {
        showAlert(resp);
        if (resp.status === 'ok') refreshTGList();
    });
}

function doKerchunk(tg, client) {
    adminPost('kerchunk', { tg: tg, client: client || 1 }, function (resp) {
        showAlert(resp);
        if (resp.status === 'ok') refreshTGList();
    });
}

function doReconnect(protocol, client) {
    var data = { protocol: protocol };
    if (client) data.client = client;
    adminPost('reconnect', data, function (resp) { showAlert(resp); });
}

function refreshDcsMapList() {
    // aggregate all D-Star client mappings (DCS, DExtra, DPlus)
    var allMappings = [], pending = 3;
    function renderAll() {
        if (--pending > 0) return;
        var body = tbody('dcs-map-table-body');
        allMappings.forEach(function (m) {
            var connLabel = m.connected ? '<span class="state-ok">connected</span>' : '<span class="state-bad">disconnected</span>';
            append(body,
                '<tr>' +
                '<td>' + esc(m.proto) + '</td>' +
                '<td>' + esc(m.host) + ':' + esc(m.port) + '</td>' +
                '<td>' + esc(m.remote_module) + '</td>' +
                '<td>' + esc(m.local_module) + '</td>' +
                '<td>' + connLabel + '</td>' +
                '<td><button class="btn small danger" onclick="URFAdmin.removeDstarMap(' + jsArg(m.proto_key) + ',' + jsArg(m.local_module) + ')">Remove</button></td>' +
                '</tr>'
            );
        });
        if (allMappings.length === 0) append(body, '<tr class="empty"><td colspan="6">No D-Star client mappings configured</td></tr>');
    }
    [
        { cmd: 'dcs_map_list', proto: 'DCS', key: 'dcs' },
        { cmd: 'dextra_map_list', proto: 'DExtra', key: 'dextra' },
        { cmd: 'dplus_map_list', proto: 'DPlus', key: 'dplus' }
    ].forEach(function (p) {
        adminPost(p.cmd, {}, function (resp) {
            if (resp.status === 'ok' && resp.mappings) {
                resp.mappings.forEach(function (m) { m.proto = p.proto; m.proto_key = p.key; allMappings.push(m); });
            }
            renderAll();
        });
    });
}

var portDefaults = { dcs: 30051, dextra: 30001, dplus: 20001 };

function addDcsMap() {
    var proto = val('dcs-proto');
    var data = {
        host: val('dcs-host'),
        port: parseInt(val('dcs-port'), 10) || portDefaults[proto] || 30051,
        remote_module: val('dcs-remote-mod'),
        local_module: val('dcs-local-mod')
    };
    adminPost(proto + '_map_add', data, function (resp) {
        showAlert(resp);
        if (resp.status === 'ok') refreshDcsMapList();
    });
}

function removeDstarMap(protoKey, localMod) {
    if (['dcs', 'dextra', 'dplus'].indexOf(protoKey) < 0) return;
    adminPost(protoKey + '_map_remove', { local_module: localMod }, function (resp) {
        showAlert(resp);
        if (resp.status === 'ok') refreshDcsMapList();
    });
}

function refreshYsfMapList() {
    adminPost('ysf_map_list', {}, function (resp) {
        var body = tbody('ysf-map-table-body');
        if (resp.status === 'ok' && resp.mappings) {
            resp.mappings.forEach(function (m) {
                var connLabel = m.connected ? '<span class="state-ok">connected</span>' : '<span class="state-bad">disconnected</span>';
                append(body,
                    '<tr>' +
                    '<td>' + esc(m.host) + ':' + esc(m.port) + '</td>' +
                    '<td>' + esc(m.local_module) + '</td>' +
                    '<td>' + esc(m.dgid > 0 ? m.dgid : '-') + '</td>' +
                    '<td>' + connLabel + '</td>' +
                    '<td><button class="btn small danger" onclick="URFAdmin.removeYsfMap(' + jsArg(m.local_module) + ')">Remove</button></td>' +
                    '</tr>'
                );
            });
        }
        if (!resp.mappings || resp.mappings.length === 0) append(body, '<tr class="empty"><td colspan="5">No YSF mappings configured</td></tr>');
    });
}

function addYsfMap() {
    var data = {
        host: val('ysf-host'),
        port: parseInt(val('ysf-port'), 10) || 42000,
        local_module: val('ysf-local-mod'),
        dgid: parseInt(val('ysf-dgid'), 10) || 0
    };
    adminPost('ysf_map_add', data, function (resp) {
        showAlert(resp);
        if (resp.status === 'ok') refreshYsfMapList();
    });
}

function removeYsfMap(localMod) {
    adminPost('ysf_map_remove', { local_module: localMod }, function (resp) {
        showAlert(resp);
        if (resp.status === 'ok') refreshYsfMapList();
    });
}

// URF peers are configured connections; only the list reports live status.
function peerEditor(xlx) {
var label = xlx ? 'XLX' : 'URF';
var protocol = xlx ? 'XLXPeer' : 'URF';
var portDefault = xlx ? 10002 : 10017;
function id(key) { return xlx ? key.replace('urf-peer-', 'xlx-peer-') : key; }
function peerField(key) { return q(id(key)); }
function peerBody(key) { return tbody(id(key)); }
function cmd(key) { return (xlx ? 'xlx_peer_' : 'urf_peer_') + key; }
var urfPeerView = null;
function activate() {
    urfPeerView = { active: true, enabled: false, modules: urfPeerView ? urfPeerView.modules : '', request: 0 };
    syncUrfPeerFields();
    refreshUrfPeerList();
}
var urfPeerSaving = false;

function resetUrfPeers() {
    urfPeerView = null;
    var form = peerField('urf-peer-form');
    if (!form) return;
    resetUrfPeerForm();
    peerField('urf-peer-modules').textContent = '';
    peerField('urf-peer-fields').disabled = true;
    peerField('urf-peer-note').textContent = 'Loading ' + label + ' peer links…';
    peerField('urf-peer-alerts').textContent = '';
    peerBody('urf-peer-table-body');
}

function resetUrfPeerForm() {
    if (urfPeerView) urfPeerView.editing = null;
    peerField('urf-peer-form').reset();
    peerField('urf-peer-callsign').readOnly = false;
    peerField('urf-peer-legend').textContent = 'Add ' + label + ' peer link';
    peerField('urf-peer-submit').textContent = 'Save peer link';
    peerField('urf-peer-cancel').hidden = true;
    renderUrfPeerModules(urfPeerView ? urfPeerView.modules : '', []);
}

function syncUrfPeerFields() {
    var view = urfPeerView;
    peerField('urf-peer-fields').disabled = !view || !view.active || !view.enabled || !view.modules || !!view.writeBlocked || urfPeerSaving;
    peerField('urf-peer-cancel').disabled = urfPeerSaving;
    peerField('urf-peer-table-body').querySelectorAll('button').forEach(function (button) {
        button.disabled = !view || !view.active || view.listPending || urfPeerSaving ||
            (button.dataset.editPeer && (!view.enabled || !view.modules || !!view.writeBlocked));
    });
}

function urfPeerChoices() {
    return Array.from(peerField('urf-peer-modules').querySelectorAll('input:checked')).map(function (box) {
        return box.value;
    });
}

function renderUrfPeerModules(modules, selected) {
    var box = peerField('urf-peer-modules');
    selected = selected || urfPeerChoices();
    // Keep explicitly selected modules even when permissions change; do not
    // silently narrow the requested link. The operator can uncheck them.
    var choices = Array.from(new Set(modules.split('').concat(selected))).sort();
    box.textContent = '';
    choices.forEach(function (m) {
        var label = document.createElement('label'), input = document.createElement('input');
        var allowed = modules.indexOf(m) !== -1;
        label.style.display = 'inline-flex';
        input.type = 'checkbox';
        input.value = m;
        input.checked = selected.indexOf(m) !== -1;
        if (!allowed) input.onchange = function () { input.disabled = !input.checked; };
        label.appendChild(input);
        label.appendChild(document.createTextNode('Module ' + m + (allowed ? '' : ' (no longer allowed)')));
        box.appendChild(label);
    });
}

function renderUrfPeerList(view, resp) {
    var available = resp && resp.status === 'ok' && typeof resp.enabled === 'boolean' &&
        typeof resp.modules === 'string' && /^[A-Z]*$/.test(resp.modules) &&
        Array.isArray(resp.peers) && resp.peers.every(function (p) {
            return p && typeof p.callsign === 'string' && typeof p.address === 'string' &&
                typeof p.modules === 'string' && (Number.isInteger(p.port) || (xlx && p.port === null)) &&
                (!xlx || p.saved_port === null || typeof p.saved_port === 'string') && typeof p.connected === 'boolean';
        });
    if (xlx) {
        available = available && Number.isInteger(resp.port) && (!resp.enabled || (resp.port >= 1024 && resp.port <= 65535));
        if (available && resp.enabled) {
            var field = peerField('urf-peer-port');
            var useDefault = !view.editing && field.value === field.defaultValue;
            portDefault = resp.port;
            field.defaultValue = portDefault;
            if (useDefault) field.value = portDefault;
        }
    }
    view.enabled = !!(available && resp.enabled);
    view.writeBlocked = xlx && available && typeof resp.write_blocked === 'string' ? resp.write_blocked : '';
    if (available && view.modules !== resp.modules) {
        view.modules = resp.modules;
        renderUrfPeerModules(view.modules);
    }
    syncUrfPeerFields();
    var message = !available ? label + ' peer links are unavailable.' : !view.enabled
        ? protocol + ' is disabled on this reflector. Enable ' + protocol + ' before adding a peer link.' : view.writeBlocked || (!view.modules
        ? 'No local modules permit ' + protocol + '. In Reflector configuration, allow ' + protocol + ' on the intended modules and apply the changes, then refresh.'
        : protocol + ' is enabled. Select one or more local modules to share with the peer.');
    if (peerField('urf-peer-note').textContent !== message) peerField('urf-peer-note').textContent = message;

    var body = peerBody('urf-peer-table-body');
    if (!available) return;
    if (!resp.peers.length) append(body, '<tr class="empty"><td colspan="' + (xlx ? 7 : 6) + '">No ' + label + ' peer links saved</td></tr>');
    resp.peers.forEach(function (p) {
        var row = body.insertRow();
        var savedPort = xlx ? (p.saved_port ?? '—') : p.port;
        [p.callsign, p.address, p.modules, savedPort].forEach(function (value) {
            row.insertCell().textContent = value;
        });
        if (xlx) row.insertCell().textContent = p.effective_port ?? (view.enabled ? resp.port : '—');
        var state = row.insertCell();
        state.className = p.connected === true ? 'state-ok' : 'state-dyn';
        state.textContent = p.connected === true ? 'Connected (callsign match)' : 'No live session';
        var actions = row.insertCell();
        if (typeof p.revision !== 'string' || !/^[0-9a-f]{64}$/.test(p.revision)) {
            actions.textContent = '—';
            actions.title = 'This row cannot be managed from Admin';
            return;
        }
        ['Edit', 'Delete'].forEach(function (action) {
            var button = document.createElement('button');
            button.type = 'button';
            button.className = 'btn small quiet';
            button.textContent = action;
            if (action === 'Edit') button.dataset.editPeer = 'true';
            button.onclick = function () {
                if (urfPeerView !== view || !view.active || view.listPending || urfPeerSaving) return;
                if (action === 'Edit') {
                    view.editing = p;
                    peerField('urf-peer-callsign').value = p.callsign;
                    peerField('urf-peer-callsign').readOnly = true;
                    peerField('urf-peer-address').value = p.address;
                    peerField('urf-peer-port').value = xlx ? (p.effective_port ?? resp.port) : p.port;
                    peerField('urf-peer-legend').textContent = 'Edit ' + label + ' peer link';
                    peerField('urf-peer-submit').textContent = 'Save peer changes';
                    peerField('urf-peer-cancel').hidden = false;
                    peerField('urf-peer-alerts').textContent = '';
                    renderUrfPeerModules(view.modules, p.modules.split(''));
                    peerField('urf-peer-address').focus();
                } else if (window.confirm('Delete the saved ' + label + ' peer link for ' + p.callsign +
                    '? This does not confirm a disconnect of any live session.')) {
                    writeUrfPeer(view, cmd('delete'), { callsign: p.callsign, revision: p.revision, confirmed: true });
                }
            };
            actions.appendChild(button);
        });
    });
    syncUrfPeerFields();
}

async function refreshUrfPeerList(force) {
    var view = urfPeerView;
    if (!view || !view.active || urfPeerSaving || (view.listPending && !force)) return;
    var request = ++view.request, resp;
    view.listPending = true;
    syncUrfPeerFields();
    try { resp = await URF.request(cmd('list'), {}); } catch (e) { resp = null; }
    if (urfPeerView !== view || request !== view.request) return;
    view.listPending = false;
    if (resp && authLost(resp)) { setToken(''); showLogin(); return; }
    renderUrfPeerList(view, resp);
}

function suspendUrfPeers() {
    if (!urfPeerView) return;
    urfPeerView.active = false;
    ++urfPeerView.request;
    renderUrfPeerList(urfPeerView, null);
}

function validUrfPeerAddress(address) {
    if (address.length > (address.endsWith('.') ? 254 : 253)) return false;
    if (address.indexOf(':') === -1) {
        return /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.?$/i.test(address);
    }
    // Parse an IPv6 literal without resolving or contacting the address.
    if (!/^[a-f0-9:.]+$/i.test(address)) return false;
    try { new URL('http://[' + address + ']/'); return true; } catch (e) { return false; }
}

function alertPeer(status, message) { showAlert({ status: status, message: message }, id('urf-peer-alerts')); }

async function addUrfPeer() {
    var view = urfPeerView;
    if (!view || peerField('urf-peer-fields').disabled) return;
    var selected = urfPeerChoices(), port = peerField('urf-peer-port');
    var data = {
        callsign: val(id('urf-peer-callsign')).trim(),
        address: val(id('urf-peer-address')).trim(),
        modules: selected.join(''),
        port: port.value === '' ? portDefault : Number(port.value)
    };
    if (!(xlx ? /^(?:XLX|DCS)[A-Z0-9]{3}$/i : /^URF[A-Z0-9]{3}$/i).test(data.callsign)) {
        alertPeer('error', 'Enter a reflector callsign: ' + (xlx ? 'XLX or DCS' : 'URF') + ' followed by three letters or digits.');
        return;
    }
    data.callsign = data.callsign.toUpperCase();
    if (!validUrfPeerAddress(data.address)) {
        alertPeer('error', 'Enter the peer host name or IP address, without a URL or port.');
        return;
    }
    if (!selected.length) {
        alertPeer('error', 'Select at least one module.');
        return;
    }
    if (selected.some(function (m) { return view.modules.indexOf(m) === -1; })) {
        alertPeer('error', 'Uncheck any modules that no longer allow ' + protocol + ' before saving.');
        return;
    }
    if (port.validity.badInput || !Number.isInteger(data.port) || data.port < Number(port.min) || data.port > Number(port.max)) {
        alertPeer('error', 'Enter a whole UDP port from ' + port.min + ' to ' + port.max + ' or leave it blank for ' + portDefault + '.');
        return;
    }
    if (xlx && data.port !== portDefault) {
        alertPeer('error', 'Remote UDP port must match the local XLXPeer port (' + portDefault + ').');
        return;
    }
    if (!window.confirm((view.editing ? 'Save changes to the ' + label + ' peer link for ' : 'Save a ' + label + ' peer link for ') + data.callsign + '\nHost: ' + data.address +
        '\nUDP port: ' + data.port + '\nModules: ' + data.modules +
        '\nThe running ' + protocol + ' protocol can then attempt to connect. Confirm these settings with the other operator.')) return;

    if (view.editing) {
        data.callsign = view.editing.callsign;
        data.revision = view.editing.revision;
    }
    await writeUrfPeer(view, view.editing ? cmd('edit') : cmd('add'), data);
}

async function writeUrfPeer(view, command, data) {
    var deleting = command === cmd('delete');
    urfPeerSaving = true;
    ++view.request;       // a read sent before this write no longer reflects the result
    view.listPending = false;
    syncUrfPeerFields();
    alertPeer('ok', deleting ? 'Deleting saved ' + label + ' peer link…' : 'Saving ' + label + ' peer link…');

    var resp;
    try { resp = await URF.request(command, data); } catch (e) { resp = null; }
    urfPeerSaving = false;
    if (urfPeerView === view && view.active) {
        if (resp && authLost(resp)) { setToken(''); showLogin(); return; }
        if (resp && resp.status === 'ok') {
            if (!deleting || (view.editing && view.editing.callsign === data.callsign)) resetUrfPeerForm();
            alertPeer('ok', deleting
                ? 'Removed saved peer link for ' + data.callsign + '. This does not confirm a disconnect.'
                : 'Saved peer link for ' + data.callsign + '. Check below for a live session for this callsign.');
        } else {
            var message = resp && resp.message;
            alertPeer('error', (message ? message + ' ' : 'Save not confirmed. ') + 'Check the saved list before trying again.');
        }
    }
    // A write is never retried. Only refresh the list if Admin is still open.
    if (urfPeerView && urfPeerView.active) {
        urfPeerView.enabled = false;
        syncUrfPeerFields();
        refreshUrfPeerList();
    }
}

return { activate: activate, reset: resetUrfPeers, suspend: suspendUrfPeers,
    refresh: refreshUrfPeerList, add: addUrfPeer, cancel: resetUrfPeerForm,
    unmount: function () { urfPeerView = null; } };
}
var urfPeers = peerEditor(false), xlxPeers = peerEditor(true);

function refreshSvxsUserList() {
    adminPost('svxs_user_list', {}, function (resp) {
        var body = tbody('svxs-user-table-body');
        if (resp.status === 'ok' && resp.users) {
            resp.users.forEach(function (u) {
                append(body,
                    '<tr>' +
                    '<td>' + esc(u) + dbTag(resp.sources && resp.sources[u]) + '</td>' +
                    '<td><button class="btn small danger" onclick="URFAdmin.removeSvxsUser(' + jsArg(u) + ')">Remove</button></td>' +
                    '</tr>'
                );
            });
        }
        if (!resp.users || resp.users.length === 0) append(body, '<tr class="empty"><td colspan="2">No SVX users configured</td></tr>');
    });
}

function addSvxsUser() {
    adminPost('svxs_user_add', { callsign: val('svxs-callsign'), password: val('svxs-password') }, function (resp) {
        showAlert(resp);
        if (resp.status === 'ok') {
            setVal('svxs-callsign', '');
            setVal('svxs-password', '');
        }
        refreshSvxsUserList();	// also a change urfd.ini did not take, which still holds until a restart
    });
}

function removeSvxsUser(callsign) {
    adminPost('svxs_user_remove', { callsign: callsign }, function (resp) {
        showAlert(resp);
        refreshSvxsUserList();
    });
}

// white- and blacklist: the files of [Files] in urfd.ini, changed in place
var shownWhite = null;  // the whitelist as shown, for the questions before a change
function refreshAccessLists() {
    ['white', 'black'].forEach(function (list) {
        adminPost(list + 'list_list', {}, function (resp) {
            var body = tbody(list + 'list-table-body');
            // the questions before a change only for a whitelist that was read (an unreadable one admits nobody)
            if (list === 'white') shownWhite = resp.status === 'ok' && !resp.unreadable ? (resp.entries || []).map(function (e) { return e.callsign; }) : null;
            if (resp.status !== 'ok') {
                var fl = q(list + 'list-file');
                if (fl) fl.textContent = '';
                append(body, '<tr class="empty"><td colspan="3">' + esc(resp.message || 'Not available') + '</td></tr>');
                return;
            }
            (resp.entries || []).forEach(function (e) {
                append(body,
                    '<tr>' +
                    '<td class="cs">' + esc(e.callsign) + '</td>' +
                    '<td>' + (e.note ? esc(e.note) : '<span class="muted">-</span>') + '</td>' +
                    '<td><button class="btn small danger" onclick="URFAdmin.removeAccess(' + jsArg(list) + ', ' + jsArg(e.callsign) + ')">Remove</button></td>' +
                    '</tr>'
                );
            });
            // as the gatekeeper has it, not as the entries suggest (an unreadable whitelist admits nobody)
            var empty = !resp.entries || resp.entries.length === 0;
            if (resp.unreadable) append(body, '<tr class="empty"><td colspan="3">The file cannot be read: ' + (list === 'white' ? 'nobody is admitted' : 'nobody is blocked') + ' until it can</td></tr>');
            else if (empty) append(body, '<tr class="empty"><td colspan="3">' + (list === 'white' ? 'Empty: every callsign may link' : 'Empty: nobody is blocked') + '</td></tr>');
            else if (list === 'white' && resp.admits_all) append(body, '<tr class="empty"><td colspan="3">An entry starting with * lets every callsign link</td></tr>');
            var f = q(list + 'list-file');
            if (f) f.textContent = resp.file || 'not configured';
        });
    });
}

// a whitelist lets everybody in while it is empty or has an entry that starts with *
function admitsAll(cs) { return cs.length === 0 || cs.some(function (c) { return c.charAt(0) === '*'; }); }

function addAccess(list) {
    var cs = val(list + 'list-callsign').trim().toUpperCase();
    // the entry that closes the whitelist: from then on only listed callsigns may link and transmit
    if (list === 'white' && shownWhite && admitsAll(shownWhite) && !admitsAll(shownWhite.concat([cs])) &&
        !window.confirm('The whitelist lets everybody in now. With ' + cs + ' every callsign not listed is refused, also as the sender over a URF or XLX interlink. Add it?')) return;
    adminPost(list + 'list_add', { callsign: cs, note: val(list + 'list-note') }, function (resp) {
        showAlert(resp);
        if (resp.status === 'ok') {
            setVal(list + 'list-callsign', '');
            setVal(list + 'list-note', '');
        }
        refreshAccessLists();
    });
}

function removeAccess(list, callsign) {
    if (list === 'white' && shownWhite) {
        var after = shownWhite.filter(function (c) { return c !== callsign; });
        if (!admitsAll(shownWhite) && admitsAll(after) &&
            !window.confirm('Remove ' + callsign + '? Then every callsign may link and transmit again.')) return;
        if (admitsAll(shownWhite) && !admitsAll(after) &&
            !window.confirm('Remove ' + callsign + '? Then only ' + after.join(', ') + ' may link and transmit.')) return;
    }
    adminPost(list + 'list_remove', { callsign: callsign }, function (resp) {
        showAlert(resp);
        refreshAccessLists();
    });
}

function refreshMmdvmUserList() {
    adminPost('mmdvm_user_list', {}, function (resp) {
        var body = tbody('mmdvm-user-table-body');
        if (resp.status === 'ok' && resp.users) {
            resp.users.forEach(function (u) {
                append(body,
                    '<tr>' +
                    '<td>' + esc(u.dmrid) + dbTag(u.source) + '</td>' +
                    '<td>' + esc(u.callsign) + '</td>' +
                    '<td><button class="btn small danger" onclick="URFAdmin.removeMmdvmUser(' + parseInt(u.dmrid, 10) + ')">Remove</button></td>' +
                    '</tr>'
                );
            });
        }
        if (!resp.users || resp.users.length === 0) append(body, '<tr class="empty"><td colspan="3">No MMDVM users configured</td></tr>');
    });
}

function addMmdvmUser() {
    var id = val('mmdvm-user-id').trim();
    var pw = val('mmdvm-user-pw').trim();
    if (!id) return;
    var data = { password: pw };
    if (/^\d+$/.test(id)) data.dmrid = parseInt(id, 10);
    else data.callsign = id;
    adminPost('mmdvm_user_add', data, function (resp) {
        showAlert(resp, 'mmdvm-user-alerts');
        if (resp.status === 'ok') {
            setVal('mmdvm-user-id', '');
            setVal('mmdvm-user-pw', '');
        }
        refreshMmdvmUserList();	// also a change urfd.ini did not take, which still holds until a restart
    });
}

function removeMmdvmUser(dmrid) {
    adminPost('mmdvm_user_remove', { dmrid: dmrid }, function (resp) {
        showAlert(resp, 'mmdvm-user-alerts');
        refreshMmdvmUserList();
    });
}

function refreshMmdvmPeerList() {
    // the modules of each timeslot (several with static talkgroups, urfd 4.41.0)
    // the dynamic module with the minutes until it expires (urfd 4.42.0)
    var peerSlots = function (p) {
        var slot = function (mods, ts, key) {
            var dyn = p[key + '_dynamic'], left = p[key + '_left'];
            return mods.split('').map(function (m) {
                if (m !== dyn || typeof left !== 'number') return m;
                return m + ' (' + Math.ceil(left / 60) + ' min)';
            }).join(' ') + ' ' + ts;
        };
        var out = [];
        if (p.ts1) out.push(slot(p.ts1, 'TS1', 'ts1'));
        if (p.ts2) out.push(slot(p.ts2, 'TS2', 'ts2'));
        if (out.length) return out.join(', ');
        return p.module && p.module !== ' ' ? p.module : '';
    };
    adminPost('mmdvm_peer_list', {}, function (resp) {
        var body = tbody('mmdvm-peers-table-body');
        if (resp.status === 'ok' && resp.peers && resp.peers.length > 0) {
            resp.peers.forEach(function (p) {
                var info = p.peer_info || {};
                var rx = info.rxFreq ? (info.rxFreq / 1e6).toFixed(4) : '';
                var tx = info.txFreq ? (info.txFreq / 1e6).toFixed(4) : '';
                var freq = (rx && tx) ? rx + ' / ' + tx : (rx || tx || '');
                var since = p.connected_since ? new Date(p.connected_since * 1000).toLocaleString() : '';
                append(body,
                    '<tr>' +
                    '<td>' + esc((p.callsign || '').trim()) + '</td>' +
                    '<td>' + esc(info.dmrid || '') + '</td>' +
                    '<td>' + esc(freq) + '</td>' +
                    '<td>' + esc(info.location || '') + '</td>' +
                    '<td>' + esc([info.packageId, info.softwareId].filter(Boolean).join(' / ')) + '</td>' +
                    '<td>' + esc(peerSlots(p)) + '</td>' +
                    '<td>' + esc(since) + '</td>' +
                    '</tr>'
                );
            });
        } else {
            append(body, '<tr class="empty"><td colspan="7">No MMDVM nodes connected</td></tr>');
        }
    });
}

function refreshSvxsPeerList() {
    adminPost('svxs_peer_list', {}, function (resp) {
        var body = tbody('svxs-peers-table-body');
        if (resp.status === 'ok' && resp.peers) {
            resp.peers.forEach(function (p) {
                var tgs = (p.subscribed_tgs && p.subscribed_tgs.length) ? p.subscribed_tgs.join(', ') : '-';
                if (p.monitored_tgs && p.monitored_tgs.length) tgs += ' (monitor ' + p.monitored_tgs.join(', ') + ')';
                var since = p.connected_since ? new Date(p.connected_since * 1000).toLocaleString() : '';
                append(body,
                    '<tr>' +
                    '<td>' + esc((p.callsign || '').trim()) + '</td>' +
                    '<td>' + esc(tgs) + '</td>' +
                    '<td>' + esc((p.node_info && p.node_info.software) ? p.node_info.software : '') + '</td>' +
                    '<td>' + esc(p.udp_discovered ? 'Yes' : 'No') + '</td>' +
                    '<td>' + esc(since) + '</td>' +
                    '</tr>'
                );
            });
        }
        if (!resp.peers || resp.peers.length === 0) append(body, '<tr class="empty"><td colspan="5">No SVX nodes connected</td></tr>');
    });
}

function doToggleBlock(action, a, b) {
    if (!a) a = val('block-proto-a');
    if (!b) b = val('block-proto-b');
    if (!a || !b || a === b) { showAlert({ status: 'error', message: 'Pick two different protocols to block or unblock.' }); return; }
    if (action !== 'block' && action !== 'unblock') return;
    adminPost(action, { a: a, b: b }, function (resp) {
        showAlert(resp);
        refreshStatus();
    });
}


var bmBridgeBusy = false;



function toggleBMBridge(action, target) {
    if (bmBridgeBusy) return;

    if (action !== 'block' && action !== 'unblock')
        return;

    target = target || 'MMDVMClient.01';

    var pause = action === 'block';

    if (!confirm(
        (pause ? 'Pause ' : 'Resume ') +
        target + ' audio traffic?'
    )) return;

    bmBridgeBusy = true;

    adminPost(
        pause ? 'bm_pause' : 'bm_resume',
        { name: target },
        function(resp) {
            bmBridgeBusy = false;
            showAlert(resp);
            refreshStatus();
            refreshBMManager();
        }
    );
}

var bmClients = [];
var bmRuntime = {};
var bmRevision = '';
var bmModules = [];
var bmCompatible = [];
var bmEditRevision = '';

var bmCreating = false;
var bmPending = false;
var bmSaving = false;
var bmEditedClient = null;
var bmSavedSettings = null;
var bmMissingSavedSettings = [];
var bmRequiredSettings = ['MasterAddress', 'MasterPort', 'Callsign'];
var bmSettingKeys = [
    'MasterAddress', 'MasterPort', 'Network', 'LocalPort', 'Callsign', 'Latitude', 'Longitude',
    'Location', 'Description', 'URL', 'RxFreq', 'TxFreq', 'Software', 'Firmware',
    'FallbackDmrId', 'BlockProtocols'
];
var bmSecretKeys = [['Password', 'password_set'], ['BrandMeisterApiKey', 'api_key_set']];

function bmSettingsMarkup() {
    return '<div id="bm-existing-settings" style="display:none"><h4>Connection settings</h4>' +
        '<p class="hint">Only changed settings are saved. Clear an optional value to remove its override. Blank fields may inherit a value or use a default.</p>' +
        '<p class="hint" id="bm-required-note" role="status"></p>' +
        '<p class="hint" id="bm-network-note" role="status"></p>' +
        '<div class="form-row">' + bmSettingKeys.map(function(key) {
            return '<label>' + key + '<input class="field" id="bm-setting-' + key +
                '" placeholder="Not configured"></label>';
        }).join('') + '</div>' +
        '<p class="hint" id="bm-secret-note">Saved secrets are never shown. Leave these fields blank to keep configured values when the destination is unchanged.</p>' +
        '<p class="hint" id="bm-endpoint-note">Changing the destination (master address or port) requires a new password if one is already set. ' +
        'Primary client edits cannot redirect a named client with a saved password that inherits the destination. ' +
        'Set that client’s own MasterAddress, MasterPort and Password first.</p>' +
        '<div class="form-row">' + bmSecretKeys.map(function(field) {
            return '<label>' + field[0] + '<input type="password" autocomplete="new-password" class="field"' +
                ' id="bm-setting-' + field[0] + '" aria-describedby="bm-secret-note' +
                (field[0] === 'Password' ? ' bm-endpoint-note' : '') + '"></label>';
        }).join('') + '</div></div>';
}

function clearBMSecrets() {
    setVal('bm-edit-password', '');
    bmSecretKeys.forEach(function(field) { setVal('bm-setting-' + field[0], ''); });
}

function loadBMSettings(client) {
    bmEditedClient = client;
    bmSavedSettings = (client && client.settings) || null;
    bmMissingSavedSettings = bmClientMissingSettings(client);
    bmSettingKeys.forEach(function(key) {
        setVal('bm-setting-' + key, bmSettingValue(key));
    });
    q('bm-setting-Network').placeholder = 'Not configured';
    bmSecretKeys.forEach(function(field) {
        q('bm-setting-' + field[0]).placeholder = client && client[field[1]] === true
            ? 'Configured; leave blank to keep' : 'Not configured';
    });
    display('bm-existing-settings', !!bmSavedSettings);
    renderBMMissingSettings();
}

function bmSettingValue(key) {
    if (key === 'Network' && bmEditedClient && bmEditedClient.network_override === false) return '';
    return bmSavedSettings && typeof bmSavedSettings[key] === 'string' ? bmSavedSettings[key] : '';
}

function bmClientMissingSettings(client) {
    return client && Array.isArray(client.missing_settings) ? client.missing_settings : [];
}

function missingBMSettings() {
    var missing = bmMissingSavedSettings.filter(function(key) {
        var value = val('bm-setting-' + key);
        return !value.trim() || value === bmSettingValue(key);
    });
    // An unchanged blank override may inherit a valid value. A newly cleared
    // required setting is different and cannot be used to enable the client.
    bmRequiredSettings.forEach(function(key) {
        if (missing.indexOf(key) === -1 && bmSettingValue(key) && !val('bm-setting-' + key).trim())
            missing.push(key);
    });
    return missing;
}

function bmMissingMessage(missing) {
    return 'Missing or invalid required settings: ' + missing.join(', ') + '.';
}

function renderBMMissingSettings() {
    var missing = missingBMSettings();
    q('bm-required-note').textContent = missing.length
        ? bmMissingMessage(missing) + ' Complete these before enabling the client.' : '';
}

function refreshBMManager() {
    var content = activeAdminContent();
    var body = q('bm-manager-body');
    if (!content || !body) return;
    adminPost('status', {}, function(resp) {
        if (activeAdminContent() !== content || q('bm-manager-body') !== body) return;
        if (!resp || resp.status !== 'ok') {
            showAlert(resp);
            return;
        }

        bmRuntime = {};

        (resp.mmdvm_clients || []).forEach(function(c) {
            bmRuntime[c.name] = c;
        });

        renderBMManager(content, body);
    });
}

function renderBMManager(content, body) {
    adminPost('bm_list', {}, function(resp) {
        if (activeAdminContent() !== content || q('bm-manager-body') !== body) return;
        if (!resp || resp.status !== 'ok') {
            showAlert(resp);
            return;
        }

        bmClients = resp.clients || [];
        bmCompatible = Array.prototype.slice.call(
            resp.compatible_modules || ''
        );

        bmRevision = resp.revision || '';
        bmPending = !!resp.pending;
        var notice = q('bm-save-notice');
        if (notice) {
            notice.textContent = bmPending
                ? (resp.restart_required
                    ? 'Pending changes: Full restart required.'
                    : 'Pending changes: Configuration reload required.')
                : 'Bridge configuration synchronized.';
            notice.style.color = bmPending ? '#e0a030' : '#3fb950';
        }
        bmModules = Array.prototype.slice.call(
            resp.modules || ''
        );

        body.innerHTML = '';

        bmClients.forEach(function(c, i) {
            var tgs = (c.talkgroups || []).map(function(t) {
                return 'TG ' + t.tg + ' / ' + t.mapping;
            }).join(', ');

            append(body,
                '<tr>' +
                '<td>' + esc(c.name) + '</td>' +
    '<td>' + esc(
        c.network === 'amcomm.network'
            ? 'AmComm'
            : c.network === 'brandmeister.network'
                ? 'BrandMeister'
                : (c.network || 'Unknown')
    ) + '<br><small>' +
    esc(c.master || 'Not configured') + '</small></td>' +

                '<td>' + esc(String(c.dmrid || 'Not configured')) + '</td>' +
                '<td>' + esc(tgs || 'None') + '</td>' +
                '<td>' +
    (bmRuntime[c.name]
        ? (bmRuntime[c.name].disabled
            ? '<span style="color:#e0a030">Disabled</span>'
            : bmRuntime[c.name].paused
            ? '<span style="color:#e0a030">Paused</span>'
            : (bmRuntime[c.name].connected
                ? '<span style="color:#3fb950">Connected</span>'
                : '<span style="color:#e0a030">Disconnected</span>'))
        : (c.enabled ? 'Not running' : 'Disabled')) +
'</td>' +
                '<td style="white-space:normal;text-align:left;">' +
'<div style="display:flex;flex-wrap:wrap;gap:4px;align-items:center;">' +
'<button class="btn small" onclick="' +
                'URFAdmin.editBMClient(' + i + ')">' +
                
'Edit</button> ' +
(bmRuntime[c.name] && !bmRuntime[c.name].disabled
    ? (
        bmRuntime[c.name].paused
        ? '<button class="btn small primary" onclick="URFAdmin.resumeBMClient(' +
          i + ')">Resume</button> '
        : '<button class="btn small danger" onclick="URFAdmin.pauseBMClient(' +
          i + ')">Pause</button> '
      ) +
      '<button class="btn small" onclick="URFAdmin.reconnectBMClient(' +
      i + ')">Reconnect</button>'
    : '') +

(c.name !== 'MMDVMClient' && bmRuntime[c.name]
    ? ' <button class="btn small danger" onclick="URFAdmin.deleteBMClient(' +
      i + ')">' +
      ((c.talkgroups || []).length
          ? 'Delete'
          : 'Confirm deletion') +
      '</button>'
    : '') +

(bmRuntime[c.name]
    ? ' <button class="btn small" onclick="URFAdmin.toggleBMEnabled(' +
      i + ')">' +
      (bmRuntime[c.name].disabled ? 'Enable' : 'Disable') +
      '</button>'
    : '') +
'</div></td></tr>'



            );
        });
    });
}




function deleteBMClient(index) {
    if (bmSaving || bmBridgeBusy || bmPending) {
        alert('Apply pending changes or wait for the current operation.');
        return;
    }

    var c = bmClients[index];
    if (!c || c.name === 'MMDVMClient') return;

    var prepare = (c.talkgroups || []).length > 0;

    var message = prepare
        ? 'Prepare deletion of ' + c.name +
          '? Talkgroup mappings will be removed and applied automatically.'
        : 'Permanently remove ' + c.name +
          '? Configuration will be reloaded automatically if supported.';

    if (!confirm(message)) return;

    bmSaving = true;

    function finish(resp) {
        bmSaving = false;
        if (resp) showAlert(resp);
        refreshBMManager();
    }

    adminPost('bm_remove', {
        name: c.name,
        revision: bmRevision,
        prepare: prepare
    }, function(resp) {
        if (!resp || resp.status !== 'ok') {
            finish(resp);
            return;
        }

        bmPending = true;

        adminPost('bm_list', {}, function(config) {
            if (!config || config.status !== 'ok') {
                finish(config);
                return;
            }

            if (config.restart_required) {
                finish({
                    status: 'ok',
                    message: 'Changes saved. Full restart required.'
                });
                return;
            }

            if (!config.pending) {
                finish(resp);
                return;
            }

            adminPost('config_reload', {}, function(result) {
                if (!result || result.status !== 'ok') {
                    finish(result);
                    return;
                }

                var attempts = 0;

                function checkApplied() {
                    adminPost('bm_list', {}, function(state) {
                        if (!state || state.status !== 'ok') {
                            finish(state);
                            return;
                        }

                        if (!state.pending) {
                            finish({
                                status: 'ok',
                                message: prepare
                                    ? 'Talkgroup mappings cleared. Confirm deletion when ready.'
                                    : 'Client removed without reflector restart.'
                            });
                            return;
                        }

                        if (++attempts >= 30) {
                            finish({
                                status: 'error',
                                message: 'Configuration saved but synchronization has not been confirmed.'
                            });
                            return;
                        }

                        setTimeout(checkApplied, 1000);
                    });
                }

                checkApplied();
            });
        });
    });
}


function toggleBMEnabled(index) {
    if (bmBridgeBusy || bmSaving) return;

    var c = bmClients[index];
    if (!c || !bmRuntime[c.name]) return;

    var disabled = !!bmRuntime[c.name].disabled;
    var missing = bmClientMissingSettings(c);
    if (disabled && missing.length) {
        alert(bmMissingMessage(missing) + ' Edit the client before enabling it.');
        return;
    }
    var action = disabled ? 'Enable' : 'Disable';

    if (!confirm(action + ' ' + c.name +
        '? Other reflector users will remain connected.'))
        return;

    bmBridgeBusy = true;

    adminPost(disabled ? 'bm_enable' : 'bm_disable',
        { name: c.name },
        function(resp) {
            bmBridgeBusy = false;
            showAlert(resp);
            refreshBMManager();
        }
    );
}

function reconnectBMClient(index) {
    var c = bmClients[index];

    if (!c || !bmRuntime[c.name]) return;

    if (!confirm('Reconnect ' + c.name +
        '? Other reflector clients will remain connected.'))
        return;

    adminPost('reconnect', {
        protocol: 'mmdvmclient',
        client: bmRuntime[c.name].client
    }, function(resp) {
        showAlert(resp);
        refreshBMManager();
    });
}

function pauseBMClient(index) {
    var c = bmClients[index];
    if (c) toggleBMBridge('block', c.name);
}

function resumeBMClient(index) {
    var c = bmClients[index];
    if (c) toggleBMBridge('unblock', c.name);
}


function normalizeBMNetwork(value) {
    return String(value || '').trim().toLowerCase();
}

function standardBMNetwork(network) {
    return network === 'brandmeister.network' || network === 'amcomm.network' ? network : '';
}

function bmOverlapNetwork(master, network) {
    network = normalizeBMNetwork(network);
    if (network && !standardBMNetwork(network)) return network;
    var host = normalizeBMNetwork(master).replace(/\.$/, '');
    if (host === 'brandmeister.network' || host.endsWith('.brandmeister.network') ||
        /^310[234]\.repeater\.net$/.test(host)) return 'brandmeister.network';
    if (host === 'amcomm.network' || host.endsWith('.amcomm.network')) return 'amcomm.network';
    return network || bmNetworkFromMaster(normalizeBMNetwork(master));
}

function savedBMConfiguredNetwork(client) {
    return client.settings && typeof client.settings.Network === 'string' ? client.settings.Network : client.network;
}

function savedBMOverlapNetwork(client) {
    return bmOverlapNetwork((client.settings || {}).MasterAddress || client.master, savedBMConfiguredNetwork(client));
}

function bmNetworkFromMaster(master) {
    return master.endsWith('.brandmeister.network') ? 'brandmeister.network' : master;
}

function savedBMNetwork(client) {
    var settings = client.settings || {};
    return normalizeBMNetwork(settings.Network || client.network) ||
        bmNetworkFromMaster(normalizeBMNetwork(settings.MasterAddress || client.master));
}

function inheritsBMNetwork(address) {
    return bmEditedClient.name.indexOf('MMDVMClient.') === 0 &&
        (!address || (bmEditedClient.master_override === false && address === bmSettingValue('MasterAddress')));
}

function editedBMNetwork() {
    if (!bmSavedSettings) return bmEditedClient ? savedBMNetwork(bmEditedClient) : val('bm-edit-network');
    var configured = normalizeBMNetwork(val('bm-setting-Network'));
    if (configured) return configured;
    var address = val('bm-setting-MasterAddress');
    // A named client's Network only inherits while MasterAddress inherits.
    if (address === bmSettingValue('MasterAddress') && !bmSettingValue('Network')) return savedBMNetwork(bmEditedClient);
    if (inheritsBMNetwork(address)) {
        var primary = bmClients.find(function(c) { return c.name === 'MMDVMClient'; });
        return primary ? savedBMNetwork(primary) : '';
    }
    // A changed master no longer inherits the old network. Only known standard
    // networks drive new module choices; private identities preserve mappings.
    return bmNetworkFromMaster(normalizeBMNetwork(address));
}

function newBMModuleConflict(before, after, oldOther, other) {
    var preset = standardBMNetwork(after);
    if (preset && preset === standardBMNetwork(other)) return false;
    if (before === after && oldOther === other) return false;
    return !(preset && standardBMNetwork(other) && standardBMNetwork(before) &&
        standardBMNetwork(oldOther) && before !== oldOther);
}

function filterBMModules(initialUnmappedEdit) {
    var networkKey = editedBMNetwork();
    var network = standardBMNetwork(networkKey);
    var custom = bmCreating && networkKey === 'custom';
    var needsPassword = bmCreating && (custom || network === 'amcomm.network');
    var password = q('bm-edit-password');
    if (!needsPassword || password.dataset.network !== networkKey) password.value = '';
    password.dataset.network = networkKey;
    display('bm-custom-fields', custom);
    display('bm-callsign-row', needsPassword);
    display('bm-password-row', needsPassword);
    q('bm-password-label').textContent = custom ? 'Master password' : 'AmComm password';
    var name = val('bm-edit-name');
    var current = val('bm-edit-module');
    var savedMapping = bmEditedClient && (bmEditedClient.talkgroups || [])[0];
    var savedModule = savedMapping ? String(savedMapping.mapping).split(',')[0] : '';
    var beforeNetwork = bmEditedClient ? savedBMOverlapNetwork(bmEditedClient) : '';
    var address = bmSavedSettings ? val('bm-setting-MasterAddress') : '';
    var configured = bmSavedSettings ? val('bm-setting-Network') : '';
    if (bmSavedSettings && inheritsBMNetwork(address)) {
        var primary = bmClients.find(function(c) { return c.name === 'MMDVMClient'; });
        if (primary) {
            if (!address) address = (primary.settings || {}).MasterAddress || primary.master;
            if (!normalizeBMNetwork(configured)) configured = savedBMConfiguredNetwork(primary);
        }
    }
    var overlapNetwork = bmSavedSettings ? bmOverlapNetwork(address, configured) : bmEditedClient ? beforeNetwork : networkKey;
    var overlapPreset = standardBMNetwork(overlapNetwork);
    var peers = bmClients.filter(function(c) { return c.name !== name && c.enabled; }).map(function(c) {
        var before = savedBMOverlapNetwork(c);
        var after = before;
        if (bmSavedSettings && name === 'MMDVMClient' && c.master_override === false) {
            after = bmOverlapNetwork(address, c.network_override === true ? savedBMConfiguredNetwork(c) : configured);
        }
        return {before: before, after: after, modules: (c.talkgroups || []).map(function(t) {
            return String(t.mapping).split(',')[0];
        })};
    });
    // A primary edit can introduce a conflict between two other clients,
    // regardless of whether the primary itself uses a module.
    var dependentConflict = peers.some(function(a, i) {
        return peers.slice(i + 1).some(function(b) {
            return newBMModuleConflict(a.before, a.after, b.before, b.after) &&
                a.modules.some(function(m) { return b.modules.indexOf(m) >= 0; });
        });
    });
    var keepSaved = bmEditedClient && bmEditedClient.enabled;
    var keepDisabled = !q('bm-edit-enabled').checked;
    var available = keepDisabled ? bmModules : bmCompatible.filter(function(m) {
        return !peers.some(function(c) {
            if (overlapPreset && standardBMNetwork(c.after) === overlapPreset) return false;
            // Keep existing enabled overlaps, but don't grandfather a disabled row.
            if (keepSaved && m === savedModule && !newBMModuleConflict(beforeNetwork, overlapNetwork, c.before, c.after)) return false;
            return c.modules.indexOf(m) >= 0;
        });
    });

    var hasModule = available.length > 0;
    var keepSelection = available.indexOf(current) >= 0;
    var needsChoice = !bmCreating && !initialUnmappedEdit && hasModule && !keepSelection;
    var options = available.map(function(m) {
        return [m, 'Module ' + m];
    });
    if (!hasModule) options.push(['', 'No eligible modules']);
    else if (needsChoice) options.unshift(['', 'Select an eligible module']);
    fillSelect('bm-edit-module', options);
    q('bm-edit-module').disabled = !hasModule;
    q('bm-edit-save').disabled = dependentConflict || !hasModule || needsChoice;
    q('bm-module-note').textContent = dependentConflict
        ? 'This primary edit would cause a DMR module conflict for an inheriting client. Review the other client mappings.'
        : hasModule ? '' : bmCompatible.length
        ? 'All eligible modules conflict with existing DMR network mappings. Review the mappings or permit MMDVMClient on a different module.'
        : 'No modules permit outbound MMDVMClient. Under Reflector configuration → Modules, enable MMDVMClient on the intended module, save and apply live, then refresh bridges and reopen this editor. Incoming MMDVM is separate.';

    if (bmSavedSettings && bmEditedClient.network_override === false) {
        var address = val('bm-setting-MasterAddress');
        q('bm-setting-Network').placeholder = inheritsBMNetwork(address)
            ? 'Inherited' + (networkKey ? ': ' + networkKey : '')
            : (address ? 'Inferred from master address' : 'Not configured');
    }
    q('bm-network-note').textContent = network
        ? 'Module filter network: ' + (network === 'amcomm.network' ? 'AmComm.' : 'BrandMeister.')
        : 'No standard network identified. Modules mapped to other clients are excluded from new assignments.';
    var link = q('bm-tg-directory');

    if (link) {
        display('bm-tg-directory', !!network);
        link.href = network === 'amcomm.network'
            ? 'https://amcomm.network/talkgroups'
            : 'https://brandmeister.network/?page=talkgroups';

        link.textContent = network === 'amcomm.network'
            ? 'Browse AmComm talkgroups'
            : 'Browse BrandMeister talkgroups';
    }
}

function editBMClient(index) {
    if (bmSaving) return;
    if (bmPending) {
        alert('Apply the saved configuration before editing again.');
        return;
    }

    var c = bmClients[index];
    if (!c) return;

    if ((c.talkgroups || []).length > 1) {
        alert('This editor supports one static TG per client.');
        return;
    }

    bmCreating = false;
    clearBMSecrets();
    display('bm-password-row', false);
    loadBMSettings(c);
    display('bm-edit-network-row', !bmSavedSettings);

    setVal('bm-edit-network',
        c.network || 'brandmeister.network');

    q('bm-edit-network').disabled = true;

    var t = (c.talkgroups || [])[0] || {};
    var mapping = String(t.mapping || 'D,TS2');
    var separator = mapping.indexOf(',');
    var timeslot = separator < 0 ? '' : mapping.slice(separator + 1);

    fillSelect('bm-edit-module', bmModules.map(function(m) {
        return [m, m];
    }));

    setVal('bm-edit-name', c.name);
    setVal('bm-edit-id', String(c.dmrid || ''));
    setVal('bm-edit-tg', String(t.tg || ''));
    setVal('bm-edit-module', mapping.charAt(0));
    setVal('bm-edit-ts', timeslot === 'TS1' || timeslot === 'ts1' ? '1' : '2');

    q('bm-edit-name').readOnly = true;
    q('bm-edit-enabled').checked = !!c.enabled;

    bmEditRevision = bmRevision;
    filterBMModules(!t.mapping);
    display('bm-edit-panel', true);
}

function addBMClient() {
    if (bmSaving) return;
    if (bmPending) {
        alert('Apply the saved configuration before adding another client.');
        return;
    }

    if (!bmClients.length || !bmModules.length) {
        alert('Click Refresh bridges first.');
        return;
    }

    if (bmClients.length >= 9) {
        alert('Maximum of nine clients reached.');
        return;
    }

    bmCreating = true;
    clearBMSecrets();
    setVal('bm-edit-callsign', '');
    ['network', 'address', 'port'].forEach(function(field) {
        setVal('bm-custom-' + field, '');
    });
    loadBMSettings(null);
    display('bm-edit-network-row', true);

    q('bm-edit-network').disabled = false;

    setVal('bm-edit-network',
        'brandmeister.network');


    fillSelect('bm-edit-module', bmModules.map(function(m) {
        return [m, m];
    }));

    q('bm-edit-name').readOnly = false;

    
var primary = bmClients.find(function(c) {
    return c.name === 'MMDVMClient';
});

var base = primary ? String(primary.dmrid) : '';
var suffix = '';

for (var n = 1; n <= 99; n++) {
    var candidate = String(n).padStart(2, '0');

    var used = bmClients.some(function(c) {
        return c.name === 'MMDVMClient.' + candidate ||
               String(c.dmrid) === base + candidate;
    });

    if (!used) {
        suffix = candidate;
        break;
    }
}

setVal('bm-edit-name', 'MMDVMClient.' + suffix);
setVal('bm-edit-id',
    base.length === 7 ? base + suffix : '');

    setVal('bm-edit-tg', '');
    setVal('bm-edit-module', 'D');
    setVal('bm-edit-ts', '2');

    q('bm-edit-enabled').checked = true;

    
bmEditRevision = bmRevision;
    filterBMModules();
    display('bm-edit-panel', true);
}

function cancelBMEdit() {
    clearBMSecrets();
    display('bm-edit-panel', false);
}

function saveBMClient() {
    if (bmPending || bmSaving || q('bm-edit-save').disabled) return;

    var data = {
        name: val('bm-edit-name').trim(),
        dmrid: val('bm-edit-id').trim(),
        tg: val('bm-edit-tg').trim(),
        module: val('bm-edit-module'),
        ts: parseInt(val('bm-edit-ts'), 10),
        enabled: q('bm-edit-enabled').checked,
        create: bmCreating,
        // Existing clients send changed overrides in settings.Network.
        network: bmCreating ? val('bm-edit-network') : standardBMNetwork(editedBMNetwork()) || 'brandmeister.network',
        revision: bmEditRevision
    };

    if (!data.module) {
        alert('Select an eligible module before saving.');
        return;
    }
    if (!data.name || !data.dmrid || !data.tg) {
        alert('Client name, DMR ID and talkgroup are required.');
        return;
    }
    if (!data.create && bmSavedSettings && data.enabled) {
        var missing = missingBMSettings();
        if (missing.length) {
            alert(bmMissingMessage(missing));
            return;
        }
    }

    if (data.create && data.network === 'custom') {
        data.custom_network = val('bm-custom-network').trim();
        data.master_address = val('bm-custom-address').trim();
        data.master_port = val('bm-custom-port').trim();
        if (!data.custom_network || !data.master_address || !data.master_port) {
            alert('Enter the network identifier, master address and UDP port.');
            return;
        }
    }
    if (data.create && (data.network === 'amcomm.network' || data.network === 'custom')) {
        data.callsign = val('bm-edit-callsign').trim();
        if (!/^[A-Za-z0-9][A-Za-z0-9/-]{0,7}$/.test(data.callsign)) {
            alert('Enter a hotspot callsign of up to 8 letters, digits, hyphens or slashes, starting with a letter or digit.');
            return;
        }
        var secret = val('bm-edit-password');
        if (!/^[\x21-\x7e]{1,128}$/.test(secret) || /[#;]/.test(secret)) {
            alert('Enter the ' + (data.network === 'custom' ? 'master' : 'AmComm') + ' password (no spaces, # or ;).');
            return;
        }
        data.bridge_password = secret;
    }
    if (!data.create && bmSavedSettings) {
        var settings = {};
        bmSettingKeys.forEach(function(key) {
            var value = val('bm-setting-' + key);
            if (key === 'Network') value = value.trim();
            if (value !== bmSettingValue(key)) settings[key] = value;
        });
        bmSecretKeys.forEach(function(field) {
            var value = val('bm-setting-' + field[0]);
            if (value.trim()) settings[field[0]] = value;
        });
        if (Object.keys(settings).length) data.settings = settings;
    }

    if (!confirm('Save configuration for ' + data.name +
        '? Compatible changes will be applied automatically.')) return;

    bmSaving = true;
    clearBMSecrets();
    renderBMMissingSettings();

    adminPost('bm_save', data, function(resp) {
        bmSaving = false;
        showAlert(resp);

        if (resp && resp.status === 'ok') {
            bmPending = true;
            display('bm-edit-panel', false);
            var notice = q('bm-save-notice');
            if (notice) notice.textContent =
                'Configuration saved. Applying compatible changes; ' +
                'restart only when required by the configuration.';
            
            adminPost('bm_list', {}, function(config) {
                if (!config || config.status !== 'ok') {
                    showAlert(config);
                    refreshBMManager();
                    return;
                }

                if (config.restart_required) {
                    refreshBMManager();
                    return;
                }

                if (!config.pending) {
                    refreshBMManager();
                    return;
                }

                adminPost('config_reload', {}, function(result) {
                    showAlert(result);
                    refreshBMManager();
                });
            });

        }
    });
}

function reloadURFConfig() {
    if (!confirm(
        'Reload configuration? BrandMeister clients may briefly reconnect.'
    )) return;

    adminPost('config_reload', {}, function(resp) {
        showAlert(resp);
        refreshBMManager();
    });
}

function restartURFService() {
    if (!confirm(
        'Restart URFD-NG? ALL connected users will be disconnected.'
    )) return;

    adminPost('service_restart', {}, function(resp) {
        showAlert(resp);
    });
}

// The host worker verifies and installs updates. Admin only displays its latest
// report and optionally queues the exact revision and approval the operator confirmed.
var softwareUpdateView = null, softwareUpdateWriting = false;
// Display-only correlation across reconnect and sign-in; never used to authorize or replay a request.
var softwareUpdateTargetKey = 'urf-admin-update-target';
var softwareUpdateTarget = loadSoftwareUpdateTarget();
var softwareUpdateWarning = 'This update may take 10–15 minutes. Please be patient. The reflector will restart, and you’ll need to sign back in to Admin.';
var queuedUpdateMessage = 'Waiting to update';
var doNotRetryUpdate = 'No need to click Update again.';

function resetSoftwareUpdate(message) {
    softwareUpdateView = null;
    if (!q('software-update-status')) return;
    q('software-update-status').textContent = message || 'Sign in to check software update status.';
    q('software-update-result').textContent = '';
    q('software-update-details').textContent = '';
    syncSoftwareUpdate();
}

function syncSoftwareUpdate() {
    var view = softwareUpdateView, target = softwareUpdateTarget;
    q('software-update-refresh').disabled = !view || softwareUpdateWriting;
    q('software-update-request').disabled = !view || !view.offer || view.reading || softwareUpdateWriting;
    q('software-update-dismiss').hidden = !target || !!target.dismissed;
    q('software-update-dismiss').disabled = softwareUpdateWriting || !view || !target || !!target.dismissed ||
        (!view.unavailable && (!!view.active || !!target.offerTime));
    q('software-update-dismiss-note').hidden = q('software-update-dismiss').disabled;
}

function updateSha(value) {
    return typeof value === 'string' && value.length === 40 && !/[^0-9a-f]/.test(value);
}

function loadSoftwareUpdateTarget() {
    try {
        var target = JSON.parse(sessionStorage.getItem(softwareUpdateTargetKey));
        if (target && updateSha(target.candidate) && updateSha(target.approval) &&
            typeof target.queued === 'boolean') {
            return { candidate: target.candidate, approval: target.approval, queued: target.queued,
                offerTime: target.queued && Number.isSafeInteger(target.offerTime) && target.offerTime > 0
                    ? target.offerTime : undefined, dismissed: target.dismissed === true };
        }
        sessionStorage.removeItem(softwareUpdateTargetKey);
    } catch (e) {}
    return null;
}

function saveSoftwareUpdateTarget(target) {
    softwareUpdateTarget = target;
    try {
        if (target) sessionStorage.setItem(softwareUpdateTargetKey, JSON.stringify(target));
        else sessionStorage.removeItem(softwareUpdateTargetKey);
    } catch (e) {}
}

function dismissSoftwareUpdateTarget() {
    if (!softwareUpdateView || !softwareUpdateTarget || q('software-update-dismiss').disabled) return;
    // Dismiss local progress, not the acknowledged request or its stale-offer fence.
    if (softwareUpdateTarget.offerTime) {
        softwareUpdateTarget.dismissed = true;
        saveSoftwareUpdateTarget(softwareUpdateTarget);
    } else saveSoftwareUpdateTarget(null);
    q('software-update-result').textContent = '';
    q('software-update-status').textContent = 'Checking software update status…';
    refreshSoftwareUpdate(true);
}

function renderSoftwareUpdate(view, reply) {
    var message = 'Software updates are unavailable. The host must opt in and report a recent update check.';
    var result = q('software-update-result'), fence = softwareUpdateTarget;
    var target = fence && !fence.dismissed ? fence : null;
    var progress = '', details = '';
    var phases = {
        idle: 'No approved update is available.',
        available: 'Approved update available.',
        applying: 'Host is updating',
        interrupted: 'The update was interrupted or progress could not be verified. Inspect the host before reconciling.',
        updated: 'The host reports a completed update.',
        blocked: 'The host blocked the update.',
        failed: 'The host did not complete the update.'
    };
    view.offer = null;
    if (reply && reply.status === 'ok' && reply.format === 1 &&
        ['ready', 'busy', 'read_only'].includes(reply.availability) &&
        ['manual', 'automatic'].includes(reply.mode) && typeof reply.phase === 'string' &&
        Object.prototype.hasOwnProperty.call(phases, reply.phase) &&
        updateSha(reply.installed) && (reply.candidate === '' || updateSha(reply.candidate)) &&
        (reply.approval === '' || updateSha(reply.approval)) &&
        (reply.candidate === '') === (reply.approval === '') &&
        (reply.phase !== 'available' || (reply.candidate && reply.candidate !== reply.installed)) &&
        Number.isSafeInteger(reply.checked_at) && reply.checked_at > 0) {
        view.unavailable = false;
        var available = reply.phase === 'available', busy = reply.availability === 'busy';
        var ready = available && reply.mode === 'manual' && reply.availability === 'ready';
        var matching = target && reply.candidate === target.candidate && reply.approval === target.approval;
        var installed = target && reply.installed === target.candidate;
        // The pre-request offer can still arrive after the ack. A newer check,
        // different ready offer, or host outcome releases that fence.
        var staleOffer = ready && fence && reply.candidate === fence.candidate && reply.approval === fence.approval &&
            fence.offerTime && reply.checked_at <= fence.offerTime;
        var waiting = !installed && matching && target.queued && target.offerTime && available && (busy || staleOffer);
        var tag = available && typeof reply.tag === 'string' && reply.tag.length <= 1014 &&
            /^urf-update-[0-9]+$/.test(reply.tag) ? reply.tag : '';
        view.active = reply.phase === 'applying' || busy || staleOffer;
        if (fence && fence.offerTime && ((ready && !staleOffer) || (target && (installed ||
            (!available && reply.phase !== 'applying' && !busy && reply.checked_at >= fence.offerTime))))) {
            delete fence.offerTime;
            saveSoftwareUpdateTarget(target);
        }
        message = waiting ? queuedUpdateMessage : staleOffer ? 'Waiting for a fresh host status report.' : available && busy
            ? 'Host is busy. Wait for the next status check.' : tag ? 'Approved update available: ' + tag : phases[reply.phase];
        if (waiting || reply.phase === 'applying') progress = doNotRetryUpdate;
        else if (target && !installed && !target.queued) {
            progress = 'Queueing was not confirmed. Check host status before trying again.';
        }
        if (installed) progress = 'Requested revision is installed.';
        else if (target && reply.phase === 'updated') progress = 'The completed update is not the one you requested.';
        details = 'Installed revision: ' + reply.installed.slice(0, 12) + '.';
        if (reply.candidate && reply.candidate !== reply.installed) details += ' Approved revision: ' + reply.candidate.slice(0, 12) + '.';
        if (available) details += ' Signed approval: ' + reply.approval.slice(0, 12) + '.';
        if (target && !matching && !installed) details += ' Tracked revision: ' + target.candidate.slice(0, 12) + '.';
        if (!view.active) {
            if (ready) view.offer = { candidate: reply.candidate, approval: reply.approval, checked_at: reply.checked_at, tag: tag };
            else if (available && reply.mode === 'manual') details += ' Update requests are unavailable from Admin (read-only).';
        }
        if (reply.mode === 'automatic') details += ' Automatic updates are managed by the host.';
    } else {
        view.unavailable = true;
        if (fence || view.active) message = 'Current update progress is unavailable. Waiting for a host status report.';
    }
    if (result.textContent !== progress) result.textContent = progress;
    if (q('software-update-details').textContent !== details) q('software-update-details').textContent = details;
    var status = q('software-update-status');
    if (status.textContent !== message) status.textContent = message;
    syncSoftwareUpdate();
}

async function refreshSoftwareUpdate(force) {
    var view = softwareUpdateView;
    if (!view || softwareUpdateWriting || (view.reading && !force)) return;
    var serial = ++view.serial, reply;
    view.reading = true;
    syncSoftwareUpdate();
    try { reply = await URF.request('software_update_status', {}); } catch (e) { reply = null; }
    if (view !== softwareUpdateView || serial !== view.serial) return;
    view.reading = false;
    if (reply && authLost(reply)) { setToken(''); showLogin(); return; }
    renderSoftwareUpdate(view, reply);
}

async function requestSoftwareUpdate() {
    var view = softwareUpdateView;
    if (!view || !view.offer || view.reading || softwareUpdateWriting) return;
    var offer = view.offer;
    if (!window.confirm('Queue approved update' + (offer.tag ? ' ' + offer.tag : '') + '?\n' +
        'Approved revision: ' + offer.candidate + '\n' +
        'Signed approval: ' + offer.approval + '\n\n' +
        softwareUpdateWarning + '\nActive users will disconnect.')) return;

    softwareUpdateWriting = true;
    // A lost reply (including a page reload) does not mean the host did not queue it.
    var previousTarget = softwareUpdateTarget;
    var attempt = { candidate: offer.candidate, approval: offer.approval, queued: false };
    saveSoftwareUpdateTarget(attempt);
    view.offer = null;
    syncSoftwareUpdate();
    q('software-update-result').textContent = 'Queueing update request…';
    var reply;
    try { reply = await URF.request('software_update_request', { candidate: offer.candidate, approval: offer.approval, confirmation: 'UPDATE' }); }
    catch (e) { reply = null; }
    softwareUpdateWriting = false;
    var queued = reply && reply.status === 'ok' && reply.queued === true;
    if (softwareUpdateTarget === attempt) {
        if (queued) {
            attempt.queued = true;
            attempt.offerTime = offer.checked_at;
            saveSoftwareUpdateTarget(attempt);
        } else if (reply && ['auth', 'update_invalid', 'update_unavailable', 'update_busy',
            'update_candidate_changed'].includes(reply.code)) {
            // Roll back the rejected attempt only while it still owns tracking.
            saveSoftwareUpdateTarget(previousTarget);
        }
    }
    if (view !== softwareUpdateView) {
        if (softwareUpdateView) syncSoftwareUpdate();
        return;
    }
    if (reply && authLost(reply)) { setToken(''); showLogin(); return; }
    if (queued) {
        view.active = true;
        q('software-update-status').textContent = queuedUpdateMessage;
        q('software-update-result').textContent = doNotRetryUpdate;
    } else {
        q('software-update-result').textContent = reply && reply.code === 'update_candidate_changed'
            ? 'The approved revision or signed approval changed. Check the new status before confirming another request.'
            : 'Update request not confirmed. Check the status before trying again.';
    }
    refreshSoftwareUpdate(true);
}

function doBlockReset() {
    adminPost('block_reset', {}, function (resp) {
        showAlert(resp);
        refreshStatus();
    });
}

function doClearUsers() {
    adminPost('clear_users', {}, function (resp) { showAlert(resp); });
}

// the log: urfd keeps its last 2000 lines; after the first call only the new ones are fetched
var LOG_KEEP = 2000;
var logLines = [], logSeq = 0, logStart = 0;

function refreshLog() {
    var args = { lines: LOG_KEEP };
    if (logSeq) args.since = logSeq;
    adminPost('log', args, function (resp) {
        if (resp.status !== 'ok' || !resp.lines) return;
        var fresh = resp.seq - logSeq;    // lines written since the last answer
        if (!logSeq || resp.start !== logStart || fresh > resp.lines.length) {
            // the first answer, urfd started again, or more new lines than it keeps: what it has
            logLines = resp.lines.map(logEntry);
        } else if (fresh > 0) {
            // only the ones not appended yet (two answers to the same since)
            logLines = logLines.concat(resp.lines.slice(-fresh).map(logEntry));
        } else return;
        if (logLines.length > LOG_KEEP) logLines = logLines.slice(-LOG_KEEP);
        logSeq = resp.seq;
        logStart = resp.start;
        renderLog();
    });
}

// the kinds of lines, the first that fits: from the words of urfd's messages (a line whose
// message changes falls back to none)
var LOG_KINDS = [
    { k: 'deny',   label: 'Refused',   re: /(Gatekeeper blocking|[Dd]enied|[Rr]ejected|[Rr]efusing|authentication failed|wrong password|not allowed|invalid callsign|illegal argument)/ },
    { k: 'err',    label: 'Errors',    re: /\b(ERROR|[Ee]rror|[Ff]ailed|[Cc]annot|[Cc]an't|unsuccessful|[Rr]efused)\b/ },
    { k: 'warn',   label: 'Warnings',  re: /\b(WARNING|[Ww]arning|timeout)\b/ },
    { k: 'join',   label: 'Logins',    re: /(New client|added with protocol|: login |logged in|Client: connected to|SvxReflector: TCP connected|interlink from|\blinked to\b|to link on module)/ },
    { k: 'leave',  label: 'Logouts',   re: /(removed with protocol|[Dd]isconnect|\bunlinked\b|logged out|\blogout\b)/ },
    { k: 'stream', label: 'Transmissions', re: /(Opening stream|Closing stream|stream opened|talker (start|stop)\b|: talker [A-Z0-9])/ },
    { k: 'admin',  label: 'Admin',     re: /\bAdmin:/ }
];
var logFilter = '';    // a kind to show alone, '' for all

// a callsign as stations have them: a prefix with a digit, letters after it
var LOG_CALLSIGN = /\b([A-Z0-9]{1,3}[0-9][A-Z]{1,4})\b/g;

function logEntry(l) {
    var m = /^(\d\d:\d\d:\d\d )(.*)$/.exec(l);
    var e = { time: m ? m[1] : '', text: m ? m[2] : l, kind: '' };
    for (var i = 0; i < LOG_KINDS.length; i++)
        if (LOG_KINDS[i].re.test(e.text)) { e.kind = LOG_KINDS[i].k; break; }
    return e;
}

function setLogFilter(kind) {
    logFilter = logFilter === kind ? '' : kind;
    renderLog();
}

// the legend: a kind's color, how many of the lines searched it has, a click shows it alone;
// built once, then only its numbers and state change (a focused chip stays)
function renderLogLegend(counts) {
    var box = q('log-legend');
    if (!box) return;
    if (!box.children.length)
        box.innerHTML = LOG_KINDS.map(function (d) {
            return '<button type="button" class="lg lg-' + d.k + '" data-kind="' + d.k + '" onclick="URFAdmin.setLogFilter(' + jsArg(d.k) + ')">' +
                esc(d.label) + ' <span></span></button>';
        }).join('');
    Array.prototype.forEach.call(box.children, function (b) {
        var k = b.dataset.kind;
        b.classList.toggle('on', logFilter === k);
        b.setAttribute('aria-pressed', logFilter === k);
        b.lastChild.textContent = counts[k] || 0;
    });
}

// the lines of the kind chosen with the search text, colored by kind, the text found marked;
// the view stays at the end while it is there
function renderLog() {
    var pre = q('log-output');
    if (!pre) return;
    var atEnd = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 24;
    var term = val('log-search').trim().toLowerCase();
    var html = [], counts = {};
    logLines.forEach(function (e) {
        if (term && e.text.toLowerCase().indexOf(term) < 0) return;
        if (e.kind) counts[e.kind] = (counts[e.kind] || 0) + 1;
        if (logFilter && e.kind !== logFilter) return;
        // the text found marked: split on it before escaping, so no entity is cut
        var body = '';
        if (term) {
            var low = e.text.toLowerCase(), at = 0, hit;
            while ((hit = low.indexOf(term, at)) >= 0) {
                body += esc(e.text.slice(at, hit)) + '<mark>' + esc(e.text.slice(hit, hit + term.length)) + '</mark>';
                at = hit + term.length;
            }
            body += esc(e.text.slice(at));
        } else body = esc(e.text);
        // callsigns of logins and transmissions bold, not while searching (the text found is marked)
        if (!term && (e.kind === 'join' || e.kind === 'stream')) body = body.replace(LOG_CALLSIGN, '<b>$1</b>');
        html.push('<span' + (e.kind ? ' class="k-' + e.kind + '"' : '') + '><span class="t">' + esc(e.time) + '</span>' + body + '</span>');
    });
    renderLogLegend(counts);
    pre.innerHTML = html.length ? html.join('\n') : '<span class="t">' + (term || logFilter ? 'No line with that' : 'No lines yet') + '</span>';
    if (atEnd) pre.scrollTop = pre.scrollHeight;
}

function refreshStatus() {
    var content = activeAdminContent();
    if (!content) return;
    adminPost('status', {}, function (resp) {
        if (activeAdminContent() !== content || resp.status !== 'ok') return;
        q('status-reflector').textContent = resp.reflector || '?';
        var v = URF.state.info && URF.state.info.version;
        q('status-version').textContent = v || resp.version || '?';
        // Populate module dropdowns from available modules
        if (resp.modules) {
            // a string of letters ("ADMSZ"), or a list of them
            var mods = Array.prototype.slice.call(resp.modules).map(function (m) { return [m, m]; });
            fillSelect('add-module', mods);
            fillSelect('dcs-local-mod', mods);
            fillSelect('ysf-local-mod', mods);
        }
        // Show/hide protocol options based on what's active
        var protos = [];
        // one entry per MMDVMClient connection when there are several
        var clis = resp.mmdvm_clients || [];
        if (clis.length > 1) {
            clis.forEach(function (c) { protos.push(['mmdvmclient' + (c.client > 1 ? parseInt(c.client, 10) : ''), c.name + ' (' + c.network + ')']); });
        } else if (resp.mmdvm_active) protos.push(['mmdvmclient', 'MMDVMClient']);
        if (resp.svx_active) protos.push(['svxreflector', 'SvxReflector']);
        if (resp.svxs_active) protos.push(['svx', 'SVX']);
        if (!resp.mmdvm_active && !resp.svx_active && !resp.svxs_active) protos.push(['', 'No TG protocol active']);
        fillSelect('add-protocol', protos);
        syncTimeslot();
        // Reconnect buttons
        var cliBtns = q('mmdvm-reconnect-list');
        cliBtns.innerHTML = '';
        if (clis.length > 1) {
            display('btn-reconnect-mmdvm', false);
            clis.forEach(function (c) {
                append(cliBtns, '<button class="btn" onclick="URFAdmin.doReconnect(\'mmdvmclient\',' + parseInt(c.client, 10) + ')" title="' + esc(c.network) + (c.connected ? '' : ', not connected') + '">Reconnect ' + esc(c.name) + '</button> ');
            });
        } else display('btn-reconnect-mmdvm', !!resp.mmdvm_active);
        display('btn-reconnect-svx', !!resp.svx_active);
        display('btn-reconnect-dcsclient', !!resp.dcsclient_active);
        display('btn-reconnect-dextraclient', !!resp.dextraclient_active);
        display('btn-reconnect-dplusclient', !!resp.dplusclient_active);
        display('dcs-mapping-section', resp.dcsclient_active || resp.dextraclient_active || resp.dplusclient_active);
        display('btn-reconnect-ysfclient', !!resp.ysfclient_active);
        display('ysf-mapping-section', !!resp.ysfclient_active);
        display('svxs-user-section', !!resp.svxs_active);
        display('svxs-peers-section', !!resp.svxs_active);
        if (resp.svxs_active) refreshSvxsPeerList();
        pluginNames = {};
        (resp.plugins || []).forEach(function (p) { pluginNames[String(p.name).toLowerCase()] = p.name; });
        renderPluginSections(resp.plugins);
        display('mmdvm-user-section', !!resp.mmdvm_server_active);
        display('mmdvm-peers-section', !!resp.mmdvm_server_active);
        if (resp.mmdvm_server_active) { refreshMmdvmUserList(); refreshMmdvmPeerList(); }

        syncIndex();

        // Block rules — collect bidirectional pairs
        var blockedPairs = {};  // "A|B" (sorted) -> true
        if (resp.blocks && resp.blocks.length > 0) {
            resp.blocks.forEach(function (b) {
                if (b.from === b.to) return;
                blockedPairs[[b.from, b.to].sort().join('|')] = true;
            });
            var html = '';
            Object.keys(blockedPairs).forEach(function (k) {
                var parts = k.split('|');
                html += '<button type="button" class="btn small danger" onclick="URFAdmin.doToggleBlock(\'unblock\',' + jsArg(parts[0]) + ',' + jsArg(parts[1]) + ')" title="Unblock">'
                    + esc(parts[0]) + ' &#8596; ' + esc(parts[1]) + ' &#10005;</button>';
            });
            q('block-rules').innerHTML = html;
        } else {
            q('block-rules').innerHTML = '<span class="muted">No protocol pair is blocked.</span>';
        }

        // Populate protocol dropdowns from active protocols
        if (resp.active_protocols) {
            var list = resp.active_protocols.slice().sort().map(function (p) { return [p, p]; });
            fillSelect('block-proto-a', list);
            fillSelect('block-proto-b', list);
        }
    });
}

function refreshTCStats() {
    adminPost('tc_stats', {}, function (resp) {
        var body = tbody('tc-table-body');
        if (resp.status === 'ok' && resp.modules) {
            var codecNames = { 0: '-', 1: 'D-Star', 2: 'DMR', 3: 'Codec2/1600', 4: 'Codec2/3200', 5: 'P25', 6: 'USRP/PCM', 7: 'SVX/OPUS' };
            resp.modules.forEach(function (m) {
                var connLabel = m.connected ? '<span class="state-ok">connected</span>' : '<span class="state-bad">disconnected</span>';
                var streamLabel = m.streaming ? '<span class="txtag">TX</span> ' + esc(m.user || '?') : '<span class="muted">idle</span>';
                var codec = codecNames[m.codec_in] || '-';
                var rtt = '-';
                var packets = m.total_packets || 0;
                var mismatches = m.mismatch_count || 0;
                if (!m.connected) {
                    codec = '-'; packets = '-'; mismatches = '-';
                } else if (m.rt_count > 0 && m.rt_min_ms >= 0) {
                    rtt = m.rt_min_ms + ' / ' + m.rt_avg_ms + ' / ' + m.rt_max_ms + ' ms';
                }
                append(body,
                    '<tr>' +
                    '<td>' + esc(m.module) + '</td>' +
                    '<td>' + connLabel + '</td>' +
                    '<td>' + streamLabel + '</td>' +
                    '<td>' + esc(codec) + '</td>' +
                    '<td>' + esc(packets) + '</td>' +
                    '<td>' + esc(mismatches) + '</td>' +
                    '<td>' + esc(rtt) + '</td>' +
                    '</tr>'
                );
            });
        }
        if (!resp.modules || resp.modules.length === 0) append(body, '<tr class="empty"><td colspan="7">No transcoded modules</td></tr>');
    });
}

// the sections of urfd's plugins, drawn from the description each plugin gives
// in the status (plugins[].ui, see docs/PLUGINS.md); nothing here knows a plugin
var pluginUi = {};      // section element id -> {plugin, section}
var pluginUiKey = '';   // what is drawn, so it is drawn again only after a change

function pluginSlug(s) { return String(s).toLowerCase().replace(/[^a-z0-9]+/g, '-'); }

function renderPluginSections(plugins) {
    var active = (plugins || []).filter(function (p) { return p.active && Array.isArray(p.ui) && p.ui.length; });
    var key = JSON.stringify(active.map(function (p) { return [p.name, p.ui]; }));
    if (key === pluginUiKey) return;
    pluginUiKey = key;
    pluginUi = {};
    var nav = q('plugin-nav'), box = q('plugin-sections');
    nav.innerHTML = ''; box.innerHTML = '';
    active.forEach(function (p) {
        p.ui.forEach(function (sec) {
            var id = 'plugin-' + pluginSlug(p.name) + '-' + pluginSlug(sec.id || '');
            var title = sec.title || p.name;
            var cols = Array.isArray(sec.columns) ? sec.columns : [];
            var ncol = cols.length + (sec.remove ? 1 : 0);
            pluginUi[id] = { plugin: p.name, section: sec };
            append(nav, '<a href="#' + id + '">' + esc(title) + '</a>');
            var html = '<section class="admin-sec" id="' + id + '">' +
                '<header><h2>' + esc(title) + '</h2>' + (sec.list ? '<button class="btn small quiet" data-plugin-refresh="' + id + '">Refresh</button>' : '') + '</header>';
            if (sec.form && Array.isArray(sec.form.fields)) {
                html += '<form class="form-row" data-plugin-form="' + id + '">';
                sec.form.fields.forEach(function (f) {
                    html += '<label>' + esc(f.label || f.name) +
                        ' <input type="' + (f.type === 'password' ? 'password' : 'text') + '" class="field w-' + (f.width === 'm' ? 'm' : 's') + '" name="' + esc(f.name) + '"' +
                        (f.placeholder ? ' placeholder="' + esc(f.placeholder) + '"' : '') + (f.required ? ' required' : '') + '></label>';
                });
                html += '<button type="submit" class="btn primary">' + esc(sec.form.submit || 'Add') + '</button></form>';
            }
            if (sec.list) {
                html += '<div class="scroll"><table class="t' + (ncol <= 3 ? ' narrow' : '') + '"><thead><tr>' +
                    cols.map(function (c) { return '<th>' + esc(c.label || c.key) + '</th>'; }).join('') + (sec.remove ? '<th></th>' : '') +
                    '</tr></thead><tbody><tr class="empty"><td colspan="' + ncol + '">Loading</td></tr></tbody></table></div>';
            }
            append(box, html + '</section>');
        });
    });
    refreshPluginSections();
    syncIndex();
}

function pluginCell(c, row) {
    var v = row[c.key];
    if (c.format === 'list') v = (Array.isArray(v) && v.length) ? v.join(', ') : '';
    else if (c.format === 'time') v = v ? new Date(v * 1000).toLocaleString() : '';
    else if (c.format === 'bool') v = v ? 'yes' : 'no';
    var html = (v === undefined || v === null || v === '') ? '-' : esc(v);
    if (c.source) html += dbTag(row[c.source]);
    return '<td>' + html + '</td>';
}

function refreshPluginSection(id) {
    var ui = pluginUi[id];
    if (!ui || !ui.section.list) return;
    var sec = ui.section, cols = Array.isArray(sec.columns) ? sec.columns : [];
    pluginPost(ui.plugin, sec.list.command, {}, function (resp) {
        var sect = q(id); if (!sect) return;
        var body = sect.querySelector('tbody');
        body.innerHTML = '';
        var rows = (resp.status === 'ok' && Array.isArray(resp[sec.list.rows])) ? resp[sec.list.rows] : [];
        rows.forEach(function (row) {
            var tr = '<tr>' + cols.map(function (c) { return pluginCell(c, row); }).join('');
            if (sec.remove)
                tr += '<td><button class="btn small danger" data-plugin-remove="' + id + '" data-value="' + esc(row[sec.remove.key]) + '">Remove</button></td>';
            append(body, tr + '</tr>');
        });
        if (!rows.length)
            append(body, '<tr class="empty"><td colspan="' + (cols.length + (sec.remove ? 1 : 0)) + '">' + esc(sec.list.empty || 'Nothing to show') + '</td></tr>');
    });
}

function refreshPluginSections() { Object.keys(pluginUi).forEach(refreshPluginSection); }

function dbTag(source) {
    // users from the credential database get a tag, those from urfd.ini none
    return source === 'db' ? ' <span class="muted">(database)</span>' : '';
}

function refreshCredentials() {
    adminPost('credentials_status', {}, function (resp) {
        var body = tbody('cred-table-body');
        if (resp.status !== 'ok') {
            append(body, '<tr class="empty"><td colspan="2">' + esc(resp.message || 'No answer') + '</td></tr>');
            return;
        }
        if (resp.backend === 'ini') {
            append(body, '<tr class="empty"><td colspan="2">No database: the logins come from urfd.ini only ([Credentials] Backend = ini)</td></tr>');
            display('btn-cred-flush', false);
            return;
        }
        [
            ['Backend', esc(resp.backend)],
            ['Database', resp.connected ? '<span class="state-ok">connected</span>' : '<span class="state-bad">not connected</span>'],
            ['Logins in the cache', esc(resp.cached)],
            ['Cache hits / misses', esc(resp.hits) + ' / ' + esc(resp.misses)],
            ['Database errors', esc(resp.errors)]
        ].forEach(function (r) { append(body, '<tr><th scope="row">' + r[0] + '</th><td>' + r[1] + '</td></tr>'); });
        display('btn-cred-flush', true);
    });
}

function doCredentialsFlush() {
    adminPost('credentials_flush', {}, function (resp) {
        showAlert(resp, 'cred-alerts');
        refreshCredentials();
    });
}

// the index marks the section in view: the last one whose top has passed a quarter of the window
function markIndex() {
    var links = Array.prototype.filter.call(document.querySelectorAll('.admin-index a[href^="#"]'), function (a) { return a.style.display !== 'none'; });
    var cur = null, line = window.innerHeight / 4;
    links.forEach(function (a) {
        var sec = document.getElementById(a.getAttribute('href').slice(1));
        if (sec && sec.getBoundingClientRect().top <= line) cur = a;
    });
    if (!cur && links.length) cur = links[0];
    links.forEach(function (a) { if (a === cur) a.setAttribute('aria-current', 'true'); else a.removeAttribute('aria-current'); });
}
window.addEventListener('scroll', function () { if (mountRoot) markIndex(); }, { passive: true });

// the index lists only the sections the running protocols use
function syncIndex() {
    document.querySelectorAll('.admin-index a[href^="#"]').forEach(function (a) {
        var sec = document.getElementById(a.getAttribute('href').slice(1));
        a.style.display = (sec && sec.style.display !== 'none') ? '' : 'none';
    });    markIndex();
}

function showAlert(resp, target) {
    resp = resp || {
        status: 'error',
        message: 'No response from server'
    };
    var box = q(target || 'admin-alerts');
    if (!box) return;
    var cls = resp.status === 'ok' ? 'ok' : 'bad';
    box.innerHTML = '<div class="alert ' + cls + '" role="status"><span>' + esc(resp.message || resp.status) + '</span>' +
        '<button type="button" class="close" aria-label="Dismiss" onclick="this.parentNode.remove()">&times;</button></div>';
}

function formatSeconds(s) {
    if (s < 0) return '<span class="muted">none</span>';
    return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
}

// the timeslot belongs to MMDVMClient talkgroups only
function syncTimeslot() { display('ts-group', String(val('add-protocol')).indexOf('mmdvmclient') === 0); }


var cfgRequest = 0, cfgRevision = '', cfgBusy = false, cfgFields = [];
var cfgDraftExists = false, cfgDraftRevision = null, cfgDraftMayBeStale = false;
function cfgReset() {
    ++cfgRequest;
    cfgRevision = ''; cfgFields = [];
    cfgDraftExists = false; cfgDraftRevision = null; cfgDraftMayBeStale = false;
    if (!mountRoot) { cfgBusy = false; return; }
    q('general-config-groups').textContent = '';
    q('general-config-note').textContent = '';
    q('general-backups').textContent = '';
    q('general-activation-note').textContent = '';
    q('general-config-advanced').open = false;
    cfgSetBusy(false);
}
function cfgSetBusy(busy) {
    cfgBusy = busy;
    q('general-config-groups').inert = busy;
    q('general-backups').inert = busy;
    q('sec-general-config').querySelectorAll('[data-config-action]').forEach(function(button) {
        var action = button.dataset.configAction;
        button.disabled = busy || (action !== 'refresh' && !cfgRevision) ||
            ((action === 'discard' || action === 'activate') && !cfgDraftExists);
    });
    q('general-config-load').hidden = !cfgDraftExists;
    q('general-config-draft').textContent = !cfgDraftExists ? '' : cfgDraftMayBeStale ?
        'The draft was kept, but may be stale because saved settings changed. Review it before replacing or discarding it.' :
        'A separate draft is saved. Loading it fills in the form without applying it.';
}
function cfgCurrent(serial) { return mountRoot !== null && serial === cfgRequest; }
function cfgReadDraft(resp) {
    cfgDraftExists = resp.draft_exists === true;
    // An empty token proves absence; a missing or inconsistent token does not.
    cfgDraftRevision = typeof resp.draft_revision === 'string' && Boolean(resp.draft_revision) === resp.draft_exists ?
        resp.draft_revision : null;
}
function cfgAuthLost(resp) {
    if (!authLost(resp)) return false;
    setToken(''); showLogin(); return true;
}
function cfgEditedFields() { return cfgFields.filter(function(f) { return f.input.value !== f.original; }); }
function cfgIsName(change) { return change.section === 'Modules' && /^Description[A-Z]$/.test(change.key); }
function cfgProtocolNames(value) {
    return String(value).split(',').map(function(n){return n.trim();}).filter(Boolean);
}
function cfgSyncProtocols() {
    cfgFields.forEach(function(f){if(f.syncProtocols) f.syncProtocols(); if(f.syncMembership) f.syncMembership();});
}
function cfgProtocolControl(field, cell, available) {
    var input=field.input, controls=document.createElement('div'), choices=document.createElement('div'), info=document.createElement('small');
    input.type='hidden';
    controls.style.cssText='display:flex;flex-wrap:wrap;gap:6px;margin:4px 0 8px';
    choices.style.cssText='display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:6px;margin-bottom:8px';
    var boxes=[];
    function sync() {
        var selected=cfgProtocolNames(input.value);
        selected.forEach(function(n){if(!boxes.some(function(b){return b.value===n;})) add(n);});
        boxes.forEach(function(b){b.checked=selected.indexOf(b.value)!==-1;});
        info.textContent=selected.length ? selected.length+' selected' : 'No protocols selected — choose at least one before saving.';
    }
    function update() {
        if(cfgBusy){sync();return;}
        var selected=boxes.filter(function(b){return b.checked;}).map(function(b){return b.value;});
        var original=cfgProtocolNames(field.original);
        if(selected.length===original.length && original.every(function(n){return selected.indexOf(n)!==-1;})) input.value=field.original;
        else input.value=selected.join(',');
        sync();
    }
    function add(n) {
        var label=document.createElement('label'), box=document.createElement('input');
        label.style.cssText='display:flex;align-items:center;gap:6px;overflow-wrap:anywhere';
        box.type='checkbox';box.value=n;box.setAttribute('aria-label',n);box.addEventListener('change',update);
        label.appendChild(box);label.appendChild(document.createTextNode(n));choices.appendChild(label);boxes.push(box);
    }
    available.forEach(add);
    // Always offer outbound permission, but leave it unchanged on bulk select.
    if (available.indexOf('MMDVMClient') === -1) add('MMDVMClient');
    function action(text,fn){var b=document.createElement('button');b.type='button';b.className='btn small quiet';b.textContent=text;b.onclick=function(){if(!cfgBusy)fn();};controls.appendChild(b);}
    action('Select all except MMDVMClient',function(){boxes.forEach(function(b){if(b.value!=='MMDVMClient')b.checked=true;});update();});
    action('Clear all',function(){boxes.forEach(function(b){b.checked=false;});update();});
    action('Reset selection',function(){input.value=field.original;sync();});
    cell.appendChild(controls);cell.appendChild(choices);cell.appendChild(info);
    field.syncProtocols=sync;sync();
}

async function refreshGeneralConfig() {
    if (!mountRoot || cfgBusy) return;
    if (cfgEditedFields().length && !confirm('Discard unsaved changes and refresh?')) return;
    var serial = ++cfgRequest, host = q('general-config-groups');
    cfgFields = []; cfgRevision = ''; cfgDraftRevision = null;
    cfgSetBusy(true);
    host.textContent = 'Loading saved configuration…';
    try {
        var resp = await URF.request('general_config_list', {});
        if (!cfgCurrent(serial) || cfgAuthLost(resp)) return;
        if (resp.status !== 'ok' || !Array.isArray(resp.groups)) { host.textContent = 'Unable to load saved configuration.'; return; }
        cfgRevision = resp.revision;
        cfgReadDraft(resp);
        q('general-config-note').textContent = '';
        renderGeneralConfig(host, resp.groups);
    } catch (e) {
        if (cfgCurrent(serial)) host.textContent = 'Unable to load saved configuration.';
    } finally {
        if (cfgCurrent(serial)) cfgSetBusy(false);
    }
}

function renderGeneralConfig(host, groups) {
    host.textContent = '';
        groups.forEach(function(group) {
            var details = document.createElement('details');
            details.style.marginBottom = '0.8rem';
            var heading = document.createElement('summary'); heading.textContent = group.section;
            details.appendChild(heading);
            function makeTable(){var table=document.createElement('table');table.className='t';table.style.cssText='width:100%;table-layout:fixed';return table;}
            var table=makeTable(), moduleCards={}, names=[];
            if(group.section==='Modules') {
                group.settings.forEach(function(s){if(/^Protocols[A-Z]$/.test(s.key)) cfgProtocolNames(s.value).forEach(function(n){if(names.indexOf(n)===-1)names.push(n);});});
            }
            var grid=document.createElement('div');grid.style.cssText='display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,360px),1fr));gap:12px';
            function moduleTable(letter){
                if(moduleCards[letter])return moduleCards[letter];
                var card=document.createElement('div');card.className='cfg-module-card';card.dataset.module=letter;
                card.style.cssText='border:1px solid currentColor;border-radius:10px;padding:12px;min-width:0';
                var title=document.createElement('h3');title.textContent='Module '+letter;title.style.margin='0 0 8px';card.appendChild(title);
                var t=makeTable();card.appendChild(t);grid.appendChild(card);moduleCards[letter]=t;return t;
            }
            group.settings.forEach(function(setting) {
                var tr=document.createElement('tr'), key=document.createElement('th'), value=document.createElement('td');
                var fieldName = cfgIsName({section:group.section,key:setting.key}) ? 'Module name' :
                    group.section==='Modules' && /^Protocols[A-Z]$/.test(setting.key) ? 'Allowed protocols' : setting.key;
                key.scope='row';key.style.width='32%';key.style.overflowWrap='anywhere';key.textContent=fieldName;
                var badge=document.createElement('small');badge.className='tag';
                badge.textContent=setting.policy==='live'?(fieldName==='Allowed protocols'?'Reloads live':'Applies live'):
                    setting.policy==='save_restart'?'Saves to INI; restart manually':setting.policy==='restart'?'Needs restart':'Read only';
                key.appendChild(document.createElement('br'));key.appendChild(badge);
                value.style.whiteSpace='normal';value.style.overflowWrap='anywhere';
                if(setting.policy==='live' || setting.policy==='restart' || setting.policy==='save_restart') {
                    var input=document.createElement('input');input.type='text';input.value=setting.value;input.style.width='95%';input.maxLength=200;
                    input.setAttribute('aria-label',setting.key);value.appendChild(input);
                    if(setting.policy==='save_restart') { input.maxLength=1; input.placeholder='Not set'; }
                    var field={section:group.section,key:setting.key,policy:setting.policy,original:setting.value,input:input};cfgFields.push(field);
                    if(group.section==='Modules' && setting.key==='Modules') {
                        input.type='hidden';
                        var letters=document.createElement('div');letters.style.cssText='display:grid;grid-template-columns:repeat(auto-fit,minmax(55px,1fr));gap:6px';
                        var boxes=[];
                        'ABCDEFGHIJKLMNOPQRSTUVWXYZ'.split('').forEach(function(letter){
                            var label=document.createElement('label'),box=document.createElement('input');box.type='checkbox';box.value=letter;box.setAttribute('aria-label','Enable module '+letter);
                            label.appendChild(box);label.appendChild(document.createTextNode(letter));letters.appendChild(label);boxes.push(box);
                            box.addEventListener('change',function(){if(cfgBusy){field.syncMembership();return;}input.value=boxes.filter(function(b){return b.checked;}).map(function(b){return b.value;}).join('');field.syncMembership();});
                        });
                        field.syncMembership=function(){boxes.forEach(function(b){b.checked=input.value.indexOf(b.value)!==-1;});};field.syncMembership();value.appendChild(letters);
                        var help=document.createElement('small');help.textContent='Add or remove modules A–Z. New modules default to M17 only. Stage additions and removals separately. Dependencies must be cleared before removal. Membership activation requires a restart.';value.appendChild(help);
                    } else if(group.section==='Modules' && /^Protocols[A-Z]$/.test(setting.key))cfgProtocolControl(field,value,names);
                } else {value.textContent=setting.value;}
                tr.appendChild(key);tr.appendChild(value);
                var match=group.section==='Modules' && /^(?:Description|Protocols)([A-Z])$/.exec(setting.key);
                (match?moduleTable(match[1]):table).appendChild(tr);
            });
            if(table.rows.length)details.appendChild(table);
            if(group.section==='Modules'){
                var help=document.createElement('p');help.className='hint';help.textContent='Protocol choices are taken from saved module settings. Changes require validation; removing permissions may interrupt affected traffic. Clear all cannot be saved.';details.appendChild(help);details.appendChild(grid);
            }
            host.appendChild(details);
        });
}
async function editGeneralConfig(action) {
    if (!mountRoot || cfgBusy || !cfgRevision) return;
    var serial = cfgRequest, note = q('general-config-note');
    var fields = cfgEditedFields();
    var live = fields.some(function(f) {return f.policy === 'live';});
    var restart = fields.some(function(f) {return f.policy === 'restart';});
    var saveRestart = fields.some(function(f) {return f.policy === 'save_restart';});
    if (action !== 'load' && action !== 'discard' && saveRestart && (live || restart || action === 'stage')) {
        note.textContent = 'Save listener autolinks separately. Restart the reflector manually after saving.';
        return;
    }
    if (action !== 'discard' && action !== 'load' && !fields.length) { note.textContent = 'No changes to save.'; return; }
    if ((action === 'save' || action === 'apply') && live && restart) {
        note.textContent = 'Nothing saved. Save live changes and restart-required changes separately. Undo one kind of edit in the form and save again.';
        return;
    }
    if (action === 'apply' && restart) { note.textContent = 'Restart-required changes must be staged separately.'; return; }
    if (action === 'save') action = restart ? 'stage' : 'apply';
    if (action === 'apply' && saveRestart && !confirm('Save listener autolinks? Restart the reflector manually to apply them.')) return;
    if (action === 'apply' && !saveRestart && fields.some(function(f) { return !cfgIsName(f); })) {
        var warning = fields.some(function(f) {return f.section === 'Modules' && /^Protocols[A-Z]$/.test(f.key);}) ?
            ' Module permission changes may interrupt traffic on affected modules.' : '';
        if (!confirm('Save and request a live configuration reload?' + warning)) return;
    }
    if ((action === 'load' || action === 'discard') && !cfgDraftExists) return;
    var draftWrite = action === 'stage' || action === 'discard';
    if (draftWrite && cfgDraftRevision === null) {
        note.textContent = 'The draft revision is unavailable. Refresh saved settings before changing the draft.';
        return;
    }
    if (action === 'stage' && cfgDraftExists && !confirm('Replace the existing saved draft? No restart will happen and running settings will not change.')) return;
    if (action === 'discard' && !confirm('Delete the separate saved draft?')) return;
    var changes = action === 'load' || action === 'discard' ? [] :
        fields.map(function(f) {return {section:f.section,key:f.key,value:f.input.value};});
    var request = {action:action,revision:cfgRevision,changes:changes};
    if (draftWrite) request.draft_revision = cfgDraftRevision;
    cfgSetBusy(true);
    note.textContent = 'Processing…';
    try {
        var resp = await URF.request('general_config_edit', request);
        if (!cfgCurrent(serial) || cfgAuthLost(resp)) return;
        if (resp.status !== 'ok') {
            note.textContent = resp.message || (draftWrite ? 'Draft operation failed. Refresh saved settings before trying again.' : 'Operation failed.');
            return;
        }
        note.textContent = resp.message || 'Operation completed.';
        if (action === 'load') {
            cfgLoadValues(resp.changes, 'draft', note);
        } else if (action === 'stage') {
            cfgReadDraft({draft_exists:true,draft_revision:resp.draft_revision});
            cfgDraftMayBeStale = false;
            note.textContent = 'Draft saved separately. No restart happened and running settings did not change.';
            if (cfgDraftRevision === null) note.textContent += ' Refresh saved settings before changing the draft again.';
        } else if (action === 'discard') {
            cfgDraftExists = false; cfgDraftRevision = ''; cfgDraftMayBeStale = false;
        } else if (action === 'apply') {
            cfgRevision = resp.revision;
            fields.forEach(function(f,i) { f.original = changes[i].value; });
            cfgDraftMayBeStale = true;
            cfgSetBusy(true);
            if (!resp.restart_required) {
                note.textContent = 'Saved; checking running settings…';
                await cfgVerifyRunning(serial, changes, note);
            }
        }
    } catch (e) {
        if (cfgCurrent(serial)) note.textContent = 'Request failed; refresh before retrying.';
    } finally {
        if (cfgCurrent(serial)) cfgSetBusy(false);
    }
}

function cfgLoadValues(changes, source, note) {
    if (!Array.isArray(changes)) { note.textContent = 'Unable to load the ' + source + '.'; return; }
    var matches = changes.map(function(c) {
        return {change: c, field: cfgFields.find(function(f) { return f.section === c.section && f.key === c.key; })};
    }).filter(function(entry) { return entry.field && typeof entry.change.value === 'string'; });
    if (matches.some(function(entry) {
        return entry.field.input.value !== entry.field.original && entry.field.input.value !== entry.change.value;
    }) && !confirm('Replace unsaved edits to settings in this ' + source + '? Other edits will stay in the form.')) {
        note.textContent = 'Nothing loaded. Your edits are unchanged.';
        return;
    }
    matches.forEach(function(entry) {
        entry.field.input.value = entry.change.value;
        var group = entry.field.input.closest('details');
        if (group) group.open = true;
    });
    cfgSyncProtocols();
    var skipped = changes.length - matches.length;
    note.textContent = (matches.length ? 'Loaded ' + matches.length + ' settings from the ' + source + '.' : 'No matching editable settings in the ' + source + '.') +
        (skipped ? ' ' + skipped + ' settings did not match this form and were not loaded.' : '') +
        ' Nothing applied. Review the form before saving.';
}

async function cfgVerifyRunning(serial, changes, note) {
    try {
        for (var attempts = 0; attempts < 30 && cfgCurrent(serial); ++attempts) {
            var state = await URF.request('general_config_list', {});
            if (!cfgCurrent(serial) || cfgAuthLost(state)) return;
            if (state.status === 'ok' && typeof state.draft_exists === 'boolean') {
                cfgReadDraft(state);
                cfgSetBusy(true);
            }
            if (state.status === 'ok' && state.revision === cfgRevision && changes.every(function(c) {
                if (cfgIsName(c)) return (state.running_module_descriptions || {})[c.key.slice(-1)] === c.value;
                if (c.section === 'MMDVM' && c.key === 'DynamicTimeout') return state.running_dynamic_timeout === Number(c.value);
                if (c.section === 'Modules' && /^Protocols[A-Z]$/.test(c.key)) {
                    var actual = (state.running_module_protocols || {})[c.key.slice(-1)] || [];
                    var expected = cfgProtocolNames(c.value);
                    // Runtime lists can include aliases; verify requested names as before.
                    return expected.length && expected.every(function(n) {return actual.indexOf(n) !== -1;});
                }
                return false;
            })) {
                note.textContent = changes.some(cfgIsName) ? 'Changes are live.' : 'Saved; requested running settings verified.';
                return;
            }
            if (attempts < 29) await new Promise(function(resolve) { setTimeout(resolve, 1000); });
        }
        if (cfgCurrent(serial)) note.textContent = 'Saved, but live application not confirmed. Refresh and inspect.';
    } catch (e) {
        if (cfgCurrent(serial)) note.textContent = 'Saved, but verification failed. Refresh and inspect.';
    }
}


async function listGeneralBackups() {
    if (!mountRoot || cfgBusy || !cfgRevision) return;
    var serial = cfgRequest, host = q('general-backups');
    cfgSetBusy(true);
    host.textContent = 'Loading backup history…';
    try {
        var resp = await URF.request('general_config_backups', {action:'list'});
        if (!cfgCurrent(serial) || cfgAuthLost(resp)) return;
        if (resp.status !== 'ok' || !Array.isArray(resp.backups)) {
            host.textContent = resp.message || 'Backup list failed.';
            return;
        }
        host.textContent = resp.backups.length ? '' : 'No private configuration backups found.';
        resp.backups.forEach(function(b) {
            var button = document.createElement('button');
            button.type = 'button'; button.className = 'btn small'; button.style.margin = '3px';
            button.textContent = 'Preview ' + new Date(b.timestamp * 1000).toLocaleString();
            button.onclick = function() { previewGeneralBackup(b.id); };
            host.appendChild(button);
        });
    } catch (e) {
        if (cfgCurrent(serial)) host.textContent = 'Backup request failed.';
    } finally {
        if (cfgCurrent(serial)) cfgSetBusy(false);
    }
}

async function previewGeneralBackup(id) {
    if (!mountRoot || cfgBusy || !cfgRevision) return;
    var serial = cfgRequest, note = q('general-config-note');
    cfgSetBusy(true);
    note.textContent = 'Loading backup preview…';
    try {
        var resp = await URF.request('general_config_backups', {action:'preview',backup_id:id,revision:cfgRevision});
        if (!cfgCurrent(serial) || cfgAuthLost(resp)) return;
        if (resp.status !== 'ok') { note.textContent = resp.message || 'Preview failed.'; return; }
        cfgLoadValues(resp.changes, 'backup preview', note);
    } catch (e) {
        if (cfgCurrent(serial)) note.textContent = 'Preview request failed.';
    } finally {
        if (cfgCurrent(serial)) cfgSetBusy(false);
    }
}

async function reviewGeneralActivation() {
    if (!mountRoot || cfgBusy || !cfgRevision || !cfgDraftExists) return;
    var serial = cfgRequest;
    cfgSetBusy(true);
    var note=q('general-activation-note');
    try {
        var r=await URF.request('general_config_activation',{action:'review'});
        if (!cfgCurrent(serial) || cfgAuthLost(r)) return;
        if(r.status!=='ok'){note.textContent=r.message||'Review failed';return;}
        var changes=r.changes.map(function(c){return '['+c.section+'] '+c.key+' = '+c.value;}).join('\n');
        if(!confirm('Activate this saved draft? All connected users of this reflector will disconnect.\n'+changes)) return;
        var a=await URF.request('general_config_activation',{action:'activate',revision:r.revision,draft_revision:r.draft_revision,confirmation:'RESTART'});
        if (!cfgCurrent(serial) || cfgAuthLost(a)) return;
        note.textContent=a.message||'Activation response received. Refresh status after reconnecting.';
    } catch(e){if (cfgCurrent(serial)) note.textContent='Connection interrupted or request failed. Reconnect and check activation status before retrying.';}
    finally{if (cfgCurrent(serial)) cfgSetBusy(false);}
}
async function generalActivationStatus() {
    if (!mountRoot || cfgBusy || !cfgRevision) return;
    var serial = cfgRequest;
    var note=q('general-activation-note');
    try {
        var r=await URF.request('general_config_activation',{action:'status'});
        if (!cfgCurrent(serial) || cfgAuthLost(r)) return;
        if(r.status!=='ok'){note.textContent=r.message||'Status unavailable';return;}
        note.textContent=(r.queued?'Activation pending. ':'')+(r.history||[]).map(function(h){return h.result+' — '+(h.timestamp||'');}).join(' | ');
        if(!note.textContent)note.textContent='No activation history.';
        note.textContent='Restart activation: M17 port or module membership. '+note.textContent;
    }catch(e){if (cfgCurrent(serial)) note.textContent='Status unavailable; reconnect and retry.';}
}

var MARKUP = '' +
'<div id="admin-login" class="login" style="display:none;">' +
'    <div><h1>Admin</h1><p class="lede">Sign in with [Admin] User and Password from urfd.ini. The dashboard keeps no copy of them.</p></div>' +
'    <div id="login-error" class="alert bad" style="display:none;"></div>' +
'    <p role="status" id="software-update-login-note"></p>' +
'    <form class="form-row" id="login-form">' +
'        <label style="flex:1 1 10rem">User <input type="text" class="field" id="admin-user" autocomplete="username" autocapitalize="off" spellcheck="false"></label>' +
'        <label style="flex:1 1 12rem">Password <input type="password" class="field" id="admin-password" autocomplete="current-password" required></label>' +
'        <button type="submit" class="btn primary">Sign in</button>' +
'    </form>' +
'</div>' +
'<div id="admin-content" style="display:none;">' +
'    <div class="tbl-head" style="margin-bottom:1.5rem">' +
'        <div><h1>Admin</h1><p class="lede"><span id="status-reflector">-</span>, urfd <span id="status-version">-</span>. Lists refresh every 10 seconds.</p></div>' +
'        <button class="btn quiet" onclick="URFAdmin.doLogout()">Sign out</button>' +
'    </div>' +
'    <div id="admin-alerts" style="margin-bottom:1rem"></div>' +
'    <div class="admin">' +
'        <nav class="admin-index" aria-label="Admin sections">' +
'            <a href="#sec-tg">Talkgroups</a>' +
'            <a href="#dcs-mapping-section">D-Star links</a>' +
'            <a href="#ysf-mapping-section">YSF links</a>' +
'            <a href="#sec-urf-peers">URF Peer Links</a>' +
'            <a href="#sec-xlx-peers">XLX Peer Links</a>' +
'            <a href="#svxs-user-section">SVX users</a>' +
'            <a href="#svxs-peers-section">SVX nodes</a>' +
'            <span id="plugin-nav" style="display:contents"></span>' +
'            <a href="#mmdvm-user-section">MMDVM users</a>' +
'            <a href="#mmdvm-peers-section">MMDVM nodes</a>' +
'            <a href="#sec-access">Access lists</a>' +
'            <a href="#sec-cred">Credentials</a>' +
'            <a href="#sec-tc">Transcoder</a>' +
'            <a href="#sec-bm">DMR Networks</a><a href="#sec-ctl">Protocol controls</a>' +
'            <a href="#sec-general-config">Reflector configuration</a>' +
'            <a href="#sec-maint">Maintenance</a>' +
'            <a href="#sec-log">Log</a>' +
'        </nav>' +
'        <div class="admin-body">' +
'            <section class="admin-sec" id="sec-tg">' +
'                <header><h2>Talkgroups</h2><button class="btn small quiet" onclick="URFAdmin.refreshTGList()">Refresh</button></header>' +
'                <form class="form-row" data-submit="addTG">' +
'                    <label>Protocol <select class="field w-m" id="add-protocol"><option value="mmdvmclient">MMDVMClient</option><option value="svxreflector">SvxReflector</option></select></label>' +
'                    <label>Talkgroup <input type="number" class="field w-s" id="add-tg" placeholder="26207" required></label>' +
'                    <label>Module <select class="field w-xs" id="add-module" required><option value="">-</option></select></label>' +
'                    <label id="ts-group">Timeslot <select class="field w-xs" id="add-ts"><option value="2">TS2</option><option value="1">TS1</option></select></label>' +
'                    <label>Timeout in s <input type="number" class="field w-s" id="add-ttl" value="900"></label>' +
'                    <button type="submit" class="btn primary">Add talkgroup</button>' +
'                </form>' +
'                <div class="scroll"><table class="t"><thead><tr><th>Protocol</th><th>Talkgroup</th><th>Module</th><th>Timeslot</th><th>Type</th><th>Direction</th><th>Ends in</th><th></th></tr></thead>' +
'                    <tbody id="tg-table-body"><tr class="empty"><td colspan="8">Loading</td></tr></tbody></table></div>' +
'            </section>' +
'            <section class="admin-sec" id="dcs-mapping-section" style="display:none;">' +
'                <header><h2>D-Star links</h2><button class="btn small quiet" onclick="URFAdmin.refreshDcsMapList()">Refresh</button></header>' +
'                <form class="form-row" data-submit="addDcsMap">' +
'                    <label>Protocol <select class="field w-s" id="dcs-proto"><option value="dcs">DCS</option><option value="dextra">DExtra</option><option value="dplus">DPlus</option></select></label>' +
'                    <label>Host <input type="text" class="field w-l" id="dcs-host" placeholder="dcs001.xreflector.net" required></label>' +
'                    <label>Port <input type="number" class="field w-s" id="dcs-port" value="30051"></label>' +
'                    <label>Remote module <select class="field w-xs" id="dcs-remote-mod"></select></label>' +
'                    <label>Local module <select class="field w-xs" id="dcs-local-mod"><option value="">-</option></select></label>' +
'                    <button type="submit" class="btn primary">Connect</button>' +
'                </form>' +
'                <div class="scroll"><table class="t"><thead><tr><th>Protocol</th><th>Reflector</th><th>Remote module</th><th>Local module</th><th>Status</th><th></th></tr></thead>' +
'                    <tbody id="dcs-map-table-body"><tr class="empty"><td colspan="6">Loading</td></tr></tbody></table></div>' +
'            </section>' +
'            <section class="admin-sec" id="ysf-mapping-section" style="display:none;">' +
'                <header><h2>YSF links</h2><button class="btn small quiet" onclick="URFAdmin.refreshYsfMapList()">Refresh</button></header>' +
'                <form class="form-row" data-submit="addYsfMap">' +
'                    <label>Host <input type="text" class="field w-l" id="ysf-host" placeholder="ysf.reflector.net" required></label>' +
'                    <label>Port <input type="number" class="field w-s" id="ysf-port" value="42000"></label>' +
'                    <label>Local module <select class="field w-xs" id="ysf-local-mod"><option value="">-</option></select></label>' +
'                    <label>DG-ID <input type="number" class="field w-xs" id="ysf-dgid" value="0" min="0" max="99"></label>' +
'                    <button type="submit" class="btn primary">Connect</button>' +
'                </form>' +
'                <div class="scroll"><table class="t"><thead><tr><th>Reflector</th><th>Local module</th><th>DG-ID</th><th>Status</th><th></th></tr></thead>' +
'                    <tbody id="ysf-map-table-body"><tr class="empty"><td colspan="5">Loading</td></tr></tbody></table></div>' +
'            </section>' +
'            <section class="admin-sec" id="sec-urf-peers">' +
'                <header><h2>URF Peer Links</h2><button class="btn small quiet" onclick="URFAdmin.refreshUrfPeerList(true)">Refresh</button></header>' +
'                <p class="hint" id="urf-peer-note" role="status">Loading URF peer links…</p>' +
'                <p class="hint">Ask the other reflector operator to add a reciprocal entry for your reflector with the same modules. Both reflectors must have URF enabled and permit URF on those modules.</p>' +
'                <div id="urf-peer-alerts"></div>' +
'                <form id="urf-peer-form" data-submit="addUrfPeer">' +
'                    <fieldset id="urf-peer-fields" class="form-row" disabled>' +
'                        <legend id="urf-peer-legend">Add URF peer link</legend>' +
'                        <label>Peer callsign <input class="field w-s" id="urf-peer-callsign" placeholder="URF123" autocomplete="off" autocapitalize="characters" spellcheck="false" required></label>' +
'                        <label>Peer host <input class="field w-l" id="urf-peer-address" placeholder="urf.example.net" autocomplete="off" autocapitalize="off" spellcheck="false" required></label>' +
'                        <label>UDP port <input type="number" class="field w-s" id="urf-peer-port" value="10017" min="1024" max="49000" step="1"></label>' +
'                        <fieldset style="border:0;margin:0;padding:0;min-width:0"><legend>Modules to share</legend>' +
'                            <div id="urf-peer-modules" style="display:flex;flex-wrap:wrap;gap:.25rem .55rem"></div>' +
'                        </fieldset>' +
'                        <button id="urf-peer-submit" type="submit" class="btn primary">Save peer link</button>' +
'                    </fieldset>' +
'                </form>' +
'                <button id="urf-peer-cancel" type="button" class="btn quiet" onclick="URFAdmin.resetUrfPeerForm()" hidden>Cancel edit</button>' +
'                <p class="hint" id="urf-peer-session-note">Live sessions are matched by callsign only. An existing session may still use earlier settings instead of the saved host, UDP port or modules shown here.</p>' +
'                <div class="scroll"><table class="t" aria-describedby="urf-peer-session-note">' +
'                    <thead><tr><th scope="col">Callsign</th><th scope="col">Host</th><th scope="col">Modules</th><th scope="col">UDP port</th><th scope="col">Live session for callsign</th><th scope="col">Actions</th></tr></thead>' +
'                    <tbody id="urf-peer-table-body"></tbody></table></div>' +
'            </section>' +
'            <section class="admin-sec" id="sec-xlx-peers">' +
'                <header><h2>XLX Peer Links</h2><button class="btn small quiet" onclick="URFAdmin.refreshXlxPeerList(true)">Refresh</button></header>' +
'                <p class="hint" id="xlx-peer-note" role="status">Loading XLX peer links…</p>' +
'                <p class="hint">Ask the other reflector operator to add a reciprocal entry for your reflector with the same modules. Both ends need compatible XLX peering, matching UDP ports and the same module letters. On Enhanced, enable XLXPeer and permit it on each shared module first.</p>' +
'                <div id="xlx-peer-alerts"></div>' +
'                <form id="xlx-peer-form" data-submit="addXlxPeer">' +
'                    <fieldset id="xlx-peer-fields" class="form-row" disabled>' +
'                        <legend id="xlx-peer-legend">Add XLX peer link</legend>' +
'                        <label>Peer callsign <input class="field w-s" id="xlx-peer-callsign" placeholder="XLX123" autocomplete="off" autocapitalize="characters" spellcheck="false" required></label>' +
'                        <label>Peer host <input class="field w-l" id="xlx-peer-address" placeholder="xlx.example.net" autocomplete="off" autocapitalize="off" spellcheck="false" required></label>' +
'                        <label>UDP port <input type="number" class="field w-s" id="xlx-peer-port" value="10002" min="1024" max="49000" step="1"></label>' +
'                        <fieldset style="border:0;margin:0;padding:0;min-width:0"><legend>Modules to share</legend>' +
'                            <div id="xlx-peer-modules" style="display:flex;flex-wrap:wrap;gap:.25rem .55rem"></div>' +
'                        </fieldset>' +
'                        <button id="xlx-peer-submit" type="submit" class="btn primary">Save peer link</button>' +
'                    </fieldset>' +
'                </form>' +
'                <button id="xlx-peer-cancel" type="button" class="btn quiet" onclick="URFAdmin.resetXlxPeerForm()" hidden>Cancel edit</button>' +
'                <p class="hint" id="xlx-peer-session-note">XLXPeer dials the effective UDP port (its own listener port), not the saved file port. Live sessions are matched by callsign only and may still use earlier settings.</p>' +
'                <div class="scroll"><table class="t" aria-describedby="xlx-peer-session-note">' +
'                    <thead><tr><th scope="col">Callsign</th><th scope="col">Host</th><th scope="col">Modules</th><th scope="col">Saved UDP port</th><th scope="col">Effective UDP port</th><th scope="col">Live session for callsign</th><th scope="col">Actions</th></tr></thead>' +
'                    <tbody id="xlx-peer-table-body"></tbody></table></div>' +
'            </section>' +
'            <section class="admin-sec" id="svxs-user-section" style="display:none;">' +
'                <header><h2>SVX users</h2><button class="btn small quiet" onclick="URFAdmin.refreshSvxsUserList()">Refresh</button></header>' +
'                <form class="form-row" data-submit="addSvxsUser">' +
'                    <label>Callsign <input type="text" class="field w-s" id="svxs-callsign" placeholder="N0CALL" required></label>' +
'                    <label>Password <input type="text" class="field w-m" id="svxs-password" required></label>' +
'                    <button type="submit" class="btn primary">Add user</button>' +
'                </form>' +
'                <div class="scroll"><table class="t narrow"><thead><tr><th>Callsign</th><th></th></tr></thead>' +
'                    <tbody id="svxs-user-table-body"><tr class="empty"><td colspan="2">Loading</td></tr></tbody></table></div>' +
'            </section>' +
'            <section class="admin-sec" id="svxs-peers-section" style="display:none;">' +
'                <header><h2>SVX nodes</h2><button class="btn small quiet" onclick="URFAdmin.refreshSvxsPeerList()">Refresh</button></header>' +
'                <div class="scroll"><table class="t"><thead><tr><th>Callsign</th><th>Talkgroups</th><th>Software</th><th>UDP</th><th>Connected since</th></tr></thead>' +
'                    <tbody id="svxs-peers-table-body"><tr class="empty"><td colspan="5">Loading</td></tr></tbody></table></div>' +
'            </section>' +
'            <div id="plugin-sections"></div>' +
'            <section class="admin-sec" id="mmdvm-user-section" style="display:none;">' +
'                <header><h2>MMDVM users</h2><button class="btn small quiet" onclick="URFAdmin.refreshMmdvmUserList()">Refresh</button></header>' +
'                <div id="mmdvm-user-alerts"></div>' +
'                <form class="form-row" data-submit="addMmdvmUser">' +
'                    <label>Callsign or DMR ID <input type="text" class="field w-m" id="mmdvm-user-id" placeholder="N0CALL or 2634000" required></label>' +
'                    <label>Password, optional <input type="text" class="field w-m" id="mmdvm-user-pw"></label>' +
'                    <button type="submit" class="btn primary">Add user</button>' +
'                </form>' +
'                <div class="scroll"><table class="t narrow"><thead><tr><th>DMR ID</th><th>Callsign</th><th></th></tr></thead>' +
'                    <tbody id="mmdvm-user-table-body"><tr class="empty"><td colspan="3">Loading</td></tr></tbody></table></div>' +
'            </section>' +
'            <section class="admin-sec" id="mmdvm-peers-section" style="display:none;">' +
'                <header><h2>MMDVM nodes</h2><button class="btn small quiet" onclick="URFAdmin.refreshMmdvmPeerList()">Refresh</button></header>' +
'                <div class="scroll"><table class="t"><thead><tr><th>Callsign</th><th>DMR ID</th><th>RX / TX in MHz</th><th>Location</th><th>Modem and software</th><th>Modules</th><th>Connected since</th></tr></thead>' +
'                    <tbody id="mmdvm-peers-table-body"><tr class="empty"><td colspan="7">Loading</td></tr></tbody></table></div>' +
'            </section>' +
'            <section class="admin-sec" id="sec-access">' +
'                <header><h2>Access lists</h2><button class="btn small quiet" onclick="URFAdmin.refreshAccessLists()">Refresh</button></header>' +
'                <p class="hint">Callsigns without suffix, * at the end for a prefix.</p>' +
'                <h3>Whitelist <span class="muted" style="font-weight:normal" id="whitelist-file"></span></h3>' +
'                <form class="form-row" data-submit="addWhitelist">' +
'                    <label>Callsign <input type="text" class="field w-m" id="whitelist-callsign" placeholder="N0CALL or DL*" required></label>' +
'                    <label>Note, optional <input type="text" class="field w-l" id="whitelist-note" maxlength="80"></label>' +
'                    <button type="submit" class="btn primary">Add to whitelist</button>' +
'                </form>' +
'                <div class="scroll"><table class="t narrow"><thead><tr><th>Callsign</th><th>Note</th><th></th></tr></thead>' +
'                    <tbody id="whitelist-table-body"><tr class="empty"><td colspan="3">Loading</td></tr></tbody></table></div>' +
'                <h3>Blacklist <span class="muted" style="font-weight:normal" id="blacklist-file"></span></h3>' +
'                <form class="form-row" data-submit="addBlacklist">' +
'                    <label>Callsign <input type="text" class="field w-m" id="blacklist-callsign" placeholder="N0CALL or LX*" required></label>' +
'                    <label>Note, optional <input type="text" class="field w-l" id="blacklist-note" maxlength="80"></label>' +
'                    <button type="submit" class="btn danger">Add to blacklist</button>' +
'                </form>' +
'                <div class="scroll"><table class="t narrow"><thead><tr><th>Callsign</th><th>Note</th><th></th></tr></thead>' +
'                    <tbody id="blacklist-table-body"><tr class="empty"><td colspan="3">Loading</td></tr></tbody></table></div>' +
'            </section>' +
'            <section class="admin-sec" id="sec-cred">' +
'                <header><h2>Credential database</h2><button class="btn small quiet" onclick="URFAdmin.refreshCredentials()">Refresh</button></header>' +
'                <div id="cred-alerts"></div>' +
'                <p class="hint">Logins of MMDVM and SVX users (and those of plugins) who are not in urfd.ini. After a change made directly in the database, flush the cache so it counts at the next login; changes made on this page count at once.</p>' +
'                <div class="scroll"><table class="t narrow"><tbody id="cred-table-body"><tr class="empty"><td colspan="2">Loading</td></tr></tbody></table></div>' +
'                <div style="margin-top:0.75rem"><button class="btn" id="btn-cred-flush" onclick="URFAdmin.doCredentialsFlush()" style="display:none;">Flush cache</button></div>' +
'            </section>' +
'            <section class="admin-sec" id="sec-tc">' +
'                <header><h2>Transcoder</h2><button class="btn small quiet" onclick="URFAdmin.refreshTCStats()">Refresh</button></header>' +
'                <div class="scroll"><table class="t"><thead><tr><th>Module</th><th>Connection</th><th>Stream</th><th>Codec</th><th>Packets</th><th>Mismatches</th><th>Round trip min / avg / max</th></tr></thead>' +
'                    <tbody id="tc-table-body"><tr class="empty"><td colspan="7">Loading</td></tr></tbody></table></div>' +
'            </section>' +
"<section class=\"admin-sec\" id=\"sec-bm\">\n<header><h2>DMR Network Manager</h2></header>\n<p class=\"hint\">Configured MMDVMClient connections</p>\n<p class=\"hint\">Use only approved networks and configurations. BrandMeister prohibits hotspot/MMDVM reflector bridging. Use an approved bridge such as OpenBridge.</p>\n\n<div class=\"form-row\">\n<button class=\"btn primary\"\nonclick=\"URFAdmin.refreshBMManager()\">\nRefresh bridges\n</button> \n<button class=\"btn primary\"\nonclick=\"URFAdmin.addBMClient()\">Add client</button>\n</div>\n\n<div class=\"scroll\">\n<table class=\"t\">\n<thead>\n<tr>\n<th>Connector</th><th>Network / Master</th>\n<th>DMR ID</th>\n<th>Talkgroups / Modules</th>\n<th>Status</th><th>Actions</th>\n</tr>\n</thead>\n<tbody id=\"bm-manager-body\">\n<tr><td colspan=\"6\">Click Refresh bridges</td></tr>\n</tbody>\n</table>\n</div>\n\n<p class=\"hint\" id=\"bm-save-notice\"></p>\n\n<div id=\"bm-edit-panel\" style=\"display:none\">\n<h3>Client configuration</h3>\n\n<div class=\"form-row\">\n\n<label id=\"bm-edit-network-row\">DMR Network\n<select class=\"field\" id=\"bm-edit-network\" onchange=\"URFAdmin.filterBMModules()\">\n<option value=\"brandmeister.network\">BrandMeister</option>\n<option value=\"amcomm.network\">AmComm</option>\n<option value=\"custom\">Custom MMDVM network</option>\n</select>\n</label>\n<label>Client name\n<input class=\"field\" id=\"bm-edit-name\">\n</label>\n\n<label>DMR hotspot ID\n<input class=\"field\" id=\"bm-edit-id\">\n</label>\n</div>\n\n<div class=\"form-row\">\n<label id=\"bm-password-row\" style=\"display:none\"><span id=\"bm-password-label\">Master password</span>\n<input type=\"password\" autocomplete=\"new-password\" class=\"field\" id=\"bm-edit-password\" maxlength=\"128\">\n</label>\n<label>Talkgroup\n<input class=\"field\" id=\"bm-edit-tg\">\n<a id=\"bm-tg-directory\" target=\"_blank\"\nrel=\"noopener noreferrer\">Browse talkgroups</a>\n</label>\n\n<label>Module\n<select class=\"field\" id=\"bm-edit-module\" aria-describedby=\"bm-module-note\"></select>\n</label>\n\n<label>Timeslot\n<select class=\"field\" id=\"bm-edit-ts\">\n<option value=\"1\">TS1</option>\n<option value=\"2\">TS2</option>\n</select>\n</label>\n\n<label>\n<input type=\"checkbox\" id=\"bm-edit-enabled\">\nEnabled\n</label>\n</div>\n<p class=\"hint\" id=\"bm-module-note\" role=\"status\"></p>\n\n" +
'<div id="bm-callsign-row" class="form-row" style="display:none">' +
' <label>Hotspot callsign <input class="field" id="bm-edit-callsign" maxlength="8"></label>' +
'</div>' +
'<div id="bm-custom-fields" class="form-row" style="display:none">' +
' <label>Network identifier <input class="field" id="bm-custom-network" maxlength="128"></label>' +
' <label>Master address <input class="field" id="bm-custom-address" maxlength="253"></label>' +
' <label>Master UDP port <input class="field" id="bm-custom-port" inputmode="numeric" maxlength="5"></label>' +

'</div>' +
bmSettingsMarkup() +
"<p class=\"hint\">A DMR ID, talkgroup and module are required even when disabled.</p>" +
"<p class=\"hint\">\nOne static talkgroup per client.\nCredentials remain on the server.\nThe module must permit MMDVMClient traffic when enabled.\nCross-codec audio requires transcoding.\n</p>\n\n<div class=\"form-row\">\n<button class=\"btn primary\" id=\"bm-edit-save\"\nonclick=\"URFAdmin.saveBMClient()\">Save &amp; Apply</button>\n\n<button class=\"btn\"\nonclick=\"URFAdmin.cancelBMEdit()\">Cancel</button>\n</div>\n</div>\n</section>" +
'            <section class="admin-sec" id="sec-ctl">' +
'                <header><h2>Protocol controls</h2></header>' +
'                <div class="form-row" style="background:none;border:0;padding:0">' +
'                    <button class="btn" id="btn-reconnect-mmdvm" onclick="URFAdmin.doReconnect(\'mmdvmclient\')">Reconnect MMDVMClient</button>' +
'                    <span id="mmdvm-reconnect-list"></span>' +
'                    <button class="btn" id="btn-reconnect-svx" onclick="URFAdmin.doReconnect(\'svxreflector\')">Reconnect SvxReflector</button>' +
'                    <button class="btn" id="btn-reconnect-dcsclient" onclick="URFAdmin.doReconnect(\'dcsclient\')" style="display:none;">Reconnect DCS client</button>' +
'                    <button class="btn" id="btn-reconnect-dextraclient" onclick="URFAdmin.doReconnect(\'dextraclient\')" style="display:none;">Reconnect DExtra client</button>' +
'                    <button class="btn" id="btn-reconnect-dplusclient" onclick="URFAdmin.doReconnect(\'dplusclient\')" style="display:none;">Reconnect DPlus client</button>' +
'                    <button class="btn" id="btn-reconnect-ysfclient" onclick="URFAdmin.doReconnect(\'ysfclient\')" style="display:none;">Reconnect YSF client</button>' +
'                </div>' +

'                <h3>Blocked protocol pairs</h3>' +
'                <p class="hint">Traffic does not cross between a blocked pair, in either direction.</p>' +
'                <div class="blocks" id="block-rules"></div>' +
'                <div class="form-row">' +
'                    <label>Protocol <select id="block-proto-a" class="field w-m"></select></label>' +
'                    <span aria-hidden="true" style="padding-bottom:0.35rem">&#8596;</span>' +
'                    <label>Protocol <select id="block-proto-b" class="field w-m"></select></label>' +
'                    <button class="btn danger" onclick="URFAdmin.doToggleBlock(\'block\')">Block</button>' +
'                    <button class="btn" onclick="URFAdmin.doToggleBlock(\'unblock\')">Unblock</button>' +
'                    <button class="btn quiet" onclick="URFAdmin.doBlockReset()">Back to urfd.ini</button>' +
'                </div>' +
'            </section>' +
'            <section class="admin-sec" id="sec-general-config">' +
'                <header><h2>Reflector configuration</h2><div style="display:flex;flex-wrap:wrap;gap:6px">' +
'                    <button type="button" class="btn primary" data-config-action="save" onclick="URFAdmin.editGeneralConfig(\'save\')" disabled>Save changes</button>' +
'                    <button type="button" class="btn" id="general-config-load" data-config-action="load" onclick="URFAdmin.editGeneralConfig(\'load\')" hidden>Load draft</button>' +
'                    <button type="button" class="btn small quiet" data-config-action="refresh" onclick="URFAdmin.refreshGeneralConfig()">Refresh saved settings</button>' +
'                </div></header>' +
'                <p class="hint">These are your saved settings, which may differ from what is running. Live changes take effect without a restart. Changes that need a restart are saved as a separate draft; saving never restarts the reflector.</p>' +
'                <div><p id="general-config-note" role="status"></p><p id="general-config-draft" class="hint" role="status"></p></div>' +
'                <div id="general-config-groups"></div>' +
'                <details id="general-config-advanced"><summary>Advanced</summary>' +
'                    <p class="hint">Validate checks your edits without saving. Staging saves a separate draft without changing the running reflector. Restart activation is off by default, requires explicit authorization, and supports only module membership or the M17 port.</p>' +
'                    <div style="display:flex;flex-wrap:wrap;gap:6px;margin:8px 0">' +
'                        <button type="button" class="btn small" data-config-action="validate" onclick="URFAdmin.editGeneralConfig(\'validate\')" disabled>Validate</button>' +
'                        <button type="button" class="btn small" data-config-action="stage" onclick="URFAdmin.editGeneralConfig(\'stage\')" disabled>Stage draft</button>' +
'                        <button type="button" class="btn small danger" data-config-action="discard" onclick="URFAdmin.editGeneralConfig(\'discard\')" disabled>Discard draft</button>' +
'                        <button type="button" class="btn small" data-config-action="backups" onclick="URFAdmin.listGeneralBackups()" disabled>Backup history</button>' +
'                        <button type="button" class="btn small" data-config-action="activate" onclick="URFAdmin.reviewGeneralActivation()" disabled>Review / activate draft</button>' +
'                        <button type="button" class="btn small" data-config-action="status" onclick="URFAdmin.generalActivationStatus()" disabled>Activation status</button>' +
'                    </div>' +
'                    <div id="general-backups"></div><p id="general-activation-note" role="status"></p>' +
'                </details>' +
'            </section>' +
'            <section class="admin-sec" id="sec-maint">' +
'                <header><h2>Maintenance</h2></header>' +
'                <h3>Signed software update</h3>' +
'                <p role="status" id="software-update-status">Checking software update status…</p>' +
'                <small id="software-update-details"></small>' +
'                <p class="hint">' + softwareUpdateWarning + ' Active users will disconnect.</p>' +
'                <div class="form-row">' +
'                    <button type="button" class="btn small" id="software-update-refresh" onclick="URFAdmin.refreshSoftwareUpdate(true)" disabled>Refresh update status</button>' +
'                    <button type="button" class="btn danger" id="software-update-request" onclick="URFAdmin.requestSoftwareUpdate()" disabled>Update</button>' +
'                    <button type="button" class="btn small" id="software-update-dismiss" onclick="URFAdmin.dismissSoftwareUpdateTarget()" hidden>Dismiss update tracking</button>' +
'                    <small id="software-update-dismiss-note" hidden>Dismissal stops tracking in Admin; it does not cancel the host request.</small>' +
'                </div>' +
'                <p role="status" id="software-update-result"></p>' +
"<h3>Reflector Maintenance</h3>\n<div class=\"form-row\">\n<button class=\"btn\"\nonclick=\"URFAdmin.reloadURFConfig()\">\nReload configuration\n</button>\n<button class=\"btn danger\"\nonclick=\"URFAdmin.restartURFService()\">\nRestart URFD-NG\n</button>\n</div>\n<p class=\"hint\">\nRestarting disconnects all reflector users.\n</p>\n" +
'                <p class="hint">Empties the last heard list for every visitor. It cannot be undone.</p>' +
'                <div><button class="btn danger" onclick="URFAdmin.doClearUsers()">Clear last heard list</button></div>' +
'            </section>' +
'            <section class="admin-sec" id="sec-log">' +
'                <header><h2>Log</h2><input type="search" class="field w-m" id="log-search" placeholder="Search" aria-label="Search the log"><button class="btn small quiet" onclick="URFAdmin.refreshLog()">Refresh</button></header>' +
'                <div class="log-legend" id="log-legend"></div>' +
'                <pre id="log-output" class="log-out"></pre>' +
'            </section>' +
'        </div>' +
'    </div>' +
'</div>';

// what the buttons in the page call
window.URFAdmin = {
    refreshGeneralConfig: refreshGeneralConfig,
    editGeneralConfig: editGeneralConfig,
    listGeneralBackups: listGeneralBackups,
    reviewGeneralActivation: reviewGeneralActivation,
    generalActivationStatus: generalActivationStatus,
    toggleBMEnabled: toggleBMEnabled,
    filterBMModules: filterBMModules,
    deleteBMClient: deleteBMClient,
    reconnectBMClient: reconnectBMClient,
    pauseBMClient: pauseBMClient,
    resumeBMClient: resumeBMClient,

    editBMClient: editBMClient,
    addBMClient: addBMClient,
    saveBMClient: saveBMClient,
    cancelBMEdit: cancelBMEdit,

    refreshBMManager: refreshBMManager,
    reloadURFConfig: reloadURFConfig,
    dismissSoftwareUpdateTarget: dismissSoftwareUpdateTarget,
    restartURFService: restartURFService,
    refreshSoftwareUpdate: refreshSoftwareUpdate,
    requestSoftwareUpdate: requestSoftwareUpdate,

    toggleBMBridge: toggleBMBridge,
    removeTG: removeTG, doKerchunk: doKerchunk, doReconnect: doReconnect, removeDstarMap: removeDstarMap,
    removeYsfMap: removeYsfMap, removeSvxsUser: removeSvxsUser, removeMmdvmUser: removeMmdvmUser,
    doToggleBlock: doToggleBlock, doBlockReset: doBlockReset, doClearUsers: doClearUsers, doLogout: doLogout,
    doCredentialsFlush: doCredentialsFlush, refreshTGList: refreshTGList, refreshDcsMapList: refreshDcsMapList,
    refreshYsfMapList: refreshYsfMapList, refreshUrfPeerList: urfPeers.refresh, resetUrfPeerForm: urfPeers.cancel, refreshXlxPeerList: xlxPeers.refresh, resetXlxPeerForm: xlxPeers.cancel, refreshSvxsUserList: refreshSvxsUserList, refreshSvxsPeerList: refreshSvxsPeerList,
    refreshMmdvmUserList: refreshMmdvmUserList, refreshMmdvmPeerList: refreshMmdvmPeerList, refreshCredentials: refreshCredentials,
    refreshTCStats: refreshTCStats, refreshLog: refreshLog, setLogFilter: setLogFilter, refreshAccessLists: refreshAccessLists, removeAccess: removeAccess
};
var forms = { addTG: addTG, addDcsMap: addDcsMap, addYsfMap: addYsfMap, addUrfPeer: urfPeers.add, addXlxPeer: xlxPeers.add, addSvxsUser: addSvxsUser, addMmdvmUser: addMmdvmUser,
    addWhitelist: function () { addAccess('white'); }, addBlacklist: function () { addAccess('black'); } };

URF.pages.admin = {
    refresh: false,
    mount: function (el) {
        mountRoot = el;
        el.innerHTML = MARKUP;
        cfgReset();
        // remote module letters A to Z
        var s = q('dcs-remote-mod');
        for (var i = 65; i <= 90; i++) { var o = document.createElement('option'); o.value = o.textContent = String.fromCharCode(i); s.appendChild(o); }
        q('login-form').addEventListener('submit', function (e) { e.preventDefault(); doLogin(); });
        el.addEventListener('submit', function (e) {
            var f = e.target;
            if (f.dataset.submit && forms[f.dataset.submit]) { e.preventDefault(); forms[f.dataset.submit](); return; }
            if (f.dataset.pluginForm) {
                e.preventDefault();
                var id = f.dataset.pluginForm, ui = pluginUi[id];
                if (!ui) return;
                var args = {};
                f.querySelectorAll('input[name]').forEach(function (i) { args[i.name] = i.value; });
                pluginPost(ui.plugin, ui.section.form.command, args, function (resp) {
                    showAlert(resp);
                    if (resp.status === 'ok') { f.reset(); refreshPluginSection(id); }
                });
            }
        });
        el.addEventListener('click', function (e) {
            var r = e.target.closest('[data-plugin-refresh]');
            if (r) { refreshPluginSection(r.dataset.pluginRefresh); return; }
            var d = e.target.closest('[data-plugin-remove]');
            if (d) {
                var id = d.dataset.pluginRemove, ui = pluginUi[id];
                if (!ui) return;
                var args = {};
                args[ui.section.remove.arg || ui.section.remove.key] = d.dataset.value;
                pluginPost(ui.plugin, ui.section.remove.command, args, function (resp) {
                    showAlert(resp);
                    if (resp.status === 'ok') refreshPluginSection(id);
                });
            }
        });
        el.addEventListener('input', function (e) {
            if (e.target.id === 'log-search') renderLog();
            if (e.target.id.indexOf('bm-setting-') === 0) renderBMMissingSettings();
            if (e.target.id === 'bm-setting-Network' || e.target.id === 'bm-setting-MasterAddress') filterBMModules();
        });
        el.addEventListener('change', function (e) {
            if (e.target.id === 'add-protocol') syncTimeslot();
            if (e.target.id === 'dcs-proto') setVal('dcs-port', portDefaults[e.target.value] || 30051);
            if (e.target.id === 'bm-edit-enabled') filterBMModules();
            if (e.target.id === 'bm-edit-module' && !bmCreating) filterBMModules();
        });
        pluginUi = {}; pluginUiKey = '';
        if (URF.state.connected) resume();
        else showLogin();
    },
    unmount: function () {
        mountRoot = null;
        urfPeers.unmount();
        xlxPeers.unmount();
        softwareUpdateView = null;
        cancelBMEdit();
        cfgReset();
        stopRefresh();
    },
    update: function () {}
};

// a new connection has no login yet: the token logs it in again
URF.onOpen.push(function () { if (mountRoot) resume(); });
URF.onClose.push(function () {
    cancelBMEdit(); stopRefresh(); urfPeers.suspend(); xlxPeers.suspend();
    resetSoftwareUpdate('Disconnected. Update status is unknown. The dashboard will try to reconnect.');
});

})();

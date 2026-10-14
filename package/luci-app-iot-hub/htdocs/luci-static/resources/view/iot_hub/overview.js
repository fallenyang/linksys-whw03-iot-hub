'use strict';
'require view';
'require fs';
'require ui';
'require rpc';

return view.extend({
	load: function() {
		return Promise.all([
			fs.read('/etc/sinric_config.json').then(function(res) {
				try { return JSON.parse(res); } catch(e) { return {}; }
			}).catch(function() { return {}; }),
			fs.read('/etc/devices.json').then(function(res) {
				try { return JSON.parse(res); } catch(e) { return []; }
			}).catch(function() { return []; }),
			L.resolveDefault(fs.exec('/usr/sbin/hub_ctl', ['status']), null)
		]);
	},

	render: function(data) {
		var cfg = data[0] || {};
		var devices = data[1] || [];
		var statusRaw = data[2] ? data[2].stdout : '';
		var status = {};
		try { status = JSON.parse(statusRaw); } catch(e) {}

		var m = E('div', { 'class': 'cbi-map' }, [
			E('h2', {}, _('Linksys Velop WHW03 IoT Hub Gateway')),
			E('div', { 'class': 'cbi-map-descr' }, _('Control and monitor embedded Zigbee 3.0 (EM3581) and Bluetooth Low Energy (CSR8811) radios bridged with Sinric Pro Cloud.'))
		]);

		// Status Section
		var sStatus = m.appendChild(E('div', { 'class': 'cbi-section' }, [
			E('h3', {}, _('Radio & Gateway Status')),
			E('div', { 'class': 'cbi-section-node' }, [
				E('table', { 'class': 'table' }, [
					E('tr', { 'class': 'tr' }, [
						E('td', { 'class': 'td', 'style': 'width:30%; font-weight:bold;' }, _('Zigbee Coordinator (EM3581)')),
						E('td', { 'class': 'td' }, [
							E('span', { 'class': 'badge' }, status.zigbee && status.zigbee.status === 'online' ? '🟢 Online (EZSP v8)' : '⚪ Initializing')
						])
					]),
					E('tr', { 'class': 'tr' }, [
						E('td', { 'class': 'td', 'style': 'font-weight:bold;' }, _('Bluetooth Low Energy (CSR8811)')),
						E('td', { 'class': 'td' }, [
							E('span', { 'class': 'badge' }, status.bluetooth && status.bluetooth.status === 'ready' ? '🟢 Ready (Active)' : '⚪ Ready')
						])
					]),
					E('tr', { 'class': 'tr' }, [
						E('td', { 'class': 'td', 'style': 'font-weight:bold;' }, _('Sinric Pro Cloud Connection')),
						E('td', { 'class': 'td' }, [
							E('span', { 'class': 'badge' }, status.cloud && status.cloud.status === 'connected' ? '🟢 Connected (WebSocket)' : '🟡 Connecting / Standby')
						])
					])
				])
			])
		]));

		// Actions Section
		var sActions = m.appendChild(E('div', { 'class': 'cbi-section' }, [
			E('h3', {}, _('Quick Hardware Actions')),
			E('div', { 'class': 'cbi-section-node', 'style': 'display:flex; gap:12px; flex-wrap:wrap; margin-top:10px;' }, [
				E('button', {
					'class': 'btn cbi-button cbi-button-action',
					'click': function(ev) {
						ui.showModal(_('Opening Zigbee Pairing Window'), [
							E('p', {}, _('Triggering 180-second pairing window with front LED breathing animation...')),
							E('div', { 'class': 'spinning' })
						]);
						fs.exec('/usr/sbin/hub_ctl', ['pair', '180']).then(function() {
							ui.addNotification(null, E('p', {}, _('Zigbee Pairing Window Open for 180s')));
							ui.hideModal();
						});
					}
				}, _('⚡ Pair Zigbee Devices (180s)')),

				E('button', {
					'class': 'btn cbi-button cbi-button-reset',
					'click': function(ev) {
						if (!confirm(_('Flash EM3581 chip with EmberZNet 6.7.8.0 (EZSP v8) firmware using em3581_btl_tool?'))) return;
						ui.showModal(_('Flashing EM3581 Coprocessor'), [
							E('p', {}, _('Streaming NCP_SPI_EM3581_678.ebl via native standalone C tool (em3581_btl_tool)... Do not turn off power!')),
							E('div', { 'class': 'spinning' })
						]);
						fs.exec('/usr/sbin/em3581_btl_tool', ['flash', '/root/ncp-fw/NCP_SPI_EM3581_678.ebl']).then(function(res) {
							ui.hideModal();
							ui.showModal(_('Flashing Complete'), [
								E('pre', { 'style': 'max-height:240px; overflow:auto;' }, res.stdout || res.stderr || _('Flash finished.')),
								E('div', { 'class': 'right' }, [
									E('button', { 'class': 'btn', 'click': ui.hideModal }, _('Close'))
								])
							]);
						});
					}
				}, _('🔧 Flash EM3581 Firmware (em3581_btl_tool)')),

				E('a', {
					'class': 'btn cbi-button cbi-button-apply',
					'href': '/',
					'target': '_blank'
				}, _('🚀 Open Standalone Dark Web GUI'))
			])
		]));

		// Sinric Credentials Form
		var sCreds = m.appendChild(E('div', { 'class': 'cbi-section' }, [
			E('h3', {}, _('Sinric Pro Cloud Credentials')),
			E('div', { 'class': 'cbi-section-node' }, [
				E('div', { 'class': 'cbi-value' }, [
					E('label', { 'class': 'cbi-value-title' }, _('App Key')),
					E('div', { 'class': 'cbi-value-field' }, [
						E('input', {
							'id': 'sinric_app_key',
							'type': 'text',
							'class': 'cbi-input-text',
							'value': (cfg.sinricpro && cfg.sinricpro.app_key) || ''
						})
					])
				]),
				E('div', { 'class': 'cbi-value' }, [
					E('label', { 'class': 'cbi-value-title' }, _('App Secret')),
					E('div', { 'class': 'cbi-value-field' }, [
						E('input', {
							'id': 'sinric_app_secret',
							'type': 'password',
							'class': 'cbi-input-text',
							'value': (cfg.sinricpro && cfg.sinricpro.app_secret) || ''
						})
					])
				]),
				E('div', { 'class': 'cbi-value' }, [
					E('label', { 'class': 'cbi-value-title' }),
					E('div', { 'class': 'cbi-value-field' }, [
						E('button', {
							'class': 'btn cbi-button cbi-button-save',
							'click': function() {
								var k = document.getElementById('sinric_app_key').value.trim();
								var s = document.getElementById('sinric_app_secret').value.trim();
								if (!k || !s) { ui.addNotification(null, E('p', {}, _('Key and Secret cannot be empty'))); return; }
								fs.exec('/usr/sbin/hub_ctl', ['save-credentials', k, s]).then(function() {
									ui.addNotification(null, E('p', {}, _('Credentials saved and bridge reconnected.')));
								});
							}
						}, _('Save Credentials'))
					])
				])
			])
		]));

		return m;
	},

	handleSaveApply: null,
	handleSave: null,
	handleReset: null
});

<script>
$(document).ready(function() {
    var cachedToken = '';
    var dashboardBaseUrl = {% if dieengs_url_host != '' %}'http://{{ dieengs_url_host|e }}:{{ dieengs_port|e }}/'{% else %}''{% endif %};

    function refreshStatus() {
        $.ajax({
            url: '/api/dieengs/service/status',
            type: 'GET',
            dataType: 'json'
        }).done(function(data) {
            var badge = $('#dieengs-status-badge');
            var detail = $('#dieengs-status-detail');
            if (data && data.status === 'running') {
                badge.removeClass('label-danger label-default').addClass('label-success').text('Running');
            } else {
                badge.removeClass('label-success label-default').addClass('label-danger').text('Stopped');
            }
            detail.text((data && data.detail) ? data.detail : '');
        }).fail(function(xhr) {
            $('#dieengs-status-badge').removeClass('label-success label-default').addClass('label-danger').text('Unavailable');
            $('#dieengs-status-detail').text('Status check failed (HTTP ' + (xhr.status || 'error') + ').');
        });
    }

    function refreshDiagnostics() {
        $.ajax({
            url: '/api/dieengs/service/diagnostics',
            type: 'GET',
            dataType: 'json'
        }).done(function(data) {
            var el = $('#dieengs-usb-diag');
            if (!data || data.status !== 'ok' || !data.diagnostics) {
                el.text('Diagnostics unavailable');
                return;
            }
            var diag = data.diagnostics;
            var devs = diag.usb_bt_devices || [];
            var warns = diag.warnings || [];
            if (warns.length > 0) {
                el.html('<span class="label label-warning">Check</span> ' + $('<div>').text(warns.join(' ')).html());
            } else if (devs.length > 0) {
                el.html('<span class="label label-success">Ready</span> ' + $('<div>').text(devs.join(' | ')).html());
            } else {
                el.text('Adapter ' + (diag.adapter || 'usb:0'));
            }
        });
    }

    function fetchToken(cb) {
        if (cachedToken) {
            cb(cachedToken);
            return;
        }
        $.ajax({
            url: '/api/dieengs/service/token',
            type: 'POST',
            dataType: 'json'
        }).done(function(res) {
            if (res && res.status === 'ok' && res.token) {
                cachedToken = res.token;
                cb(cachedToken);
            } else {
                $('#dieengs-token-msg').text('Could not read API key from dieengs.env.');
            }
        }).fail(function(xhr) {
            $('#dieengs-token-msg').text('Token lookup failed (HTTP ' + (xhr.status || 'error') + ').');
        });
    }

    function runAction(action) {
        $('#dieengs-actions button').prop('disabled', true);
        $.ajax({
            url: '/api/dieengs/service/' + action,
            type: 'POST',
            dataType: 'json'
        }).fail(function(xhr) {
            $('#dieengs-status-detail').text('Action "' + action + '" failed (HTTP ' + (xhr.status || 'error') + ').');
        }).always(function() {
            setTimeout(function() {
                refreshStatus();
                $('#dieengs-actions button').prop('disabled', false);
            }, 600);
        });
    }

    $('#btn-dieengs-open-auth').click(function() {
        if (!dashboardBaseUrl) return;
        fetchToken(function(tok) {
            window.open(dashboardBaseUrl + '#token=' + encodeURIComponent(tok), '_blank', 'noopener');
        });
    });

    $('#btn-dieengs-copy-token').click(function() {
        fetchToken(function(tok) {
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(tok).then(function() {
                    $('#dieengs-token-msg').text('API key copied.');
                }).catch(function() {
                    $('#dieengs-token-preview').val(tok).show();
                    $('#dieengs-token-msg').text('Select and copy the key.');
                });
            } else {
                $('#dieengs-token-preview').val(tok).show();
                $('#dieengs-token-msg').text('Select and copy the key.');
            }
        });
    });

    $('#btn-dieengs-rotate-token').click(function() {
        if (!window.confirm('Rotate DIEENGS_API_KEY? Active browser sessions and Apple Shortcuts using the old key will need the new key.')) {
            return;
        }
        $('#dieengs-token-msg').text('Rotating API key...');
        $.ajax({
            url: '/api/dieengs/service/rotateToken',
            type: 'POST',
            dataType: 'json'
        }).done(function(res) {
            if (res && res.status === 'ok' && res.token) {
                cachedToken = res.token;
                $('#dieengs-token-preview').val(res.token).show();
                $('#dieengs-token-msg').text('API key rotated and service reloaded.');
                refreshStatus();
            } else {
                $('#dieengs-token-msg').text('Key rotation failed.');
            }
        }).fail(function(xhr) {
            $('#dieengs-token-msg').text('Key rotation failed (HTTP ' + (xhr.status || 'error') + ').');
        });
    });

    $('#btn-dieengs-start').click(function() { runAction('start'); });
    $('#btn-dieengs-stop').click(function() { runAction('stop'); });
    $('#btn-dieengs-restart').click(function() { runAction('restart'); });

    var data_get_map = { 'frm_dieengs_general': '/api/dieengs/settings/get' };
    mapDataToFormUI(data_get_map).done(function() {
        formatTokenizersUI();
        $('.selectpicker').selectpicker('refresh');
    });

    $('#btn-dieengs-save').click(function() {
        var btn = $(this);
        var msg = $('#dieengs-save-status');
        btn.prop('disabled', true);
        $('#btn-dieengs-save-progress').addClass('fa fa-spinner fa-pulse');
        msg.text('Saving settings...');
        saveFormToEndpoint('/api/dieengs/settings/set', 'frm_dieengs_general', function() {
            msg.text('Applying configuration and restarting service...');
            $.ajax({
                url: '/api/dieengs/service/reconfigure',
                type: 'POST',
                dataType: 'json'
            }).done(function(res) {
                if (res && res.status === 'ok') {
                    msg.text('Settings applied. Reloading status...');
                    setTimeout(function() {
                        window.location.reload();
                    }, 800);
                } else {
                    msg.text('Apply failed: ' + ((res && res.response) ? res.response : 'unknown error'));
                }
            }).fail(function(xhr) {
                msg.text('Apply request failed (HTTP ' + (xhr.status || 'error') + ').');
            }).always(function() {
                btn.prop('disabled', false);
                $('#btn-dieengs-save-progress').removeClass('fa fa-spinner fa-pulse');
                refreshStatus();
            });
        }, true, function() {
            msg.text('Fix the highlighted fields above and try again.');
            btn.prop('disabled', false);
            $('#btn-dieengs-save-progress').removeClass('fa fa-spinner fa-pulse');
        });
    });

    refreshStatus();
    refreshDiagnostics();
});
</script>

<div class="content-box" style="padding: 16px; margin-bottom: 16px;">
    <h2>DieEngs BLE Bridge</h2>
    <p>Local two-way Bluetooth LE to HTTP and MQTT bridge over FreeBSD libusb.</p>

    <table class="table table-striped table-condensed" style="max-width: 740px;">
        <tbody>
            <tr>
                <td style="width: 180px;"><strong>Status</strong></td>
                <td>
                    <span id="dieengs-status-badge" class="label label-default">Checking...</span>
                    <span id="dieengs-status-detail" style="margin-left: 8px; color: #666;"></span>
                </td>
            </tr>
            <tr>
                <td><strong>USB Adapter</strong></td>
                <td>
                    <code>{{ dieengs_adapter|e }}</code>
                    <span id="dieengs-usb-diag" style="margin-left: 8px; color: #666;">Checking...</span>
                </td>
            </tr>
            <tr>
                <td><strong>Dashboard</strong></td>
                <td>
                    {% if dieengs_url_host != '' %}
                        <a href="http://{{ dieengs_url_host|e }}:{{ dieengs_port|e }}/" target="_blank" rel="noopener">
                            http://{{ dieengs_url_host|e }}:{{ dieengs_port|e }}/
                        </a>
                    {% else %}
                        <code>http://&lt;LAN_IP&gt;:{{ dieengs_port|e }}/</code>
                    {% endif %}
                </td>
            </tr>
            <tr>
                <td><strong>API Key</strong></td>
                <td>
                    <button id="btn-dieengs-copy-token" type="button" class="btn btn-xs btn-default">
                        <i class="fa fa-copy"></i> Copy Key
                    </button>
                    <button id="btn-dieengs-rotate-token" type="button" class="btn btn-xs btn-default" style="margin-left: 4px;">
                        <i class="fa fa-key"></i> Rotate Key
                    </button>
                    <input id="dieengs-token-preview" type="text" readonly class="form-control input-sm" style="display:none; max-width: 360px; margin-top: 6px; font-family: monospace;">
                    <span id="dieengs-token-msg" style="margin-left: 8px; color: #666;"></span>
                </td>
            </tr>
            <tr>
                <td><strong>Config &amp; Logs</strong></td>
                <td>
                    <code>/usr/local/etc/dieengs/dieengs.env</code> · <code>/var/log/dieengs.log</code> (rotated via newsyslog)
                </td>
            </tr>
        </tbody>
    </table>

    <div id="dieengs-actions" style="margin-top: 12px;">
        {% if dieengs_url_host != '' %}
        <button id="btn-dieengs-open-auth" type="button" class="btn btn-primary">
            <i class="fa fa-external-link"></i> Open Dashboard (Signed In)
        </button>
        {% endif %}
        <button id="btn-dieengs-start" type="button" class="btn btn-default">
            <i class="fa fa-play"></i> Start
        </button>
        <button id="btn-dieengs-restart" type="button" class="btn btn-default">
            <i class="fa fa-refresh"></i> Restart
        </button>
        <button id="btn-dieengs-stop" type="button" class="btn btn-default">
            <i class="fa fa-stop"></i> Stop
        </button>
    </div>
</div>

<div class="content-box" style="padding: 16px;">
    <h3>Settings</h3>
    <p>Saved in OPNsense <code>config.xml</code> (included in OPNsense backups). <code>DIEENGS_API_KEY</code> stays in <code>dieengs.env</code>.</p>
    {{ partial("layout_partials/base_form", ['fields': generalForm, 'id': 'frm_dieengs_general']) }}
    <div style="margin-top: 12px;">
        <button id="btn-dieengs-save" type="button" class="btn btn-primary">
            <i id="btn-dieengs-save-progress"></i> Save &amp; Apply
        </button>
        <span id="dieengs-save-status" style="margin-left: 10px; color: #666;"></span>
    </div>
</div>

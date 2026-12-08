<script>
$(document).ready(function() {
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
});
</script>

<div class="content-box" style="padding: 16px; margin-bottom: 16px;">
    <h2>DieEngs BLE Bridge</h2>
    <p>Two-way Bluetooth LE to HTTP and MQTT bridge running natively on OPNsense via Bumble and libusb.</p>

    <table class="table table-striped table-condensed" style="max-width: 680px;">
        <tbody>
            <tr>
                <td style="width: 180px;"><strong>Service Status</strong></td>
                <td>
                    <span id="dieengs-status-badge" class="label label-default">Checking...</span>
                    <span id="dieengs-status-detail" style="margin-left: 8px; color: #666;"></span>
                </td>
            </tr>
            <tr>
                <td><strong>BLE Transport</strong></td>
                <td><code>{{ dieengs_adapter|e }}</code> (Bumble over FreeBSD libusb)</td>
            </tr>
            <tr>
                <td><strong>Dashboard URL</strong></td>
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
                <td><strong>Config &amp; Logs</strong></td>
                <td>
                    <code>/usr/local/etc/dieengs/dieengs.env</code> · <code>/var/log/dieengs.log</code>
                </td>
            </tr>
        </tbody>
    </table>

    <div id="dieengs-actions" style="margin-top: 12px;">
        {% if dieengs_url_host != '' %}
        <a class="btn btn-primary" href="http://{{ dieengs_url_host|e }}:{{ dieengs_port|e }}/" target="_blank" rel="noopener">
            <i class="fa fa-external-link"></i> Open DieEngs Dashboard
        </a>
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
    <h3>Bridge Settings</h3>
    <p>Settings are stored in OPNsense <code>config.xml</code> (included in OPNsense backups). Your <code>DIEENGS_API_KEY</code> stays in <code>/usr/local/etc/dieengs/dieengs.env</code> and is preserved on apply.</p>
    {{ partial("layout_partials/base_form", ['fields': generalForm, 'id': 'frm_dieengs_general']) }}
    <div style="margin-top: 12px;">
        <button id="btn-dieengs-save" type="button" class="btn btn-primary">
            <i id="btn-dieengs-save-progress"></i> Save &amp; Apply
        </button>
        <span id="dieengs-save-status" style="margin-left: 10px; color: #666;"></span>
    </div>
</div>

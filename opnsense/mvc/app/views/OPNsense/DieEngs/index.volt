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

    refreshStatus();
});
</script>

<div class="content-box" style="padding: 16px;">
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

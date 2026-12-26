<?php

namespace OPNsense\DieEngs\Api;

use OPNsense\Base\ApiControllerBase;
use OPNsense\Core\Backend;

class ServiceController extends ApiControllerBase
{
    public function statusAction()
    {
        $backend = new Backend();
        $raw = trim((string)$backend->configdRun('dieengs status'));
        $running = (stripos($raw, 'is running') !== false);
        return [
            'status' => $running ? 'running' : 'stopped',
            'detail' => $raw,
        ];
    }

    public function startAction()
    {
        if ($this->request->isPost()) {
            $backend = new Backend();
            $out = trim((string)$backend->configdRun('dieengs start'));
            return ['response' => $out ?: 'ok'];
        }
        return ['status' => 'failed'];
    }

    public function stopAction()
    {
        if ($this->request->isPost()) {
            $backend = new Backend();
            $out = trim((string)$backend->configdRun('dieengs stop'));
            return ['response' => $out ?: 'ok'];
        }
        return ['status' => 'failed'];
    }

    public function restartAction()
    {
        if ($this->request->isPost()) {
            $backend = new Backend();
            $out = trim((string)$backend->configdRun('dieengs restart'));
            return ['response' => $out ?: 'ok'];
        }
        return ['status' => 'failed'];
    }

    public function reconfigureAction()
    {
        if ($this->request->isPost()) {
            $backend = new Backend();
            $out = trim((string)$backend->configdRun('dieengs reconfigure'));
            return ['status' => ($out === 'OK' ? 'ok' : 'failed'), 'response' => $out];
        }
        return ['status' => 'failed'];
    }

    public function tokenAction()
    {
        if ($this->request->isPost()) {
            $backend = new Backend();
            $tok = trim((string)$backend->configdRun('dieengs token'));
            if ($tok !== '') {
                return ['status' => 'ok', 'token' => $tok];
            }
        }
        return ['status' => 'failed'];
    }

    public function rotateTokenAction()
    {
        if ($this->request->isPost()) {
            $backend = new Backend();
            $tok = trim((string)$backend->configdRun('dieengs rotate_token'));
            if ($tok !== '') {
                return ['status' => 'ok', 'token' => $tok];
            }
        }
        return ['status' => 'failed'];
    }

    public function diagnosticsAction()
    {
        $backend = new Backend();
        $raw = trim((string)$backend->configdRun('dieengs diagnostics'));
        $decoded = json_decode($raw, true);
        if (is_array($decoded)) {
            return ['status' => 'ok', 'diagnostics' => $decoded];
        }
        return ['status' => 'failed', 'diagnostics' => []];
    }
}

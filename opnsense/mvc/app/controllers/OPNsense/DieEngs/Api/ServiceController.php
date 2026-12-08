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
}

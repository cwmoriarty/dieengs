<?php

namespace OPNsense\DieEngs;

class IndexController extends \OPNsense\Base\IndexController
{
    public function indexAction()
    {
        $host = '';
        $port = '8000';
        $adapter = 'usb:0';
        $envFile = '/usr/local/etc/dieengs/dieengs.env';
        if (is_readable($envFile)) {
            $lines = @file($envFile, FILE_IGNORE_NEW_LINES | FILE_SKIP_EMPTY_LINES);
            if (is_array($lines)) {
                foreach ($lines as $line) {
                    $trimmed = trim($line);
                    if ($trimmed === '' || $trimmed[0] === '#' || strpos($trimmed, '=') === false) {
                        continue;
                    }
                    list($key, $val) = explode('=', $trimmed, 2);
                    $key = trim($key);
                    $val = trim($val, " \t\"'");
                    if ($key === 'DIEENGS_HOST') {
                        $host = $val;
                    } elseif ($key === 'DIEENGS_PORT') {
                        $port = $val;
                    } elseif ($key === 'DIEENGS_BLE_ADAPTER') {
                        $adapter = $val;
                    }
                }
            }
        }
        $this->view->dieengs_host = $host;
        $this->view->dieengs_port = $port;
        $this->view->dieengs_adapter = $adapter;
        $this->view->pick('OPNsense/DieEngs/index');
    }
}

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
                        if (filter_var($val, FILTER_VALIDATE_IP) !== false || preg_match('/^[A-Za-z0-9.-]{1,253}$/', $val) === 1) {
                            $host = $val;
                        }
                    } elseif ($key === 'DIEENGS_PORT') {
                        if (ctype_digit($val) && (int)$val >= 1 && (int)$val <= 65535) {
                            $port = $val;
                        }
                    } elseif ($key === 'DIEENGS_BLE_ADAPTER') {
                        if (preg_match('/^[A-Za-z0-9:._-]{1,64}$/', $val) === 1) {
                            $adapter = $val;
                        }
                    }
                }
            }
        }
        $urlHost = $host;
        if ($host !== '' && strpos($host, ':') !== false && $host[0] !== '[') {
            $urlHost = '[' . $host . ']';
        }
        $this->view->dieengs_host = $host;
        $this->view->dieengs_url_host = $urlHost;
        $this->view->dieengs_port = $port;
        $this->view->dieengs_adapter = $adapter;
        $this->view->generalForm = $this->getForm('general');
        $this->view->pick('OPNsense/DieEngs/index');
    }
}

<?php

function dieengs_services()
{
    $services = [];
    if (file_exists('/usr/local/etc/rc.d/dieengs')) {
        $services[] = [
            'description' => gettext('DieEngs BLE Bridge'),
            'configd' => [
                'restart' => ['dieengs restart'],
                'start' => ['dieengs start'],
                'stop' => ['dieengs stop'],
            ],
            'name' => 'dieengs',
            'pidfile' => '/var/run/dieengs.pid',
        ];
    }
    return $services;
}

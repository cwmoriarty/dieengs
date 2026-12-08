<?php

namespace OPNsense\DieEngs\Api;

use OPNsense\Base\ApiMutableModelControllerBase;

class SettingsController extends ApiMutableModelControllerBase
{
    protected static $internalModelName = 'dieengs';
    protected static $internalModelClass = '\OPNsense\DieEngs\DieEngs';
}

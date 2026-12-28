<?php
declare(strict_types=1);

if (PHP_SAPI !== 'cli') {
    exit(1);
}
$_GET['site'] = 'default';
$ignoreAuth = true;
$sessionAllowWrite = true;
require '/var/www/localhost/htdocs/openemr/interface/globals.php';

use OpenEMR\Common\Database\QueryUtils;
use OpenEMR\Common\Session\SessionWrapperFactory;
use OpenEMR\Services\PatientService;

$admin = QueryUtils::querySingleRow('SELECT id FROM users WHERE username = ?', ['admin']);
SessionWrapperFactory::getInstance()->getActiveSession()->set('authUserID', $admin['id']);
$patients = new PatientService();
for ($index = 0; $index < 125; $index++) {
    $identifier = "azure-openemr-pagination-$index";
    if (QueryUtils::querySingleRow('SELECT pid FROM patient_data WHERE pubpid = ?', [$identifier])) {
        continue;
    }
    $result = $patients->insert([
        'fname' => 'Synthetic', 'lname' => "PaginationTest$index", 'DOB' => '2000-01-01', 'sex' => 'Unknown',
        'pubpid' => $identifier,
    ]);
    if (!$result->isValid() || !$result->hasData()) {
        fwrite(STDERR, "Could not seed synthetic patient $index\n");
        exit(1);
    }
}

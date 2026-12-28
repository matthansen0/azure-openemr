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

$name = 'Azure AHDS connector';
$otherKeySource = 'https://example.invalid/jwks';
if (getenv('TEST_REGISTRATION') === 'mismatch') {
    QueryUtils::sqlStatementThrowException(
        'UPDATE oauth_clients SET jwks_uri = ?, is_enabled = 0 WHERE client_name = ?',
        [$otherKeySource, $name]
    );
} else {
    $rows = QueryUtils::fetchRecords('SELECT jwks_uri, is_enabled FROM oauth_clients WHERE client_name = ?', [$name]);
    $enabled = array_values(array_filter($rows, fn(array $row): bool => (int) $row['is_enabled'] === 1));
    $mismatched = array_values(array_filter($rows, fn(array $row): bool => $row['jwks_uri'] === $otherKeySource));
    if (count($enabled) !== 1 || !empty($enabled[0]['jwks_uri'])
        || count($mismatched) !== 1 || (int) $mismatched[0]['is_enabled'] !== 0) {
        fwrite(STDERR, "Bootstrap must not enable a registration with an unexpected alternate key source\n");
        exit(1);
    }
}

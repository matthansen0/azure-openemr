<?php
declare(strict_types=1);

if (PHP_SAPI !== 'cli') {
    exit(1);
}
$_GET['site'] = 'default';
$ignoreAuth = true;
$sessionAllowWrite = true;
require '/var/www/localhost/htdocs/openemr/interface/globals.php';
require_once '/var/www/localhost/htdocs/openemr/library/forms.inc.php';

use OpenEMR\Common\Auth\OpenIDConnect\Repositories\ClientRepository;
use OpenEMR\Common\Database\QueryUtils;
use OpenEMR\Common\Session\SessionWrapperFactory;
use OpenEMR\Services\EncounterService;
use OpenEMR\Services\PatientService;
use OpenEMR\Services\UserService;

$admin = QueryUtils::querySingleRow("SELECT id FROM users WHERE username = ?", ['admin']);
$session = SessionWrapperFactory::getInstance()->getActiveSession();
$session->set('authUserID', $admin['id']);
$session->set('authUser', 'admin');
$session->set('authProvider', 'Default');
$action = $argv[1] ?? '';

if ($action === 'configure') {
    $base = $argv[2] ?? '';
    if (!filter_var($base, FILTER_VALIDATE_URL) || !str_starts_with($base, 'https://')) {
        throw new RuntimeException('An HTTPS source URL is required');
    }
    foreach (['rest_fhir_api' => '1', 'rest_system_scopes_api' => '1', 'site_addr_oath' => $base, 'oauth_app_manual_approval' => '1'] as $name => $value) {
        QueryUtils::sqlStatementThrowException('DELETE FROM globals WHERE gl_name = ?', [$name]);
        QueryUtils::sqlStatementThrowException('INSERT INTO globals (gl_name, gl_index, gl_value) VALUES (?, 0, ?)', [$name, $value]);
    }
    $repo = new ClientRepository();
    $users = new UserService();
    $users->getSystemUser();
    if (empty($users->getSystemUser()['uuid'])) {
        throw new RuntimeException('OpenEMR API system user is missing');
    }
    $existing = QueryUtils::querySingleRow('SELECT client_id FROM oauth_clients WHERE client_name = ?', ['Azure AHDS connector']);
    $clientId = $existing['client_id'] ?? $repo->generateClientId();
    $scopes = 'api:fhir';
    foreach (['Organization', 'Practitioner', 'Location', 'Patient', 'Encounter', 'Observation'] as $type) {
        $scopes .= " system/$type.rs";
    }
    if (!$existing) {
        $ok = $repo->insertNewClient($clientId, [
            'client_role' => 'user', 'client_name' => 'Azure AHDS connector',
            'client_secret' => $repo->generateClientSecret(),
            'registration_access_token' => $repo->generateRegistrationAccessToken(),
            'registration_client_uri_path' => $repo->generateRegistrationClientUriPath(),
            'contacts' => '', 'redirect_uris' => [$base],
            'grant_types' => 'client_credentials', 'scope' => $scopes,
            'jwks' => file_get_contents('/integration/jwks.json'),
        ], 'default');
        if (!$ok) {
            throw new RuntimeException('Client registration failed');
        }
    }
    $client = $repo->getClientEntity($clientId);
    if (!$client) {
        throw new RuntimeException('Client not found after registration');
    }
    $repo->saveIsEnabled($client, true);
    echo json_encode(['client_id' => $clientId], JSON_THROW_ON_ERROR);
} elseif ($action === 'seed' || $action === 'update') {
    $patients = new PatientService();
    $encounters = new EncounterService();
    $fixture = QueryUtils::querySingleRow('SELECT pid FROM patient_data WHERE pubpid = ?', ['azure-openemr-synthetic']);
    if ($action === 'seed' && !$fixture) {
        $result = $patients->insert([
            'fname' => 'John', 'lname' => 'Doe', 'DOB' => '1980-01-01', 'sex' => 'Male',
            'pubpid' => 'azure-openemr-synthetic',
        ]);
        if (!$result->isValid() || !$result->hasData()) {
            throw new RuntimeException('Synthetic patient creation failed');
        }
    }
    $row = QueryUtils::querySingleRow('SELECT pid, uuid FROM patient_data WHERE pubpid = ?', ['azure-openemr-synthetic']);
    if (!$row) {
        throw new RuntimeException('Synthetic patient not found');
    }
    $uuid = OpenEMR\Common\Uuid\UuidRegistry::uuidToString($row['uuid']);
    $encounter = QueryUtils::querySingleRow('SELECT encounter FROM form_encounter WHERE pid = ? ORDER BY encounter LIMIT 1', [$row['pid']]);
    if (!$encounter && $action === 'seed') {
        $result = $encounters->insertEncounter($uuid, [
            'date' => date('Y-m-d H:i:s'), 'reason' => 'Synthetic integration test - not a real patient',
            'facility' => 'Your Clinic Name Here', 'facility_id' => 3, 'billing_facility' => 3,
            'provider_id' => $admin['id'], 'class_code' => 'AMB', 'pc_catid' => 5,
            'user' => 'admin', 'group' => 'Default',
        ], '1');
        if (!$result->isValid() || !$result->hasData()) {
            throw new RuntimeException('Synthetic encounter creation failed');
        }
        $encounter = $result->getFirstDataResult();
    }
    if (!$encounter) {
        throw new RuntimeException('Synthetic encounter not found');
    }
    $vital = QueryUtils::querySingleRow(
        "SELECT fv.id, f.encounter FROM form_vitals fv JOIN forms f ON f.form_id = fv.id AND f.formdir = 'vitals' WHERE fv.pid = ? ORDER BY fv.id LIMIT 1",
        [$row['pid']]
    );
    if (!$vital && $action === 'seed') {
        $created = $encounters->insertVital($row['pid'], $encounter['encounter'], [
            'date' => date('Y-m-d H:i:s'), 'pulse' => 72, 'activity' => 1,
            'user' => 'admin', 'groupname' => 'Default',
        ]);
        $vital = ['id' => $created[0], 'encounter' => $encounter['encounter']];
    }
    if ($vital) {
        $family = $action === 'update' ? 'Doe-Updated' : 'Doe';
        $pulse = $action === 'update' ? 80 : 72;
        $result = $patients->update($uuid, ['fname' => 'John', 'lname' => $family, 'DOB' => '1980-01-01', 'sex' => 'Male']);
        if (!$result->isValid()) {
            throw new RuntimeException('Synthetic patient update failed');
        }
        if (!$encounters->updateVital($row['pid'], $vital['encounter'], $vital['id'], ['pulse' => $pulse, 'authorized' => '1'])) {
            throw new RuntimeException('Synthetic observation update failed');
        }
    } else {
        throw new RuntimeException('Synthetic vital not found');
    }
    echo json_encode(['patient_id' => $uuid], JSON_THROW_ON_ERROR);
} else {
    throw new RuntimeException('Unknown integration action');
}

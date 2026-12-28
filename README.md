# OpenEMR on Azure - vNext POC

Deploy OpenEMR 8.6.0, MariaDB 11.8, Azure Health Data Services (AHDS) FHIR R4,
and an authenticated, one-way synchronization connector in one command.
**Synthetic data only. This is not a production-ready or compliance-certified clinical system.**

## Review of [vNext #11](https://github.com/matthansen0/azure-openemr/issues/11)

The original goal remains appropriate: unattended deployment, source API authentication,
managed-identity access to AHDS, scheduled synchronization, and a real Patient + Observation test.
The old deployment did not implement the integration and had embedded passwords, outdated
Docker installation instructions, no tests, unbounded readiness checks, a retired Basic public IP,
and deployment-time downloads hardcoded to `main`.

| Original proposal | Updated implementation / recommendation |
| --- | --- |
| OpenEMR 7.0.2 | Pin the current stable 8.6.0 image by digest; use MariaDB 11.8. No in-place migration of existing databases is attempted. |
| Deploy button, azd, or script | Bicep + PowerShell 7 + Azure CLI. Package the current working tree, including uncommitted changes. No GitHub push, public artifact storage or branch URL is required. |
| Function or microservice | Small non-root Python container beside OpenEMR on an Ubuntu 24.04 VM. Keeps the POC simple and EMR storage persistent. Managed compute can follow once storage, upgrades and recovery are designed. |
| Shared secret or admin token to OpenEMR | Approved confidential client with RS384 `private_key_jwt` client assertions and read-only system scopes. No password grant, admin bearer token, or interactive consent loop. |
| Service principal to AHDS | VM system-assigned managed identity, scoped FHIR Data Contributor role. No Entra app registration or cloud client secret. |
| Every change within one minute | Start a full scan every 60 seconds; actual latency includes scan duration, retries and service availability. Full scans avoid assuming all OpenEMR resources support reliable `_lastUpdated` filtering or return a next-page link for a limited search. |
| Patient + Observation | Also copy Organization, Practitioner, Location and Encounter to retain common references. Preserve source ids, normalize source absolute references, idempotent PUT, content-hash checkpoints after successful writes. |
| Deployment succeeds when resources exist | Default deployment waits for authenticated API checks and verifies synthetic creation **and updates** via the scheduled connector, not a forced sync. |
| Minimal user input | Detect the active subscription and client IPv4; choose names and eastus2 by default; generate credentials on the VM. Location, VM size and access CIDR are overridable. |
| Repeated testing | Isolated tagged resource group per environment, repeatable local-source deployment, explicit ownership-checked purge with `-WhatIf`. |

This replaces the recommended deployment path. The historical [all-in-one](all-in-one/)
artifacts are retained for reference only: **do not deploy them**, especially with their known
default credentials. The old deploy button is intentionally removed.

## Architecture

```mermaid
flowchart LR
    operator["Test client"] -->|"HTTPS from allowed CIDR"| emr
    cli["PowerShell + Azure CLI"] -->|"Bicep + VM Run Command"| vm
    subgraph vm["Ubuntu VM · Docker Compose"]
        emr["OpenEMR"]
        db[("MariaDB")]
        sync["Connector · 60-second poll"]
        checkpoint[("SQLite checkpoints")]
        emr --> db
        sync -->|"Signed OAuth assertion + FHIR reads over HTTPS"| emr
        sync --> checkpoint
    end
    sync -->|"VM managed identity + FHIR PUT"| fhir["AHDS FHIR R4"]
    fhir -->|"Audit logs and metrics"| logs["Log Analytics"]
```

## Prerequisites

- PowerShell 7, Azure CLI with Bicep, `ssh-keygen`, and `tar`.
- `az login`; select the intended subscription with `az account set --subscription <id>`.
- Permission to create resources/register providers and assign roles (Owner or equivalent).
- Regional AHDS availability and VM quota for two Dsv5 vCPUs. Provider registration can take minutes.
- Optional: reopen in the [dev container](.devcontainer/devcontainer.json), which supplies
  PowerShell, Azure CLI and an isolated nested Docker engine. Sign in to Azure inside it.

## Deploy the checked-out branch

```powershell
pwsh -File scripts/Deploy.ps1
# Or use an explicit reusable name and region:
pwsh -File scripts/Deploy.ps1 -EnvironmentName emrdev01 -Location eastus2
```

Resources incur ongoing Azure charges until purged (VM/disk/public IP, AHDS and Log Analytics).
The script registers providers, validates Bicep server-side, provisions the stack, sends a
local-source package through Azure Run Command, and runs [live verification](scripts/Test-Live.ps1).
Allow roughly 15-30 minutes, depending on provider registration, image pulls and AHDS provisioning.
No inbound SSH or HTTP is opened. HTTPS is permitted only from the detected caller IPv4 `/32`
(override with `-AllowedClientCidr`). If that IP changes, redeploy with the same environment name.

State with non-secret endpoints, package SHA-256, verification flag and verification time is saved in
ignored `runtime/<environment>.json`. Live-test output is retained in `runtime/rg-<environment>-verification.log`.
Secrets and connector state live on the VM under `/opt/azure-openemr/runtime`; no passwords
are placed in Bicep parameters, deployment outputs or the repository. The SSH key generated locally
is ignored; it is not used to expose remote SSH. Management is via Azure Run Command.

After validation and before applying infrastructure changes, the script marks the environment
unverified. Only a successful live test marks it verified again. A failed redeployment may leave
previous test logs on disk; the state file is the current verdict. Redeploying briefly restarts
OpenEMR and the connector to load the new files without deleting their persistent data.
Inspect `/var/log/azure-openemr-bootstrap.log` through Run Command. `-SkipE2E` is for diagnosis
only and leaves the state unverified. If a region has a quota or availability failure, purge the
failed environment and use a **new** environment name with another `-Location` / `-VmSize`.
The script never silently chooses another subscription or changes regions on an existing group.

### Access and operations

The printed OpenEMR URL uses a generated, 90-day self-signed certificate. The connector explicitly
trusts it and performs hostname verification; it does not disable TLS validation. For browser use,
retrieve and trust the certificate on an isolated test client, or replace it with a publicly trusted
certificate before broader use. Certificate renewal is not automated in this POC.

The administrator is `admin`; the generated password is the `OPENEMR_PASSWORD` entry in the VM's
root-protected runtime environment file. Retrieve it only through a private, authorized management
session; do not paste it into issues, CI logs or chat. Any principal with VM Run Command access can
read VM secrets and must be treated as an administrator.

Run inside `/opt/azure-openemr` on the VM:

```bash
export HTTPS_BIND=0.0.0.0
docker compose --env-file runtime/.env ps
docker compose --env-file runtime/.env logs --tail 50 connector
```

The connector emits PHI-free JSON events: `sync_complete` with scanned/written counts and duration,
`retry` with status, and explicit `sync_failed` events. Docker rotates logs. The health check becomes
unhealthy if there has been no complete successful cycle for three minutes. AHDS audit logs and
metrics are sent to the deployed 30-day Log Analytics workspace; treat those logs as sensitive.
OpenEMR retains its native application audit trail.
Bootstrap reuses an OpenEMR client only when its public keys, grant and read-only scope match
the deployment; a matching display name alone is insufficient. If the authenticated source
check fails, bootstrap disables the matching connector registration and stops.

### Repeat live verification

```powershell
pwsh -File scripts/Test-Live.ps1 -ResourceGroup rg-emrdev01 -VmName emrdev01-vm
```

The test seeds synthetic John Doe and a pulse observation through OpenEMR's local application
services. It verifies they appear in AHDS through scheduled FHIR-API polling, then modifies
the name and pulse and verifies those updates. It never writes the expected clinical resources
directly into AHDS. The fixture is synthetic and clearly marked. A failed verification returns an error.

### Purge everything created by an environment

```powershell
pwsh -File scripts/Purge.ps1 -EnvironmentName emrdev01 -WhatIf
pwsh -File scripts/Purge.ps1 -EnvironmentName emrdev01
# Noninteractive, explicitly authorized teardown:
.\scripts\Purge.ps1 -EnvironmentName emrdev01 -Confirm:$false
```

Purge checks the exact group name and ownership/environment/purpose tags, deletes the resource group,
waits, and verifies its absence. This removes the VM, disks, network, FHIR workspace/service, role
assignments and Log Analytics resource. No Key Vault, external application registrations, or backup
vault are created. Azure service retention policies may retain deleted service/log data after resource
deletion; this command is resource teardown, not a certified data-erasure process.
Local ignored state and keys are retained; remove the specific environment's files separately if desired.

## Local development and tests

Docker with Linux containers and the Compose plugin is required. This creates a separate local Compose project and
binds OpenEMR only to loopback HTTPS.

```powershell
pwsh -File scripts/Start-Local.ps1
# On machines requiring Microsoft's Python package proxy:
pwsh -File scripts/Start-Local.ps1 -PackageIndex https://packagefeedproxy.microsoft.io/pypi/simple
docker run --rm --entrypoint python azure-openemr-connector:local -m unittest -v
pwsh -File scripts/Test-Scripts.ps1
az bicep build --file infra/main.bicep
```

Local startup verifies all six FHIR searches using a real OpenEMR OAuth client. The internal OAuth
issuer is `https://openemr`; the browser UI is `https://localhost`. AHDS writes intentionally require
the deployed VM identity, not a fallback to a developer's personal Azure credentials.
Rerunning local startup recreates the OpenEMR container to pick up the current bootstrap helper
without deleting database or site volumes.
On Linux (including the dev container), local configuration stays owned by your user and the runtime
directory is made private (`0700`) before any secrets are written. The source check runs with your
UID and GID so it can read the private signing key. On Windows, keep the checkout in a directory
accessible only to your Windows account and administrators. Use the forwarded HTTPS port shown in
VS Code when running in the dev container.

```powershell
docker compose --env-file runtime/.env down
# Destructive LOCAL database/site cleanup only:
docker compose --env-file runtime/.env down --volumes
```

[CI](.github/workflows/validate.yml) compiles Bicep, runs connector and deployment-script tests,
checks shell/PHP/PowerShell syntax, and checks Linux startup, authenticated FHIR search with
125 synthetic patients, and rejection of a mismatched OAuth registration against OpenEMR.
Live Azure tests are explicit and billable, not run on forks.

If a workstation closes TLS connections before certificate validation, check its outbound network
policy as well as the Azure allowlist. Do not disable connector TLS verification or open HTTPS to
the entire internet to work around a client-side restriction. An independent test client must have
its own explicitly allowed IP and trust the deployment certificate.

## Boundaries and next steps

- One-way, small-dataset POC: not CDC, exactly-once delivery, bidirectional sync or a hard one-minute SLA.
  OpenEMR can omit `next` when a search is limited, so the connector does not request a page size.
  A single large response can exceed the memory or time budget; use scalable export or validated
  pagination before increasing dataset size.
- No delete propagation; source deletion must not silently erase the longitudinal AHDS record.
- Not every source reference/resource type is covered. No terminology conversion, patient matching,
  multi-source collision prevention or clinical reconciliation. Use a dedicated FHIR service per source.
- Local checkpoints store only resource keys and hashes. If AHDS data is independently deleted/changed,
  stop the connector and reset its checkpoint database to replay the source.
- A persistent malformed resource stops the cycle and leaves health unhealthy; no silent skip or
  success-shaped dead-letter behavior. Operator remediation is required.
- A single VM is not HA. Before production: trusted renewable certificates, private endpoints,
  private management, externalized secrets, tested backups/restores, patch/upgrade procedures,
  capacity and performance tests, central connector telemetry/alerts, granular authorization,
  data retention/consent policies and an independent clinical/compliance review.
- A dev container improves contributor reproducibility; `azd` adds little to this VM-only deployment
  today. Add it later if the solution grows into multiple managed application services.

## Upstream references

- [OpenEMR 8.6.0 release](https://github.com/openemr/openemr/releases/tag/v8_6_0)
- [OpenEMR authentication](https://github.com/openemr/openemr/blob/v8_6_0/Documentation/api/AUTHENTICATION.md)
- [OpenEMR FHIR API](https://github.com/openemr/openemr/blob/v8_6_0/Documentation/api/FHIR_API.md)
- [AHDS FHIR documentation](https://learn.microsoft.com/azure/healthcare-apis/fhir/)

Contributions and issues welcome. See [LICENSE](LICENSE).

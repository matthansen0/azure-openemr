import argparse
import base64
import copy
import hashlib
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit

import jwt
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


LOG = logging.getLogger("connector")
RESOURCE_TYPES = ("Organization", "Practitioner", "Location", "Patient", "Encounter", "Observation")
SCOPES = "api:fhir " + " ".join(f"system/{name}.rs" for name in RESOURCE_TYPES)
ID = re.compile(r"^[A-Za-z0-9.-]{1,64}$")


class IntegrationError(RuntimeError):
    pass


def event(name, **fields):
    LOG.info(json.dumps({"event": name, **fields}, sort_keys=True))


def https_url(value):
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise IntegrationError("A plain HTTPS base URL without credentials is required")
    return value.rstrip("/")


class Http:
    def __init__(self, verify=True, sleep=time.sleep):
        self.session = requests.Session()
        self.verify = verify
        self.sleep = sleep

    def request(self, method, url, data_factory=None, **kwargs):
        for attempt in range(5):
            if data_factory is not None:
                kwargs["data"] = data_factory()
            try:
                response = self.session.request(
                    method, url, timeout=(10, 90), verify=self.verify,
                    allow_redirects=False, **kwargs
                )
            except (requests.ConnectionError, requests.Timeout):
                if attempt == 4:
                    raise IntegrationError("HTTP connection failed after retries") from None
                event("retry", reason="connection", attempt=attempt + 1)
                self.sleep(2 ** attempt)
                continue
            if response.status_code in (408, 429, 500, 502, 503, 504) and attempt < 4:
                delay = response.headers.get("Retry-After", "")
                delay = min(int(delay), 120) if delay.isdigit() else 2 ** attempt
                event("retry", status=response.status_code, attempt=attempt + 1)
                response.close()
                self.sleep(delay)
                continue
            if not 200 <= response.status_code < 300:
                # Response bodies, URLs and exception strings may contain PHI or tokens.
                raise IntegrationError(f"HTTP {response.status_code} during {method}")
            try:
                return response.json()
            except ValueError:
                raise IntegrationError("Expected a JSON response") from None
        raise IntegrationError("HTTP retry limit exceeded")


class Source:
    def __init__(self, config=Path("/config")):
        self.base = https_url(os.environ["SOURCE_URL"])
        self.fhir = self.base + "/apis/default/fhir"
        self.token_url = self.base + "/oauth2/default/token"
        self.client_id = json.loads((config / "client.json").read_text())["client_id"]
        self.key = (config / "client.key").read_text()
        self.http = Http(verify=str(config / "source.crt"))
        self.token = None
        self.expires = 0

    def access_token(self):
        if time.monotonic() >= self.expires:
            def token_request():
                now = int(time.time())
                assertion = jwt.encode(
                    {"iss": self.client_id, "sub": self.client_id, "aud": self.token_url,
                     "iat": now, "exp": now + 240, "jti": str(uuid.uuid4())},
                    self.key, algorithm="RS384", headers={"kid": "connector"}
                )
                return {
                    "grant_type": "client_credentials", "client_id": self.client_id,
                    "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
                    "client_assertion": assertion, "scope": SCOPES,
                }
            result = self.http.request("POST", self.token_url, data_factory=token_request)
            self.token = result["access_token"]
            self.expires = time.monotonic() + max(0, int(result["expires_in"]) - 15)
        return self.token

    def get(self, url):
        if not url.startswith(self.fhir + "/"):
            raise IntegrationError("Source pagination escaped the configured FHIR base")
        for attempt in range(2):
            try:
                return self.http.request("GET", url, headers={
                    "Authorization": "Bearer " + self.access_token(),
                    "Accept": "application/fhir+json",
                })
            except IntegrationError as error:
                if str(error) != "HTTP 401 during GET" or attempt:
                    raise
                self.expires = 0
        raise IntegrationError("Source token refresh failed")

    def resources(self, resource_type):
        # OpenEMR can honor _count without returning a next link. For this
        # small-dataset POC, request the full collection unless it supplies links.
        url = f"{self.fhir}/{resource_type}"
        seen = set()
        while url:
            if url in seen:
                raise IntegrationError("Source pagination cycle")
            seen.add(url)
            bundle = self.get(url)
            # OpenEMR 8.6 returns collection Bundles for its search endpoints.
            if bundle.get("resourceType") != "Bundle" or bundle.get("type") not in ("searchset", "collection"):
                raise IntegrationError("Source search did not return a search Bundle")
            for entry in bundle.get("entry", []):
                if entry.get("search", {}).get("mode") == "outcome":
                    raise IntegrationError("Source search returned an OperationOutcome")
                resource = entry.get("resource", {})
                if resource.get("resourceType") != resource_type or not ID.fullmatch(resource.get("id", "")):
                    raise IntegrationError("Invalid resource type or FHIR id in source response")
                yield resource
            links = [link["url"] for link in bundle.get("link", []) if link.get("relation") == "next"]
            if len(links) > 1:
                raise IntegrationError("Source returned multiple next links")
            url = urljoin(url, links[0]) if links else None


class Target:
    def __init__(self):
        self.base = https_url(os.environ["FHIR_URL"])
        self.http = Http()
        self.token = None
        self.expires = 0

    def access_token(self):
        if time.monotonic() >= self.expires:
            # The VM identity is deliberately the only credential source.
            session = requests.Session()
            session.trust_env = False
            try:
                response = session.get(
                    "http://169.254.169.254/metadata/identity/oauth2/token",
                    params={"api-version": "2018-02-01", "resource": self.base},
                    headers={"Metadata": "true"}, timeout=(5, 15), allow_redirects=False,
                )
                response.raise_for_status()
                result = response.json()
            except (requests.RequestException, ValueError):
                raise IntegrationError("Managed identity token request failed") from None
            self.token = result["access_token"]
            self.expires = time.monotonic() + max(0, int(result["expires_in"]) - 60)
        return self.token

    def request(self, method, path, **kwargs):
        for attempt in range(2):
            try:
                return self.http.request(method, self.base + "/" + path, headers={
                    "Authorization": "Bearer " + self.access_token(),
                    "Accept": "application/fhir+json", "Content-Type": "application/fhir+json",
                }, **kwargs)
            except IntegrationError as error:
                if str(error) != f"HTTP 401 during {method}" or attempt:
                    raise
                self.expires = 0
        raise IntegrationError("Target token refresh failed")


def normalize(resource, source_fhir):
    result = copy.deepcopy(resource)
    if "meta" in result:
        result["meta"].pop("versionId", None)
        result["meta"].pop("lastUpdated", None)
        if not result["meta"]:
            del result["meta"]
    result.setdefault("meta", {}).setdefault("source", source_fhir)

    def references(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key == "reference" and isinstance(child, str) and child.startswith(source_fhir + "/"):
                    value[key] = child[len(source_fhir) + 1:]
                else:
                    references(child)
        elif isinstance(value, list):
            for child in value:
                references(child)
    references(result)

    def remove_nulls(value, preserve_positions=False):
        if isinstance(value, dict):
            children = {
                key: remove_nulls(child, isinstance(child, list) and (
                    "_" + key in value or (key.startswith("_") and key[1:] in value)
                )) for key, child in value.items()
            }
            return {key: child for key, child in children.items() if child not in (None, {}, [])}
        if isinstance(value, list):
            children = [remove_nulls(child) for child in value]
            if preserve_positions:
                return [None if child in ({}, []) else child for child in children]
            return [child for child in children if child not in (None, {}, [])]
        return value
    # OpenEMR emits null optional elements (e.g. Organization.address=[null]).
    return remove_nulls(result)


def digest(resource):
    return hashlib.sha256(json.dumps(resource, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class Sync:
    def __init__(self, source, target, database):
        self.source = source
        self.target = target
        self.db = sqlite3.connect(database)
        self.db.execute("CREATE TABLE IF NOT EXISTS resources (key TEXT PRIMARY KEY, digest TEXT NOT NULL)")

    def run(self):
        started = time.monotonic()
        scanned = written = 0
        for resource_type in RESOURCE_TYPES:
            for resource in self.source.resources(resource_type):
                scanned += 1
                clean = normalize(resource, self.source.fhir)
                key = resource_type + "/" + clean["id"]
                fingerprint = digest(clean)
                previous = self.db.execute("SELECT digest FROM resources WHERE key=?", (key,)).fetchone()
                if previous and previous[0] == fingerprint:
                    continue
                response = self.target.request("PUT", key, json=clean)
                if response.get("resourceType") != resource_type or response.get("id") != clean["id"]:
                    raise IntegrationError("Target write did not return the expected resource identity")
                # Commit only after the remote write succeeds. Replays use stable FHIR ids.
                self.db.execute("INSERT OR REPLACE INTO resources VALUES (?,?)", (key, fingerprint))
                self.db.commit()
                written += 1
        metrics = {"scanned": scanned, "written": written, "duration_seconds": round(time.monotonic() - started, 2)}
        event("sync_complete", **metrics)
        return metrics


def initialize(config, hostname, fhir_url, local=False):
    config.mkdir(mode=0o700, parents=True, exist_ok=True)
    config.chmod(0o700)
    state = config / "state"
    state.mkdir(exist_ok=True)
    state.chmod(0o700)
    if not local:
        os.chown(state, 1000, 1000)
    if (config / ".env").exists():
        event("configuration_exists")
        return
    if not re.fullmatch(r"[a-zA-Z0-9.-]+", hostname):
        raise IntegrationError("Invalid source hostname")
    https_url(fhir_url)
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    def pem(private):
        return private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    def integer(value):
        return base64.urlsafe_b64encode(value.to_bytes((value.bit_length() + 7) // 8, "big")).rstrip(b"=").decode()
    public = key.public_key().public_numbers()
    (config / "client.key").write_bytes(pem(key))
    (config / "jwks.json").write_text(json.dumps({"keys": [{
        "kty": "RSA", "kid": "connector", "use": "sig", "alg": "RS384",
        "n": integer(public.n), "e": integer(public.e),
    }]}))
    tls_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    # Azure DNS names can exceed the common name limit; TLS matches the SAN.
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Azure OpenEMR POC")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(tls_key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=90))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.SubjectAlternativeName([
                x509.DNSName(hostname), x509.DNSName("localhost"), x509.DNSName("openemr"),
                x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
            ]), critical=False).sign(tls_key, hashes.SHA256()))
    (config / "source.key").write_bytes(pem(tls_key))
    (config / "source.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    values = {
        "OPENEMR_HOST": hostname, "SOURCE_URL": f"https://{hostname}",
        "FHIR_URL": fhir_url, "MYSQL_ROOT_PASSWORD": secrets.token_hex(24),
        "MYSQL_PASSWORD": secrets.token_hex(24), "OPENEMR_PASSWORD": secrets.token_hex(24),
    }
    (config / ".env").write_text("".join(f"{key}={value}\n" for key, value in values.items()))
    for path in config.iterdir():
        if not path.is_file():
            continue
        path.chmod(0o644 if path.suffix in (".json", ".crt") else 0o600)
        if not local:
            os.chown(path, 1000, 1000)
    event("configuration_created")


def wait_for_target(source, target, patient_id, expected_family, expected_pulse, timeout):
    source_patient = source.get(source.fhir + "/Patient/" + patient_id)
    if not any(name.get("family") == expected_family for name in source_patient.get("name", [])):
        raise IntegrationError("Synthetic source patient does not match expected value")
    source_pulses = {
        item["id"] for item in source.resources("Observation")
        if any(code.get("code") == "8867-4" for code in item.get("code", {}).get("coding", []))
        and item.get("subject", {}).get("reference") == "Patient/" + patient_id
        and item.get("valueQuantity", {}).get("value") == expected_pulse
    }
    if not source_pulses:
        raise IntegrationError("Synthetic source pulse does not match expected value")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            patient = target.request("GET", "Patient/" + patient_id)
            observations = target.request("GET", f"Observation?subject=Patient/{patient_id}&_count=100")
            names = patient.get("name", [])
            pulse = [entry["resource"] for entry in observations.get("entry", [])
                     if any(code.get("code") == "8867-4" for code in entry["resource"].get("code", {}).get("coding", []))]
            if (patient.get("id") == patient_id
                    and all(patient.get(key) == source_patient.get(key) for key in ("name", "birthDate", "gender", "identifier"))
                    and patient.get("meta", {}).get("source") == source.fhir
                    and any(name.get("family") == expected_family for name in names)
                    and any(item.get("id") in source_pulses
                            and item.get("meta", {}).get("source") == source.fhir
                            and item.get("valueQuantity", {}).get("value") == expected_pulse
                            and item.get("subject", {}).get("reference") == "Patient/" + patient_id for item in pulse)):
                event("e2e_pass", phase="create" if expected_family == "Doe" else "update",
                      elapsed_seconds=round(timeout - (deadline - time.monotonic()), 2))
                return
        except IntegrationError as error:
            if str(error) not in ("HTTP 404 during GET", "HTTP 403 during GET"):
                raise
            event("e2e_wait", reason=str(error))
        time.sleep(5)
    raise IntegrationError("Timed out waiting for scheduled Patient and Observation synchronization")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["init", "sync", "source-check", "verify"])
    parser.add_argument("--hostname", default="openemr")
    parser.add_argument("--fhir-url", default="https://example.invalid")
    parser.add_argument("--local", action="store_true", help="Keep configuration owned by the calling user")
    parser.add_argument("--patient-id")
    parser.add_argument("--family", default="Doe")
    parser.add_argument("--pulse", type=int, default=72)
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args()
    if args.command == "init":
        initialize(Path("/config"), args.hostname, args.fhir_url, local=args.local)
        return
    source = Source()
    if args.command == "source-check":
        counts = {name: sum(1 for _ in source.resources(name)) for name in RESOURCE_TYPES}
        event("source_check_pass", counts=counts)
        return
    target = Target()
    if args.command == "verify":
        if not args.patient_id or not ID.fullmatch(args.patient_id):
            raise IntegrationError("A valid synthetic patient id is required")
        wait_for_target(source, target, args.patient_id, args.family, args.pulse, args.timeout)
        return
    interval = 60
    sync = Sync(source, target, "/state/checkpoints.sqlite")
    while True:
        started = time.monotonic()
        try:
            metrics = sync.run()
            Path("/state/health.json").write_text(json.dumps({"last_success": time.time(), **metrics}))
        except (IntegrationError, sqlite3.Error) as error:
            event("sync_failed", reason=str(error) if isinstance(error, IntegrationError) else "checkpoint database error")
        time.sleep(max(0, interval - (time.monotonic() - started)))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        main()
    except (IntegrationError, KeyError, OSError, ValueError) as error:
        event("fatal", reason=str(error) if isinstance(error, IntegrationError) else type(error).__name__)
        sys.exit(1)

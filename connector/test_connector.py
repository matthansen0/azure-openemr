import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests
from cryptography import x509

from main import Http, IntegrationError, Source, Sync, initialize, normalize, rsa


class ConnectorTests(unittest.TestCase):
    def test_existing_configuration_repairs_traversable_state_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory)
            (config / ".env").write_text("existing")
            (config / "state").mkdir(mode=0o600)
            with patch("main.os.chown", create=True):
                initialize(config, "openemr", "https://example.invalid")
            self.assertEqual((config / "state").stat().st_mode & 0o700, 0o700)

    def test_local_config_is_private_before_generating_secrets_and_keeps_ownership(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory)
            config.chmod(0o755)
            generate_key = rsa.generate_private_key

            def generate_private_key(**kwargs):
                self.assertEqual(config.stat().st_mode & 0o777, 0o700)
                return generate_key(**kwargs)

            with patch("main.os.chown") as chown, patch.object(rsa, "generate_private_key", generate_private_key):
                initialize(config, "openemr", "https://example.invalid", local=True)
                chown.assert_not_called()
            for name in (".env", "client.key", "source.key"):
                self.assertEqual((config / name).stat().st_mode & 0o777, 0o600)

    def test_certificate_covers_azure_hostname_longer_than_common_name_limit(self):
        hostname = "emr16charactersx-abcdefghijklm.germanywestcentral.cloudapp.azure.com"
        self.assertGreater(len(hostname), 64)
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory)
            initialize(config, hostname, "https://example.invalid", local=True)
            certificate = x509.load_pem_x509_certificate((config / "source.crt").read_bytes())
            dns_names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            self.assertIn(hostname, dns_names.get_values_for_type(x509.DNSName))

    def test_normalizes_source_references_without_changing_original_or_other_urls(self):
        resource = {
            "resourceType": "Observation", "id": "o1",
            "meta": {"versionId": "4", "lastUpdated": "today", "profile": ["profile"]},
            "subject": {"reference": "https://source/fhir/Patient/p1"},
            "performer": [{"reference": "https://external/Practitioner/a"}],
        }
        original = copy.deepcopy(resource)
        result = normalize(resource, "https://source/fhir")
        self.assertEqual(resource, original)
        self.assertEqual(result["subject"]["reference"], "Patient/p1")
        self.assertEqual(result["meta"], {"profile": ["profile"], "source": "https://source/fhir"})
        self.assertEqual(result["performer"], original["performer"])

    def test_sync_skips_unchanged_replays_changed_and_never_checkpoints_failed_writes(self):
        resource = {"resourceType": "Patient", "id": "p1", "active": True}
        source = Mock(fhir="https://source/fhir")
        source.resources.side_effect = lambda name: [resource] if name == "Patient" else []
        target = Mock()
        target.request.side_effect = lambda method, key, **kwargs: kwargs["json"]
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "state.sqlite")
            sync = Sync(source, target, path)
            self.assertEqual(sync.run()["written"], 1)
            self.assertEqual(sync.run()["written"], 0)
            resource["active"] = False
            target.request.side_effect = IntegrationError("HTTP 503 during PUT")
            with self.assertRaises(IntegrationError):
                sync.run()
            sync.db.close()
            target.request.side_effect = lambda method, key, **kwargs: kwargs["json"]
            restarted = Sync(source, target, path)
            self.assertEqual(restarted.run()["written"], 1)
            self.assertEqual(restarted.run()["written"], 0)
            restarted.db.close()
        self.assertEqual(target.request.call_args.args, ("PUT", "Patient/p1"))

    def source(self, responses):
        source = Source.__new__(Source)
        source.fhir = "https://source/fhir"
        source.access_token = Mock(return_value="secret")
        source.http = Mock()
        source.http.request.side_effect = responses
        return source

    def bundle(self, identifier, next_url=None):
        bundle = {"resourceType": "Bundle", "type": "searchset",
                  "entry": [{"resource": {"resourceType": "Patient", "id": identifier}}]}
        if next_url:
            bundle["link"] = [{"relation": "next", "url": next_url}]
        return bundle

    def test_follows_pages_and_rejects_cross_origin_links_before_sending_token(self):
        source = self.source([self.bundle("a", "https://source/fhir/Patient?page=2"), self.bundle("b")])
        self.assertEqual([resource["id"] for resource in source.resources("Patient")], ["a", "b"])
        source = self.source([self.bundle("a", "https://attacker/fhir/Patient")])
        with self.assertRaisesRegex(IntegrationError, "escaped"):
            list(source.resources("Patient"))
        self.assertEqual(source.http.request.call_count, 1)

    def test_rejects_pagination_cycles_and_operation_outcomes(self):
        source = self.source([self.bundle("a", "https://source/fhir/Patient")])
        with self.assertRaisesRegex(IntegrationError, "cycle"):
            list(source.resources("Patient"))
        source = self.source([{"resourceType": "OperationOutcome"}])
        with self.assertRaisesRegex(IntegrationError, "search Bundle"):
            list(source.resources("Patient"))

    def test_accepts_real_openemr_collection_and_removes_only_null_elements(self):
        bundle = self.bundle("a")
        bundle["type"] = "collection"
        source = self.source([bundle])
        self.assertEqual(len(list(source.resources("Patient"))), 1)
        self.assertEqual(normalize({"address": [None], "active": False, "value": 0, "missing": None}, "https://source/fhir"),
                         {"active": False, "value": 0, "meta": {"source": "https://source/fhir"}})

    def test_requests_full_openemr_collection_without_next_link(self):
        source = self.source([])
        entries = [{"resource": {"resourceType": "Patient", "id": f"p{index}"}} for index in range(125)]

        def search(method, url, **kwargs):
            return {"resourceType": "Bundle", "type": "collection",
                    "entry": entries[:100] if "_count=" in url else entries}

        source.http.request.side_effect = search
        self.assertEqual(len(list(source.resources("Patient"))), 125)

    def test_preserves_primitive_extension_array_positions(self):
        resource = {"given": [None, "John"],
                    "_given": [{"extension": [{"url": "https://example/qualifier", "valueString": "synthetic"}]}, None]}
        result = normalize(resource, "https://source/fhir")
        self.assertEqual(result["given"], resource["given"])
        self.assertEqual(result["_given"], resource["_given"])

    def test_does_not_checkpoint_success_status_with_wrong_target_resource(self):
        source = Mock(fhir="https://source/fhir")
        source.resources.side_effect = lambda name: [{"resourceType": "Patient", "id": "p1"}] if name == "Patient" else []
        target = Mock()
        target.request.return_value = {"resourceType": "OperationOutcome"}
        sync = Sync(source, target, ":memory:")
        with self.assertRaisesRegex(IntegrationError, "resource identity"):
            sync.run()
        self.assertEqual(sync.db.execute("SELECT COUNT(*) FROM resources").fetchone()[0], 0)
        sync.db.close()

    def test_token_request_retry_regenerates_single_use_assertion(self):
        http = Http(sleep=Mock())
        http.session.request = Mock(side_effect=[Mock(status_code=503, headers={}), Mock(status_code=200)])
        factory = Mock(side_effect=[{"client_assertion": "first"}, {"client_assertion": "second"}])
        http.request("POST", "https://source/token", data_factory=factory)
        self.assertEqual(http.session.request.call_args_list[0].kwargs["data"]["client_assertion"], "first")
        self.assertEqual(http.session.request.call_args_list[1].kwargs["data"]["client_assertion"], "second")

    def test_refreshes_expired_source_token_once(self):
        source = self.source([IntegrationError("HTTP 401 during GET"), {"resourceType": "Patient"}])
        self.assertEqual(source.get("https://source/fhir/Patient/p1")["resourceType"], "Patient")
        self.assertEqual(source.http.request.call_count, 2)
        self.assertEqual(source.expires, 0)

    def test_retries_throttling_but_not_bad_data_and_redacts_response(self):
        sleep = Mock()
        http = Http(sleep=sleep)
        throttled = Mock(status_code=429, headers={"Retry-After": "2"})
        success = Mock(status_code=200)
        success.json.return_value = {"ok": True}
        http.session.request = Mock(side_effect=[throttled, success])
        self.assertEqual(http.request("PUT", "https://target/Patient/a", json={}), {"ok": True})
        sleep.assert_called_once_with(2)
        bad = Mock(status_code=400, text="PHI and tokens")
        http.session.request = Mock(return_value=bad)
        with self.assertRaisesRegex(IntegrationError, "^HTTP 400 during PUT$"):
            http.request("PUT", "https://target/Patient/a")
        self.assertEqual(http.session.request.call_count, 1)

    def test_connection_retry_is_bounded(self):
        http = Http(sleep=Mock())
        http.session.request = Mock(side_effect=requests.ConnectionError("sensitive URL"))
        with self.assertRaisesRegex(IntegrationError, "^HTTP connection failed after retries$"):
            http.request("GET", "https://source/fhir/Patient")
        self.assertEqual(http.session.request.call_count, 5)


if __name__ == "__main__":
    unittest.main()

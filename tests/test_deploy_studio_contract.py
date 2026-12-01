import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import check_deployed_demos


ROOT = Path(__file__).resolve().parents[1]


class DeployStudioContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.contract = json.loads((ROOT / "terraform" / "deploy-studio.json").read_text(encoding="utf-8"))

    def test_contract_identity_and_terraform_path(self) -> None:
        self.assertEqual(self.contract["schema_version"], 2)
        self.assertEqual(self.contract["project_id"], "select-ai-analyzer")
        self.assertEqual(self.contract["execution_source"], "oci_resource_manager")
        terraform_path = ROOT / self.contract["terraform"]["path"]
        self.assertTrue(terraform_path.is_dir())
        self.assertTrue(any(terraform_path.glob("*.tf")))
        self.assertNotIn("source_ref", {field["name"] for field in self.contract["form"]["fields"]})

    def test_secrets_and_outputs_are_safe(self) -> None:
        password_fields = [field for field in self.contract["form"]["fields"] if field["type"] == "password"]
        self.assertTrue(password_fields)
        self.assertTrue(all(field.get("secret") is True for field in password_fields))
        self.assertEqual(
            self.contract["form"]["email_access_fields"],
            ["application_username"],
        )
        schema_field = next(field for field in self.contract["form"]["fields"] if field["name"] == "select_ai_grant_schemas")
        self.assertTrue(schema_field["multiple"])
        self.assertEqual(schema_field["default"], "SH_DEMO")
        self.assertEqual(schema_field["group"], "application_vm")
        self.assertEqual(schema_field["span"], 1)
        field_names = [field["name"] for field in self.contract["form"]["fields"]]
        password_index = field_names.index("autonomous_database_developer_password")
        self.assertEqual(field_names[password_index + 1], "select_ai_grant_schemas")
        self.assertEqual(
            [option["value"] for option in schema_field["options"]],
            ["SH_DEMO", "FLEXCUBE_DEMO"],
        )
        forbidden = ("password", "secret", "private_key", "key_pem", "config")
        self.assertFalse(any(token in output.lower() for output in self.contract["outputs"] for token in forbidden))
        self.assertFalse(self.contract["terraform"]["package_oci_credentials"])
        hook = self.contract["post_apply"]
        self.assertTrue(hook["requires_oci_credentials"])
        self.assertTrue((ROOT / hook["entrypoint"]).is_file())
        self.assertEqual(set(hook["secret_inputs"]), {field["name"] for field in password_fields})
        self.assertTrue({"instance_id", "objectstorage_namespace"} <= set(self.contract["outputs"]))

    def test_default_resource_names_derive_from_deployment_suffix(self) -> None:
        naming = (ROOT / "terraform" / "naming.tf").read_text(encoding="utf-8")
        for legacy_override in ("bucket_name", "adb_db_name", "adb_display_name", "vcn_display_name", "instance_display_name"):
            self.assertIn(f'var.{legacy_override} != ""', naming)
        self.assertGreaterEqual(naming.count("var.deployment_suffix"), 5)

    def test_database_inventory_uses_generated_wallet_and_regional_models(self) -> None:
        form = self.contract["form"]
        fields = {field["name"]: field for field in form["fields"]}
        controls = {item["name"] for group in form["groups"] for item in group["items"] if item["kind"] == "control"}
        self.assertEqual(self.contract["capabilities"]["existing_database_wallet"], "oci_generated")
        self.assertNotIn("database_wallet", controls)
        database = fields["existing_autonomous_database_ocid"]
        self.assertEqual(database["options_source"], "oci_available_autonomous_databases")
        self.assertEqual(database["visible_when"], {"field": "autonomous_database_mode", "equals": "existing"})
        self.assertEqual(fields["select_ai_grant_schemas"]["visible_when"]["equals"], "new")
        self.assertEqual(fields["select_ai_model"]["options_source"], "oci_genai_chat_models")
        self.assertEqual(fields["select_ai_model"]["default"], "xai.grok-4.7")
        self.assertEqual(fields["autonomous_database_version"]["default"], "26ai:LH")
        self.assertEqual(self.contract["run_steps"][-1]["key"], "complete")

    def test_vm_bootstrap_uses_the_selected_revision_and_private_setup(self) -> None:
        terraform = (ROOT / "terraform" / "c_oci_core_instance.tf").read_text(encoding="utf-8")
        userdata = (ROOT / "terraform" / "templatefile" / "user_data.sh").read_text(encoding="utf-8")
        bootstrap = (ROOT / "terraform" / "templatefile" / "configure_app.sh").read_text(encoding="utf-8")
        self.assertRegex(terraform, r"source_commit_sha\s*=\s*var\.source_commit_sha")
        self.assertIn('fetch --depth=1 origin "$SOURCE_COMMIT_SHA"', userdata)
        self.assertIn('checkout --detach FETCH_HEAD', userdata)
        self.assertIn('ANALYZER_MANAGED_SETUP=1', userdata)
        self.assertNotIn(".oci/", terraform)
        self.assertNotIn("configure_app.sh", terraform)
        self.assertIn("CTN_ANALYZER_HOST_KEY", userdata)
        self.assertIn("payload.json", userdata)
        self.assertLess(bootstrap.index('"/auth/login"'), bootstrap.index("/app/scripts/check_deployed_demos.py"))
        self.assertLess(bootstrap.index("/app/scripts/check_deployed_demos.py"), bootstrap.index('sudo touch "$SETUP_DONE"'))
        self.assertIn("if selected_demos:", bootstrap)
        self.assertIn("if demo_check.returncode:", bootstrap)

    def test_viewer_fields_are_required_in_both_database_modes(self) -> None:
        form = self.contract["form"]
        fields = {field["name"]: field for field in form["fields"]}
        vm_group = next(group for group in form["groups"] if group["id"] == "application_vm")
        order = [item["name"] for item in vm_group["items"]]
        cidr_index = order.index("viewer_ssh_cidr")
        self.assertEqual(order[cidr_index:cidr_index + 2], ["viewer_ssh_cidr", "viewer_ssh_public_key"])
        for name, label in [
            ("viewer_ssh_cidr", "Viewer SSH IPv4 CIDR"),
            ("viewer_ssh_public_key", "Viewer Ed25519 public key (without comment)"),
        ]:
            with self.subTest(field=name):
                field = fields[name]
                self.assertEqual(field["label"], label)
                self.assertTrue(field["required"])
                self.assertNotIn("default", field)
                self.assertNotIn("visible_when", field)

    def test_email_links_the_vm_without_sending_database_passwords(self) -> None:
        email = self.contract["email"]
        self.assertEqual([service["title"] for service in email["services"]], ["Autonomous Database", "Application VM"])
        rows = [field for service in email["services"] for field in service["fields"]]
        self.assertEqual({field["input"] for field in rows if "input" in field}, {"application_username"})
        self.assertEqual(
            {field["output"] for field in email["services"][1]["fields"] if "output" in field},
            {"ssh_host", "ssh_user", "application_url"},
        )
        self.assertIn({"label": "Local tunnel URL", "output": "application_url"}, rows)
        self.assertEqual(email["attachments"], [])

    def test_protected_runtime_files_and_preflight_are_declared(self) -> None:
        form = self.contract["form"]
        group = next(group for group in form["groups"] if group["id"] == "application_vm")
        names = {"runtime_oci_identity", "runtime_oci_key"}
        self.assertEqual({item["name"] for item in group["items"] if item["kind"] == "file"}, names)
        self.assertEqual(
            {item["name"]: item.get("environment") for item in form["files"] if item["required"]},
            {
                "runtime_oci_identity": "DEPLOY_STUDIO_RUNTIME_OCI_IDENTITY",
                "runtime_oci_key": "DEPLOY_STUDIO_RUNTIME_OCI_KEY",
            },
        )
        self.assertTrue((ROOT / self.contract["preflight"]["entrypoint"]).is_file())
        self.assertLessEqual(self.contract["post_apply"]["timeout_seconds"], 3600)

    def test_cidr_patterns_fit_the_worker_limit(self) -> None:
        for field in self.contract["form"]["fields"]:
            if field["name"] in {"executor_ssh_cidr", "viewer_ssh_cidr"}:
                with self.subTest(field=field["name"]):
                    self.assertLessEqual(len(field["pattern"]), 256)

    def test_vm_uses_only_a_loopback_tunnel_and_component_ingress(self):
        network = (ROOT / "terraform/b_oci_core_vcn.tf").read_text()
        instance = (ROOT / "terraform/c_oci_core_instance.tf").read_text()
        startup = (ROOT / "terraform/templatefile/user_data.sh").read_text()
        self.assertIn("-p 127.0.0.1:8080:80", startup)
        self.assertNotIn("--add-service=http", startup)
        self.assertIn("var.executor_ssh_cidr", network)
        self.assertIn("var.viewer_ssh_cidr", network)
        self.assertIn("AllowTcpForwarding local", startup)
        self.assertIn("PermitOpen 127.0.0.1:8080", startup)
        self.assertNotIn('provisioner "remote-exec"', instance)
        self.assertIn("ssh_host", self.contract["outputs"])

    def test_source_build_is_immutable(self):
        dockerfile = (ROOT / "Dockerfile").read_text()
        bases = [line.split()[1] for line in dockerfile.splitlines() if line.startswith("FROM ")]
        self.assertEqual(len(bases), 3)
        for image in bases:
            self.assertRegex(image, r"^public[.]ecr[.]aws/.+@sha256:[a-f0-9]{64}$")
        startup = (ROOT / "terraform/templatefile/user_data.sh").read_text()
        self.assertIn("--platform linux/amd64", startup)
        build = (ROOT / "scripts/build_deploy_image.sh").read_text()
        self.assertIn("build_deploy_image.sh", startup)
        self.assertIn("org.opencontainers.image.revision", build)
        self.assertNotIn("git clone", startup)
        self.assertNotIn("sed -i", startup)

    def test_declares_all_deploy_studio_artifacts(self) -> None:
        self.assertEqual(
            set(self.contract["artifacts"]),
            set(),
        )


class DemoVerificationTests(unittest.TestCase):
    def response(self, schema, rows):
        table, _ = check_deployed_demos.DEMO_QUERIES[schema]
        return {
            "sql": f'SELECT * FROM "{schema}"."{table}"',
            "rows": rows,
            "agent_trace": [{"stage": "select_ai.scope_profile", "objects": [{"owner": schema, "name": table}]}],
            "conversation_id": "demo-check-123",
        }

    def run_check(self, schemas, responses):
        payload = json.dumps({"token": "synthetic.token", "schemas": schemas})
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch("sys.stdin", io.StringIO(payload)),
            patch("sys.stdout", stdout),
            patch("sys.stderr", stderr),
            patch.object(check_deployed_demos, "request_json", side_effect=responses) as request,
        ):
            status = check_deployed_demos.main()
        return status, request.call_args_list, stdout.getvalue(), stderr.getvalue()

    def starter_questions(self, schemas):
        entries = check_deployed_demos.selected_demo_entries(",".join(schemas))
        return {"suggested_questions": {"items": [
            question for entry in entries for question in check_deployed_demos.demo_questions(entry)
        ]}}

    def test_queries_every_selected_demo_and_removes_probe_conversations(self):
        sales = self.response("SH_DEMO", [{"PROD_ID": 10, "TOTAL": 4797}, *[{"PROD_ID": n, "TOTAL": 1} for n in range(4)]])
        bank = self.response("FLEXCUBE_DEMO", [{"CCY": code, "N": count} for code, count in
                                              {"BRL": 456, "EUR": 456, "PEN": 456, "USD": 457}.items()])
        schemas = ["SH_DEMO", "FLEXCUBE_DEMO"]
        starter = self.starter_questions(schemas)
        self.assertEqual(len(starter["suggested_questions"]["items"]), 13)
        self.assertTrue(all(question.startswith("\u00bf") for question in starter["suggested_questions"]["items"]))
        status, calls, stdout, stderr = self.run_check(schemas, [starter, sales, {}, bank, {}])
        self.assertEqual(status, 0)
        self.assertEqual([call.args[0] for call in calls], ["GET", "POST", "DELETE", "POST", "DELETE"])
        self.assertEqual(calls[0].args[1], "/settings/public")
        self.assertIn("SH_DEMO.SALES", calls[1].args[3]["question"])
        self.assertIn("FLEXCUBE_DEMO.FLEX_ACTB_ACCBAL_HISTORY", calls[3].args[3]["question"])
        self.assertIn("Packaged demo starter questions verified.", stdout)
        self.assertIn("FLEXCUBE_DEMO Select AI query verified.", stdout)
        self.assertNotIn("synthetic.token", stdout + stderr)

    def test_wrong_fixture_totals_fail_even_with_http_success(self):
        bank = self.response("FLEXCUBE_DEMO", [{"CCY": code, "N": 456} for code in ("BRL", "EUR", "PEN", "USD")])
        schemas = ["FLEXCUBE_DEMO"]
        status, calls, stdout, stderr = self.run_check(schemas, [self.starter_questions(schemas), bank, {}])
        self.assertEqual(status, 1)
        self.assertEqual(calls[2].args[0], "DELETE")
        self.assertNotIn("Select AI query verified", stdout)
        self.assertIn("FLEXCUBE_DEMO query verification failed", stderr)

    def test_inference_error_fails_check_and_preserves_redacted_reason(self):
        error = check_deployed_demos.DemoCheckError("Analyzer API returned HTTP 400 (ORA-20400)")
        schemas = ["FLEXCUBE_DEMO"]
        status, calls, stdout, stderr = self.run_check(schemas, [self.starter_questions(schemas), error])
        self.assertEqual(status, 1)
        self.assertEqual(len(calls), 2)
        self.assertNotIn("Select AI query verified", stdout)
        self.assertIn("FLEXCUBE_DEMO query verification failed: Analyzer API returned HTTP 400 (ORA-20400)", stderr)

    def test_missing_or_wrong_questions_fail_before_running_queries(self):
        schemas = ["SH_DEMO"]
        for response in ({}, {"suggested_questions": {"items": []}}, self.starter_questions(["FLEXCUBE_DEMO"])):
            with self.subTest(response=response):
                status, calls, stdout, stderr = self.run_check(schemas, [response])
                self.assertEqual(status, 1)
                self.assertEqual([call.args[1] for call in calls], ["/settings/public"])
                self.assertEqual(stdout, "")
                self.assertIn("Starter questions verification failed", stderr)

    def test_no_demos_makes_no_analytics_calls(self):
        self.assertEqual(self.run_check([], []), (0, [], "", ""))


if __name__ == "__main__":
    unittest.main()

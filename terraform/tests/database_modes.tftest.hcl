mock_provider "oci" {
  mock_data "oci_identity_availability_domains" {
    defaults = {
      availability_domains = [{ name = "test-ad" }]
    }
  }

  mock_data "oci_core_images" {
    defaults = {
      images = [{ id = "ocid1.image.oc1.iad.synthetic" }]
    }
  }
}

mock_provider "tls" {}

variables {
  tenancy_ocid                        = "ocid1.tenancy.oc1..synthetic"
  compartment_ocid                    = "ocid1.compartment.oc1..synthetic"
  objectstorage_namespace             = "testnamespace"
  region                              = "us-chicago-1"
  autonomous_database_admin_password  = "SyntheticDbPass42"
  autonomous_database_wallet_password = "SyntheticWallet42"
  executor_ssh_cidr                   = "192.0.2.10/32"
  source_commit_sha                   = "0123456789abcdef0123456789abcdef01234567"
  viewer_ssh_cidr                     = "198.51.100.10/32"
  viewer_ssh_public_key               = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIG4ObRwE0Fz+Iojxt+RCQkXGwJcWK6l5Qb3eRTDI+qJK"
}

run "new_lakehouse_provisions_database" {
  command = plan

  assert {
    condition = toset([
      for rule in oci_core_security_list.vcn_security_list.ingress_security_rules :
      "${rule.source}:${rule.protocol}:${rule.tcp_options[0].min}:${rule.tcp_options[0].max}"
    ]) == toset(["192.0.2.10/32:6:22:22", "198.51.100.10/32:6:22:22"])
    error_message = "The executor and viewer must have separate SSH ingress on TCP/22."
  }

  assert {
    condition = (
      output.ssh_user == "analyzer-view" && output.application_url == "http://127.0.0.1:8080" &&
      strcontains(base64decode(oci_core_instance.linux_instance.metadata["user_data"]), "VIEWER_SSH_PUBLIC_KEY=\"${var.viewer_ssh_public_key}\"") &&
      strcontains(base64decode(oci_core_instance.linux_instance.metadata["user_data"]), "VIEWER_SSH_CIDR=\"${var.viewer_ssh_cidr}\"")
    )
    error_message = "The viewer tunnel outputs must correspond to the key and CIDR rendered for the VM."
  }

  assert {
    condition     = length(oci_core_subnet.subnet.security_list_ids) == 1 && length(oci_core_instance.linux_instance.create_vnic_details[0].nsg_ids) == 0
    error_message = "The VNIC must not inherit additional ingress rules."
  }

  assert {
    condition     = oci_objectstorage_bucket.bucket.access_type == "NoPublicAccess"
    error_message = "The wallet bucket must be private."
  }

  assert {
    condition     = length(oci_database_autonomous_database.ora26ai) == 1
    error_message = "A new database must provision one ADB."
  }

  assert {
    condition     = oci_database_autonomous_database.ora26ai[0].db_workload == "LH"
    error_message = "The default workload must be Lakehouse (LH)."
  }
}

run "existing_database_generates_wallet" {
  command = plan

  variables {
    autonomous_database_mode          = "existing"
    existing_autonomous_database_ocid = "ocid1.autonomousdatabase.oc1.ord.synthetic"
  }

  assert {
    condition = toset([
      for rule in oci_core_security_list.vcn_security_list.ingress_security_rules :
      "${rule.source}:${rule.protocol}:${rule.tcp_options[0].min}:${rule.tcp_options[0].max}"
    ]) == toset(["192.0.2.10/32:6:22:22", "198.51.100.10/32:6:22:22"])
    error_message = "The executor and viewer must have separate SSH ingress on TCP/22."
  }

  assert {
    condition = (
      output.ssh_user == "analyzer-view" && output.application_url == "http://127.0.0.1:8080" &&
      strcontains(base64decode(oci_core_instance.linux_instance.metadata["user_data"]), "VIEWER_SSH_PUBLIC_KEY=\"${var.viewer_ssh_public_key}\"") &&
      strcontains(base64decode(oci_core_instance.linux_instance.metadata["user_data"]), "VIEWER_SSH_CIDR=\"${var.viewer_ssh_cidr}\"")
    )
    error_message = "The viewer tunnel outputs must correspond to the key and CIDR rendered for the VM."
  }

  assert {
    condition     = length(oci_database_autonomous_database.ora26ai) == 0 && length(oci_database_autonomous_database_wallet.adb_wallet) == 1
    error_message = "Reuse must preserve the database and generate its wallet."
  }

  assert {
    condition     = local.autonomous_database_id == var.existing_autonomous_database_ocid
    error_message = "Reuse must use the selected database OCID."
  }
}

run "reject_open_ipv4" {
  command = plan

  variables {
    executor_ssh_cidr = "0.0.0.0/0"
  }

  expect_failures = [var.executor_ssh_cidr]
}

run "reject_open_ipv6" {
  command = plan

  variables {
    viewer_ssh_cidr = "::/0"
  }

  expect_failures = [var.viewer_ssh_cidr]
}

run "reject_narrow_ipv6" {
  command = plan

  variables {
    executor_ssh_cidr = "2001:db8::/32"
  }

  expect_failures = [var.executor_ssh_cidr]
}

run "reject_noncanonical_ipv4" {
  command = plan

  variables {
    viewer_ssh_cidr = "198.51.100.10/24"
  }

  expect_failures = [var.viewer_ssh_cidr]
}

run "reject_missing_source_commit" {
  command = plan

  variables {
    source_commit_sha = ""
  }

  expect_failures = [var.source_commit_sha]
}

run "reject_empty_viewer_for_new_database" {
  command = plan

  variables {
    viewer_ssh_cidr       = ""
    viewer_ssh_public_key = ""
  }

  expect_failures = [var.viewer_ssh_cidr, var.viewer_ssh_public_key]
}

run "reject_empty_viewer_for_existing_database" {
  command = plan

  variables {
    autonomous_database_mode          = "existing"
    existing_autonomous_database_ocid = "ocid1.autonomousdatabase.oc1.ord.synthetic"
    viewer_ssh_cidr                   = ""
    viewer_ssh_public_key             = ""
  }

  expect_failures = [var.viewer_ssh_cidr, var.viewer_ssh_public_key]
}

run "reject_viewer_without_key" {
  command = plan

  variables {
    viewer_ssh_public_key = ""
  }

  expect_failures = [var.viewer_ssh_public_key]
}

run "reject_viewer_without_cidr" {
  command = plan

  variables {
    viewer_ssh_cidr = ""
  }

  expect_failures = [var.viewer_ssh_cidr]
}

run "reject_open_viewer_ipv4" {
  command = plan

  variables {
    viewer_ssh_cidr = "0.0.0.0/0"
  }

  expect_failures = [var.viewer_ssh_cidr]
}

run "reject_invalid_viewer_key" {
  command = plan

  variables {
    viewer_ssh_public_key = "ssh-ed25519 not-a-public-key"
  }

  expect_failures = [var.viewer_ssh_public_key]
}

run "reject_invalid_viewer_key_for_existing_database" {
  command = plan

  variables {
    autonomous_database_mode          = "existing"
    existing_autonomous_database_ocid = "ocid1.autonomousdatabase.oc1.ord.synthetic"
    viewer_ssh_public_key             = "ssh-ed25519 not-a-public-key"
  }

  expect_failures = [var.viewer_ssh_public_key]
}

run "reject_noncanonical_ipv4_for_existing_database" {
  command = plan

  variables {
    autonomous_database_mode          = "existing"
    existing_autonomous_database_ocid = "ocid1.autonomousdatabase.oc1.ord.synthetic"
    viewer_ssh_cidr                   = "198.51.100.10/24"
  }

  expect_failures = [var.viewer_ssh_cidr]
}

run "reject_public_wallet_bucket" {
  command = plan

  variables {
    _oci_bucket_name = { access_type = "ObjectRead" }
  }

  expect_failures = [var._oci_bucket_name]
}

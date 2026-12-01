############################################
# Compute host for Select AI Analyzer
############################################

resource "tls_private_key" "instance_ssh" {
  algorithm = "RSA"
  rsa_bits  = 2048
}

data "oci_core_images" "oracle_linux" {
  compartment_id           = var.compartment_ocid
  operating_system         = "Oracle Linux"
  operating_system_version = "9"
  shape                    = var._oci_instance.shape.name
  sort_by                  = "TIMECREATED"
  sort_order               = "DESC"
}

data "oci_identity_availability_domains" "ads" {
  compartment_id = var.tenancy_ocid
}

resource "oci_core_instance" "linux_instance" {
  availability_domain = data.oci_identity_availability_domains.ads.availability_domains[0].name
  compartment_id      = var.compartment_ocid
  shape               = var._oci_instance.shape.name
  display_name        = local.instance_display_name

  lifecycle {
    precondition {
      condition     = (var.viewer_ssh_cidr == "") == (var.viewer_ssh_public_key == "")
      error_message = "Configure both the viewer SSH CIDR and public key, or leave both empty."
    }

    ignore_changes = [
      source_details[0].source_id,
    ]
  }

  source_details {
    source_id   = data.oci_core_images.oracle_linux.images[0].id
    source_type = "image"
  }

  shape_config {
    memory_in_gbs = var._oci_instance.shape.memory_in_gbs
    ocpus         = var._oci_instance.shape.ocpus
  }

  create_vnic_details {
    subnet_id        = oci_core_subnet.subnet.id
    assign_public_ip = true
    nsg_ids          = []
  }

  metadata = {
    ssh_authorized_keys = tls_private_key.instance_ssh.public_key_openssh
    user_data = base64encode(templatefile("${path.module}/templatefile/user_data.sh", {
      source_repo_url       = var.source_repo_url
      viewer_ssh_public_key = var.viewer_ssh_public_key
      executor_ssh_cidr     = var.executor_ssh_cidr
      viewer_ssh_cidr       = var.viewer_ssh_cidr
      source_commit_sha     = var.source_commit_sha
    }))
  }
}

resource "terraform_data" "ai_maintenance_configure" {
  count      = local.ai_maintenance_count
  depends_on = [null_resource.cluster, oci_identity_policy.ai_maintenance_key_create]

  triggers_replace = {
    instance = oci_core_instance.controller.id
    endpoint = local.host
    project  = oci_generative_ai_project.ai_maintenance[0].id
    revision = local.ai_maintenance_revision
  }

  connection {
    type        = "ssh"
    host        = local.host
    user        = local.controller_username
    private_key = tls_private_key.ssh.private_key_pem
    agent       = false
    timeout     = "15m"
  }

  provisioner "remote-exec" {
    inline = ["install -d -m 0700 /home/${local.controller_username}/ai-maintenance-provision/roles"]
  }

  provisioner "file" {
    source      = "${path.module}/playbooks/ai-cluster-maintenance.yml"
    destination = "/home/${local.controller_username}/ai-maintenance-provision/site.yml"
  }

  provisioner "file" {
    source      = "${path.module}/${local.ai_maintenance_role}"
    destination = "/home/${local.controller_username}/ai-maintenance-provision/roles/"
  }

  provisioner "file" {
    content = jsonencode({
      ai_maintenance_enabled     = true
      ai_maintenance_operator    = local.controller_username
      ai_maintenance_region      = local.ai_maintenance_region
      ai_maintenance_project     = oci_generative_ai_project.ai_maintenance[0].id
      ai_maintenance_compartment = var.targetCompartment
      ai_maintenance_key_name    = local.ai_maintenance_key_name
    })
    destination = "/home/${local.controller_username}/ai-maintenance-provision/settings.json"
  }

  provisioner "remote-exec" {
    inline = [
      "set -eu",
      "cd /home/${local.controller_username}/ai-maintenance-provision",
      "PATH=/usr/local/bin:$PATH ansible-playbook -i localhost, site.yml -e @settings.json",
    ]
  }
}


# Apply succeeds only after IAM propagation and a synthetic Grok 4.7 request
# through the same launcher and sandbox used by Controller operators.
resource "terraform_data" "ai_maintenance_verify" {
  count      = local.ai_maintenance_count
  depends_on = [oci_identity_policy.ai_maintenance_inference]

  triggers_replace = {
    configuration = terraform_data.ai_maintenance_configure[0].id
    key           = local.ai_maintenance_key_id
  }

  connection {
    type        = "ssh"
    host        = local.host
    user        = local.controller_username
    private_key = tls_private_key.ssh.private_key_pem
    agent       = false
    timeout     = "15m"
  }

  provisioner "remote-exec" {
    inline = [
      "set -eu",
      "cd /home/${local.controller_username}/ai-maintenance-provision",
      "PATH=/usr/local/bin:$PATH ansible-playbook -i localhost, site.yml -e @settings.json --tags ai_maintenance_verify",
    ]
  }
}

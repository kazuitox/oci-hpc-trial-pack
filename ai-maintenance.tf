variable "enable_ai_cluster_maintenance" {
  type    = bool
  default = false
}

locals {
  ai_maintenance_region = "us-chicago-1"
  ai_maintenance_name   = "${local.cluster_name}-ai-health"
  ai_maintenance_count  = var.enable_ai_cluster_maintenance ? 1 : 0
  ai_maintenance_role   = "playbooks/roles/ai-cluster-maintenance"
  ai_maintenance_files = concat(
    ["playbooks/ai-cluster-maintenance.yml"],
    [for filename in fileset(path.module, "${local.ai_maintenance_role}/**") : filename]
  )
  ai_maintenance_revision = sha256(jsonencode({
    for filename in local.ai_maintenance_files : filename => filesha256("${path.module}/${filename}")
  }))
}

data "oci_identity_region_subscriptions" "ai_maintenance" {
  count      = local.ai_maintenance_count
  tenancy_id = var.tenancy_ocid
}

resource "terraform_data" "ai_maintenance_requirements" {
  count = local.ai_maintenance_count

  lifecycle {
    precondition {
      condition = anytrue([
        for subscription in data.oci_identity_region_subscriptions.ai_maintenance[0].region_subscriptions :
        subscription.region_name == local.ai_maintenance_region && subscription.state == "READY"
      ])
      error_message = "Grok 4.7 を使うにはテナンシで Chicago (us-chicago-1) リージョンをサブスクライブし、READY になるまで待ってください。"
    }
    precondition {
      condition     = var.slurm && var.configure
      error_message = "AI クラスタメンテナンスには Slurm とクラスタの自動構成 (configure) が必要です。"
    }
  }
}

resource "oci_generative_ai_project" "ai_maintenance" {
  count          = local.ai_maintenance_count
  depends_on     = [terraform_data.ai_maintenance_requirements]
  provider       = oci.ai_maintenance
  compartment_id = var.targetCompartment
  display_name   = local.ai_maintenance_name
}

locals {
  ai_maintenance_key_name = var.enable_ai_cluster_maintenance ? "hpc-grok-${substr(sha256("${oci_generative_ai_project.ai_maintenance[0].id}:${oci_core_instance.controller.id}"), 0, 24)}" : ""
  ai_maintenance_iam_name = "hpc-grok-${substr(sha256(tls_private_key.ssh.public_key_openssh), 0, 16)}"
}

resource "oci_identity_policy" "ai_maintenance_key_create" {
  count          = local.ai_maintenance_count
  provider       = oci.home
  compartment_id = var.targetCompartment
  name           = "${local.ai_maintenance_iam_name}-create"
  description    = "Allow the primary HPC Controller to provision its Generative AI key."
  statements = [
    "Allow any-user to {GENERATIVE_AI_APIKEY_CREATE, GENERATIVE_AI_APIKEY_INSPECT} in compartment id ${var.targetCompartment} where request.instance.id = '${oci_core_instance.controller.id}'",
  ]
}

data "oci_generative_ai_apikeys" "ai_maintenance" {
  count          = local.ai_maintenance_count
  provider       = oci.ai_maintenance
  compartment_id = var.targetCompartment
  display_name   = local.ai_maintenance_key_name
  depends_on     = [terraform_data.ai_maintenance_configure]
}

locals {
  ai_maintenance_key_ids = var.enable_ai_cluster_maintenance ? [
    for key in data.oci_generative_ai_apikeys.ai_maintenance[0].api_key_collection[0].items :
    key.id if key.display_name == local.ai_maintenance_key_name
  ] : []
  ai_maintenance_key_id = length(local.ai_maintenance_key_ids) == 1 ? local.ai_maintenance_key_ids[0] : null
}

resource "oci_identity_policy" "ai_maintenance_inference" {
  count          = local.ai_maintenance_count
  provider       = oci.home
  compartment_id = var.targetCompartment
  name           = "${local.ai_maintenance_iam_name}-inference"
  description    = "Authorize the dedicated API key for Responses and the Controller for its renewal."
  statements = [
    "Allow any-user to manage generative-ai-response in compartment id ${var.targetCompartment} where all {request.principal.type = 'generativeaiapikey', request.principal.id = '${coalesce(local.ai_maintenance_key_id, "missing")}'}",
    "Allow any-user to manage generative-ai-apikey in compartment id ${var.targetCompartment} where all {request.instance.id = '${oci_core_instance.controller.id}', target.resource.id = '${coalesce(local.ai_maintenance_key_id, "missing")}', request.operation = 'RenewApiKey'}",
  ]

  lifecycle {
    precondition {
      condition     = local.ai_maintenance_key_id != null
      error_message = "Grok Build 専用の OCI Generative AI API キーを一意に確認できません。"
    }
  }
}

output "ai_maintenance_api_key_id" {
  description = "Chicago Generative AI API key metadata for rotation or cleanup."
  value       = local.ai_maintenance_key_id
}

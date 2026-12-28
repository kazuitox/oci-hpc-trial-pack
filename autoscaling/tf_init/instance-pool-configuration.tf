locals {
  pool_volume_config = tobool(var.use_local_block_volume) ? jsonencode({
    size  = tonumber(var.local_block_volume_size)
    vpus  = tonumber(split(".", var.local_block_volume_performance)[0])
    mount = var.local_block_volume_mount_point
  }) : ""

  pool_ownership = fileexists(".pool-generation") ? {
    "oci_hpc_autoscaling_deployment" = var.slurm_notification_deployment_id
    "oci_hpc_pool_generation"        = trimspace(file(".pool-generation"))
    "parent_cluster"                 = local.cluster_name
  } : {}
}

resource "oci_core_instance_configuration" "instance_pool_configuration" {
  count          = var.cluster_network ? 0 : 1
  depends_on     = [oci_core_app_catalog_subscription.mp_image_subscription]
  compartment_id = var.targetCompartment
  display_name   = local.cluster_name
  freeform_tags  = local.pool_ownership

  instance_details {
    instance_type = "compute"

    dynamic "block_volumes" {
      for_each = tobool(var.use_local_block_volume) ? [1] : []
      content {
        attach_details {
          type         = "iscsi"
          device       = "/dev/oracleoci/oraclevdc"
          display_name = "${local.cluster_name}-local-scratch-attachment"
          is_read_only = false
          is_shareable = false
          use_chap     = false
        }

        create_details {
          availability_domain = var.ad
          compartment_id      = var.targetCompartment
          display_name        = "${local.cluster_name}-local-scratch"
          size_in_gbs         = tonumber(var.local_block_volume_size)
          vpus_per_gb         = tonumber(split(".", var.local_block_volume_performance)[0])

          freeform_tags = {
            "cluster_name"          = local.cluster_name
            "parent_cluster"        = local.cluster_name
            "oci_hpc_local_scratch" = "true"
          }
        }
      }
    }

    launch_details {
      availability_domain = var.ad
      compartment_id      = var.targetCompartment
      create_vnic_details {
      }
      display_name = local.cluster_name
      defined_tags = local.user_cost_tags
      # Pool generation and three OCI keys bring the total to 6 or 7.
      # No volume key means disabled.
      freeform_tags = merge(
        {
          "parent_cluster"                 = local.cluster_name
          "oci_hpc_autoscaling_deployment" = var.slurm_notification_deployment_id
        },
        local.pool_volume_config != "" ? {
          "oci_hpc_local_block_volume_config" = local.pool_volume_config
        } : {}
      )
      metadata = {
        # TODO: add user key to the authorized_keys
        ssh_authorized_keys = file("/home/${var.controller_username}/.ssh/id_rsa.pub")
        user_data           = base64encode(data.template_file.config.rendered)
      }
      instance_options {
        # Assurance can deny even display-name updates while IMDSv1 is enabled.
        are_legacy_imds_endpoints_disabled = true
      }
      agent_config {

        are_all_plugins_disabled = false
        is_management_disabled   = true
        is_monitoring_disabled   = false

        plugins_config {
          desired_state = "DISABLED"
          name          = "OS Management Service Agent"
        }
        dynamic "plugins_config" {
          for_each = tobool(var.use_local_block_volume) ? [1] : []
          content {
            name          = "Block Volume Management"
            desired_state = "ENABLED"
          }
        }
        dynamic "plugins_config" {
          for_each = length(regexall(".*GPU.*", var.instance_pool_shape)) > 0 ? ["ENABLED"] : ["DISABLED"]
          content {
            name          = "Compute RDMA GPU Monitoring"
            desired_state = plugins_config.value
          }
        }
      }
      shape = var.instance_pool_shape

      dynamic "shape_config" {
        for_each = local.is_instance_pool_flex_shape
        content {
          ocpus         = shape_config.value
          memory_in_gbs = var.instance_pool_custom_memory ? var.instance_pool_memory : 16 * shape_config.value
        }
      }
      dynamic "platform_config" {
        for_each = local.instance_pool_vm_platform_config
        content {
          type                                 = platform_config.value
          is_symmetric_multi_threading_enabled = tobool(var.hyperthreading)
        }
      }

      dynamic "platform_config" {
        for_each = var.BIOS && !local.instance_pool_is_vm ? range(1) : []
        content {
          type                                           = local.platform_type
          are_virtual_instructions_enabled               = var.virt_instr
          is_access_control_service_enabled              = var.access_ctrl
          is_input_output_memory_management_unit_enabled = var.IOMMU
          is_symmetric_multi_threading_enabled           = var.SMT
          numa_nodes_per_socket                          = var.numa_nodes_per_socket == "Default" ? (local.platform_type == "GENERIC_BM" ? "NPS1" : "NPS4") : var.numa_nodes_per_socket
          percentage_of_cores_enabled                    = var.percentage_of_cores_enabled == "Default" ? 100 : tonumber(var.percentage_of_cores_enabled)
        }
      }
      source_details {
        source_type             = "image"
        boot_volume_size_in_gbs = var.boot_volume_size
        image_id                = local.instance_pool_image
      }
      launch_options {
        network_type = length(regexall("^VM\\..*\\.Ax\\.", var.instance_pool_shape)) > 0 ? "PARAVIRTUALIZED" : "VFIO"
      }
    }
  }

  source = "NONE"

  lifecycle {
    # A configuration still referenced by a pool cannot be deleted.
    create_before_destroy = true

    precondition {
      condition     = length(local.pool_volume_config) <= 256
      error_message = "Local Block Volume configuration exceeds the 256-character OCI tag limit."
    }

    precondition {
      condition     = local.instance_pool_vm_hyperthreading_valid
      error_message = "Shape ${var.instance_pool_shape} in ${var.ad} cannot use hyperthreading=${var.hyperthreading}. VM HT control is supported only on AMD VM shapes with the requested SMT capability. Intel VM HT Off is unsupported; HT Off cannot fall back to the shape default."
    }
  }
}

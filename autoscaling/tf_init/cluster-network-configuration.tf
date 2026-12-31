resource "oci_core_instance_configuration" "cluster-network-instance_configuration" {
  count          = (!var.compute_cluster) && var.cluster_network ? 1 : 0
  depends_on     = [oci_core_app_catalog_subscription.mp_image_subscription]
  compartment_id = var.targetCompartment
  display_name   = local.cluster_name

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
      instance_options {
        are_legacy_imds_endpoints_disabled = true
      }
      availability_domain = var.ad
      compartment_id      = var.targetCompartment
      create_vnic_details {
      }
      display_name = local.cluster_name
      defined_tags = local.user_cost_tags
      freeform_tags = {
        "cluster_name"                     = local.cluster_name
        "parent_cluster"                   = local.cluster_name
        "oci_hpc_autoscaling_deployment"   = var.slurm_notification_deployment_id
        "oci_hpc_local_block_volume"       = tostring(tobool(var.use_local_block_volume))
        "oci_hpc_local_block_volume_size"  = tostring(tonumber(var.local_block_volume_size))
        "oci_hpc_local_block_volume_vpus"  = tostring(tonumber(split(".", var.local_block_volume_performance)[0]))
        "oci_hpc_local_block_volume_mount" = var.local_block_volume_mount_point
      }
      metadata = {
        # TODO: add user key to the authorized_keys
        ssh_authorized_keys = file("/home/${var.controller_username}/.ssh/id_rsa.pub")
        user_data           = base64encode(data.template_file.config.rendered)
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

          for_each = var.use_compute_agent ? ["ENABLED"] : ["DISABLED"]
          content {
            name          = "Compute HPC RDMA Authentication"
            desired_state = plugins_config.value
          }
        }
        dynamic "plugins_config" {
          for_each = var.use_compute_agent ? ["ENABLED"] : ["DISABLED"]
          content {
            name          = "Compute HPC RDMA Auto-Configuration"
            desired_state = plugins_config.value
          }
        }
        dynamic "plugins_config" {
          for_each = length(regexall(".*GPU.*", var.cluster_network_shape)) > 0 ? ["ENABLED"] : ["DISABLED"]
          content {
            name          = "Compute RDMA GPU Monitoring"
            desired_state = plugins_config.value
          }
        }
      }
      dynamic "platform_config" {
        for_each = var.BIOS ? range(1) : []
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
      shape = var.cluster_network_shape
      source_details {
        source_type             = "image"
        boot_volume_size_in_gbs = var.boot_volume_size
        image_id                = local.cluster_network_image
      }
    }
  }

  source = "NONE"

  lifecycle {
    # Pools must switch to the new launch tags before the old configuration is removed.
    create_before_destroy = true
  }
}

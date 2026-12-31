variable "autoscaling_failure_threshold" {
  type        = number
  default     = 3
  description = "Stop automatic cluster creation after this many consecutive failures; 0 disables the guard."

  validation {
    condition     = var.autoscaling_failure_threshold >= 0 && floor(var.autoscaling_failure_threshold) == var.autoscaling_failure_threshold
    error_message = "autoscaling_failure_threshold must be a nonnegative integer."
  }
}

locals {
  # git archive expands SOURCE_REVISION. Plain ZIPs can supply a revision
  # during packaging; never infer a commit from a release number.
  autoscaling_revision = trimspace(file("${path.module}/conf/SOURCE_REVISION"))
  autoscaling_files = [
    "bin/install_autoscaling_scheduler.sh", "bin/autoscaling_instance_monitor.py",
    "bin/autoscaling_requests.py", "bin/autoscaling_guard.py", "bin/create_cluster.sh", "bin/configure_as.sh",
    "bin/delete_cluster.sh", "bin/initial_configure_state.py", "bin/autoscaling_recovery.py",
    "bin/resize.py", "bin/autoscaling_pool_check.py", "bin/autoscaling_failure_notify.py",
    "autoscaling/crontab/autoscale_slurm.sh", "autoscaling/crontab/autoscale_slurm_disable-resize.sh",
    "autoscaling/tf_init/instance-pool.tf", "autoscaling/tf_init/instance-pool-configuration.tf",
    "autoscaling/tf_init/cluster-network-configuration.tf"
  ]
}

# Deploy without re-running cluster setup or changing compute resources.
resource "null_resource" "autoscaling_guard_deploy" {
  count = var.slurm_ha ? 2 : 1
  triggers = {
    controller_id = count.index == 0 ? oci_core_instance.controller.id : oci_core_instance.backup[0].id
    setup_id      = count.index == 0 ? null_resource.cluster.id : null_resource.cluster_backup[0].id
    version       = trimspace(file("${path.module}/conf/VERSION"))
    revision      = can(regex("^[0-9a-f]{40}$", local.autoscaling_revision)) ? local.autoscaling_revision : "unknown"
    helper_hash   = sha256(join("", [for relative_file in local.autoscaling_files : filesha256("${path.module}/${relative_file}")]))
    settings_hash = sha256(jsonencode([var.autoscaling_failure_threshold, local.controller_username]))
  }
  depends_on = [
    null_resource.cluster, null_resource.cluster_backup,
    null_resource.autoscaling_failure_notification_deploy, null_resource.autoscaling_instance_monitor_deploy
  ]
  connection {
    host        = count.index == 0 ? local.host : local.host_backup
    type        = "ssh"
    user        = local.controller_username
    private_key = tls_private_key.ssh.private_key_pem
  }
  provisioner "file" {
    source      = "${path.module}/bin/install_autoscaling_scheduler.sh"
    destination = "/opt/oci-hpc/bin/install_autoscaling_scheduler.sh"
  }
  provisioner "file" {
    source      = "${path.module}/bin/autoscaling_instance_monitor.py"
    destination = "/opt/oci-hpc/bin/autoscaling_instance_monitor.py"
  }
  provisioner "file" {
    source      = "${path.module}/conf/VERSION"
    destination = "/opt/oci-hpc/conf/VERSION"
  }
  provisioner "file" {
    content     = self.triggers.revision
    destination = "/opt/oci-hpc/conf/SOURCE_REVISION"
  }
  provisioner "file" {
    source      = "${path.module}/bin/autoscaling_pool_check.py"
    destination = "/opt/oci-hpc/bin/autoscaling_pool_check.py"
  }
  provisioner "file" {
    source      = "${path.module}/bin/autoscaling_failure_notify.py"
    destination = "/opt/oci-hpc/bin/autoscaling_failure_notify.py"
  }
  # Install the backward-compatible reader before publishing the new tag format.
  provisioner "file" {
    source      = "${path.module}/bin/resize.py"
    destination = "/opt/oci-hpc/bin/resize.py.new"
  }
  provisioner "remote-exec" {
    inline = [
      "chmod 755 /opt/oci-hpc/bin/resize.py.new && mv -f /opt/oci-hpc/bin/resize.py.new /opt/oci-hpc/bin/resize.py"
    ]
  }
  provisioner "file" {
    source      = "${path.module}/autoscaling/tf_init/instance-pool-configuration.tf"
    destination = "/opt/oci-hpc/autoscaling/tf_init/instance-pool-configuration.tf"
  }
  provisioner "file" {
    source      = "${path.module}/autoscaling/tf_init/cluster-network-configuration.tf"
    destination = "/opt/oci-hpc/autoscaling/tf_init/cluster-network-configuration.tf"
  }
  provisioner "file" {
    source      = "${path.module}/autoscaling/tf_init/instance-pool.tf"
    destination = "/opt/oci-hpc/autoscaling/tf_init/instance-pool.tf"
  }
  provisioner "file" {
    source      = "${path.module}/bin/autoscaling_requests.py"
    destination = "/opt/oci-hpc/bin/autoscaling_requests.py"
  }
  provisioner "file" {
    source      = "${path.module}/bin/autoscaling_guard.py"
    destination = "/opt/oci-hpc/bin/autoscaling_guard.py"
  }
  provisioner "file" {
    source      = "${path.module}/bin/autoscaling_recovery.py"
    destination = "/opt/oci-hpc/bin/autoscaling_recovery.py"
  }
  provisioner "file" {
    source      = "${path.module}/bin/initial_configure_state.py"
    destination = "/opt/oci-hpc/bin/initial_configure_state.py"
  }
  provisioner "file" {
    source      = "${path.module}/bin/delete_cluster.sh"
    destination = "/opt/oci-hpc/bin/delete_cluster.sh"
  }
  provisioner "file" {
    source      = "${path.module}/bin/configure_as.sh"
    destination = "/opt/oci-hpc/bin/configure_as.sh"
  }
  provisioner "file" {
    source      = "${path.module}/bin/create_cluster.sh"
    destination = "/opt/oci-hpc/bin/create_cluster.sh"
  }
  provisioner "file" {
    source      = "${path.module}/autoscaling/crontab/autoscale_slurm.sh"
    destination = "/opt/oci-hpc/autoscaling/crontab/autoscale_slurm.sh"
  }
  provisioner "file" {
    source      = "${path.module}/autoscaling/crontab/autoscale_slurm_disable-resize.sh"
    destination = "/opt/oci-hpc/autoscaling/crontab/autoscale_slurm_disable-resize.sh.new"
  }
  provisioner "file" {
    content = jsonencode({
      failure_threshold = var.autoscaling_failure_threshold
      admin_user        = local.controller_username
      state_dir         = "/opt/oci-hpc/autoscaling/guard"
    })
    destination = "/opt/oci-hpc/conf/autoscaling_guard.json"
  }
  provisioner "remote-exec" {
    inline = [
      "set -e",
      "bash /opt/oci-hpc/bin/install_autoscaling_scheduler.sh /opt/oci-hpc ${join(" ", local.autoscaling_files)}",
      "chmod 600 /opt/oci-hpc/conf/autoscaling_guard.json",
      "chmod 755 /opt/oci-hpc/bin/autoscaling_guard.py /opt/oci-hpc/bin/configure_as.sh /opt/oci-hpc/bin/create_cluster.sh /opt/oci-hpc/bin/delete_cluster.sh /opt/oci-hpc/autoscaling/crontab/autoscale_slurm.sh /opt/oci-hpc/autoscaling/crontab/autoscale_slurm_disable-resize.sh",
    ]
  }
}

#!/bin/bash

if [ $# -eq 0 ]
then
  echo "No arguments supplied"
  exit
fi

if [ $EUID -eq 0 ]
then
  echo "Run this script as opc or ubuntu and not as root"
  exit
fi

date=`date -u '+%Y%m%d%H%M'`
start=`date -u +%s`
start_timestamp=`date -u +'%F %T'`
scripts=`realpath $0`
folder=`dirname $scripts`
autoscaling_folder=$folder/../autoscaling
monitoring_folder=$folder/../monitoring
logs_folder=$folder/../logs

is_autoscaling_compute_deployment()
{
  local variables_file=$autoscaling_folder/clusters/$1/variables.tf
  local inventory_file=$autoscaling_folder/clusters/$1/inventory
  [ -f "$variables_file" ] \
    && [ -f "$inventory_file" ] \
    && grep -Eq '^[[:space:]]*cluster_network[[:space:]]*=[[:space:]]*(true|false)[[:space:]]*$' "$inventory_file"
}

# The journal is revalidated under the operation lock on every attempt.
pool_gate() {
  local answer
  answer=$(python3 "$gate" "$1" "$2" "$3") || return 1
  if [[ "$1" == --pool-cleanup && "$answer" == CONTROLLER_ONLY ]]; then
    controller_only=true
  else
    [[ "$answer" == SLURM_CHECK_PASSED ]]
  fi
}

cd "$autoscaling_folder/clusters/$1" || exit 1
# The failed-create caller already holds this same open file description.
if [[ -z "${OCI_HPC_FAILED_BUILD_COUNT:-}" || ! /proc/$$/fd/8 -ef .autoscale-operation.lock ]]; then
  exec 8>.autoscale-operation.lock || exit 1
fi
flock -n 8 || exit 1
cluster_id=`cat cluster_id`
echo $date >> $logs_folder/delete_${cluster_id}.log 2>&1
exec 9>".oci-hpc-resize.lock"
if ! flock -n 9
then
    echo "The cluster is currently being resized; retry deletion after it finishes"
    exit 1
fi
if [ -f "currently_destroying" ] && [[ $2 != FORCE && $2 != RETRY ]]
then 
    echo "The cluster is already being destroyed"
    flock -u 9
    exec 9>&-
    exit 1
else
  gate="$autoscaling_folder/crontab/autoscale_slurm_disable-resize.sh"
  action=""
  case "$2" in
    AUTO) action=--begin-delete ;;
    RETRY) action=--resume-delete ;;
    ABANDONED) action=--recover-build ;;
  esac
  if [[ -n "$action" ]]; then
    if ! verdict=$(python3 "$gate" "$action" "$1" "$3") || [[ "$verdict" != SLURM_CHECK_PASSED ]]; then
      echo "Automatic deletion deferred for $1 ($action)" >&2
      exit 1
    fi
  fi
  # Before inventory exists Terraform cannot have started configure_as.sh.
  # A manual FORCE retains its existing semantics.
  if [[ -n "${OCI_HPC_FAILED_BUILD_COUNT:-}" && -e inventory ]] &&
     ! grep -Eq '^[[:space:]]*slurm[[:space:]]*=[[:space:]]*false[[:space:]]*$' inventory; then
    if ! verdict=$(python3 "$autoscaling_folder/crontab/autoscale_slurm_disable-resize.sh" \
        --fence-failed-build "$1" "$OCI_HPC_FAILED_BUILD_COUNT") || [[ "$verdict" != SLURM_CHECK_PASSED ]]; then
      echo "Automatic cleanup deferred for $1; check Slurm jobs and inventory" >&2
      exit 1
    fi
  fi
  if [[ -n "${OCI_HPC_FAILED_BUILD_COUNT:-}" && -s terraform.tfstate && -f .autoscale-build ]]; then
    if ! verdict=$(python3 "$gate" --record-failed-build "$1" "$OCI_HPC_FAILED_BUILD_COUNT") || [[ "$verdict" != SLURM_CHECK_PASSED ]]; then
      echo "Failed to record automatic cleanup for $1" >&2
      exit 1
    fi
  fi
  echo "$1" > currently_destroying || exit 1
  # Include older pool workspaces without generation tags.
  verify_pool=false
  if [[ -f .pool-generation || -f .pool-started ]] || { [[ -f instance-pool.tf ]] &&
      grep -Eq 'variable "cluster_network".*default[[:space:]]*=[[:space:]]*false' variables.tf &&
      grep -Eq 'variable "compute_cluster".*default[[:space:]]*=[[:space:]]*false' variables.tf; }; then
    verify_pool=true
    trap 'if [[ $? -ne 0 ]]; then python3 "$folder/autoscaling_pool_check.py" failed; fi' EXIT
  fi
  flock -u 9
  exec 9>&-
  if [[ "$2" == ABANDONED || "$2" == RETRY ]]; then
    rm -f currently_building
  fi
  if [ -f $monitoring_folder/activated ]
  then
    source $monitoring_folder/env
    mysql -u $ENV_MYSQL_USER -p$ENV_MYSQL_PASS -e "use $ENV_MYSQL_DATABASE_NAME; UPDATE cluster_log.clusters SET started_deletion='$start_timestamp',state='deleting',deletion_tries=deletion_tries+1 WHERE id='$cluster_id'" >> $logs_folder/delete_${cluster_id}.log 2>&1
  fi
  controller_only=false
  guard_pool=false
  if [[ "$2" == AUTO || "$2" == RETRY ]] && [[ -e .pool-generation || -e .pool-ready || -e .pool-job || -e .pool-replacement.json ]]; then
    guard_pool=true
    pool_gate --pool-cleanup "$1" "$2" || exit 1
  fi
  if [ -f inventory ]
  then
    echo `date -u '+%Y%m%d%H%M'` >> $logs_folder/delete_${cluster_id}.log 2>&1
    if "$controller_only"; then
      echo "INSTANCE_REPLACED $1: skipping Compute SSH, controller cleanup only"
      # The second play removes the cluster hosts block, including delegated
      # login/backup updates. Never run the first play on stale addresses.
      ANSIBLE_HOST_KEY_CHECKING=False timeout 2m ansible-playbook "$folder/../playbooks/destroy.yml" \
        -i "$PWD/inventory" --limit controller -e "force=no" >> "$logs_folder/delete_${cluster_id}.log" 2>&1 || exit 1
      status_initial_deletion=0
    else
      OCI_HPC_ALLOW_DURING_DESTROY=1 $folder/cleanup.sh $1 >> $logs_folder/delete_${cluster_id}.log 2>&1
      status_initial_deletion=$?
    fi
  else
    echo "The inventory file was never created, terraform failed before that step" >> $logs_folder/delete_${cluster_id}.log 2>&1
    status_initial_deletion=0
  fi
  if [ $status_initial_deletion -ne 0 ] && [[ $2 == FORCE ]]
  then
    echo `date -u '+%Y%m%d%H%M'` >> $logs_folder/delete_${cluster_id}.log 2>&1
    OCI_HPC_ALLOW_DURING_DESTROY=1 $folder/cleanup.sh $1 FORCE >> $logs_folder/delete_${cluster_id}.log 2>&1
    status_initial_deletion=$?
  fi
  # Validate controller state before Terraform frees addresses or removes
  # inventory. On failure keep the journal and workspace for bounded retry.
  if [[ -f inventory && ( "$2" == AUTO || "$2" == RETRY ) ]]; then
    if ! verdict=$(python3 "$gate" --finish-slurm "$1" "$2" 2>> "$logs_folder/delete_${cluster_id}.log") ||
       [[ "$verdict" != SLURM_CHECK_PASSED ]]; then
      echo "Slurm cleanup unverified for $1; retaining workspace before destroy" >&2
      exit 1
    fi
  fi
  if [ -f inventory ]
  then
    echo `date -u '+%Y%m%d%H%M'` >> $logs_folder/delete_${cluster_id}.log 2>&1
    OCI_HPC_ALLOW_DURING_DESTROY=1 python3 $folder/resize.py --cluster_name "$1" cleanup_compute_cluster >> $logs_folder/delete_${cluster_id}.log 2>&1
    status_compute_cleanup=$?
    if [ $status_compute_cleanup -ne 0 ]
    then
      echo "Compute name or resource cleanup failed" >> $logs_folder/delete_${cluster_id}.log 2>&1
    fi
  else
    status_compute_cleanup=0
  fi
  if [ $status_compute_cleanup -ne 0 ] && is_autoscaling_compute_deployment "$1"
  then
    echo "Compute name and DNS cleanup failed; Terraform destroy was not started" >> $logs_folder/delete_${cluster_id}.log 2>&1
    [[ -f .autoscale-delete.json ]] || rm -f currently_destroying
    if [ -f $monitoring_folder/activated ]
    then
      mysql -u $ENV_MYSQL_USER -p$ENV_MYSQL_PASS -e "use $ENV_MYSQL_DATABASE_NAME; UPDATE cluster_log.clusters SET started_deletion=NULL,state='running' WHERE id='$cluster_id'" >> $logs_folder/delete_${cluster_id}.log 2>&1
    fi
    exit $status_compute_cleanup
  fi
  i=0
  echo `date -u '+%Y%m%d%H%M'` >> $logs_folder/delete_${cluster_id}.log 2>&1
  if "$guard_pool"; then pool_gate --before-destroy "$1" "$2" || exit 1; fi
  terraform destroy -auto-approve -parallelism 1 >> $logs_folder/delete_${cluster_id}.log 2>&1
  status_terraform_deletion=$?
  while [ $i -lt 5 ] && [ $status_terraform_deletion -ne 0 ]
  do
    indexerror=`tail $logs_folder/delete_${cluster_id}.log -n 25 | grep "Error:" | grep "Invalid index" | wc -l`
    if [ $indexerror -ne 0 ]
    then
        actualSize=`tail $logs_folder/delete_${cluster_id}.log -n 25 | grep "data.oci_core_instance_pool_instances.instance_pool_instances\[0\].instances" | grep "is list of object with" | awk '{print $10}' | tail -n 1`
        if [[ "$actualSize" == "" ]] ; then actualSize=0; fi
        tmp_serial=`cat terraform.tfstate | grep "\"serial\"" | awk '{print $2}'`
        serial=${tmp_serial::-1}
        tmp_size=`cat terraform.tfstate | grep "\"size\"" | awk '{print $2}'`
        size=${tmp_size::-1}
        sed "s~\"serial\": $serial~\"serial\": $((serial+1))~g;s~\"size\": $size~\"size\": ${actualSize}~g" terraform.tfstate > /tmp/$1.tfstate
        terraform state push /tmp/$1.tfstate
        sed "s~variable \"node_count\" { default=\"$size\"~variable \"node_count\" { default=\"$actualSize\"~g" variables.tf > /tmp/$1_variables.tf
        mv /tmp/$1_variables.tf variables.tf
    fi
    if [ $status_compute_cleanup -ne 0 ] && [ -f inventory ]
    then
      echo `date -u '+%Y%m%d%H%M'` >> $logs_folder/delete_${cluster_id}.log 2>&1
      OCI_HPC_ALLOW_DURING_DESTROY=1 python3 $folder/resize.py --cluster_name "$1" cleanup_compute_cluster >> $logs_folder/delete_${cluster_id}.log 2>&1
      status_compute_cleanup=$?
    fi
    echo `date -u '+%Y%m%d%H%M'` >> $logs_folder/delete_${cluster_id}.log 2>&1
    terraform init >> $logs_folder/delete_${cluster_id}.log 2>&1
    if "$guard_pool"; then pool_gate --before-destroy "$1" "$2" || exit 1; fi
    terraform destroy -auto-approve >> $logs_folder/delete_${cluster_id}.log 2>&1
    status_terraform_deletion=$?
    ((i++))
    if [ $status_terraform_deletion -eq 0 ]; then
      break
    fi
    sleep 120
  done 
  if [ $status_compute_cleanup -ne 0 ] && [ -f inventory ]
  then
    echo `date -u '+%Y%m%d%H%M'` >> $logs_folder/delete_${cluster_id}.log 2>&1
    OCI_HPC_ALLOW_DURING_DESTROY=1 python3 $folder/resize.py --cluster_name "$1" cleanup_compute_cluster >> $logs_folder/delete_${cluster_id}.log 2>&1
    status_compute_cleanup=$?
  fi
  end=`date -u +%s`
  end_timestamp=`date -u +'%F %T'`
  runtime=$((end-start))
  if [ $status_initial_deletion -ne 0 ] 
  then
    echo "ANSIBLE initial cleanup has failed. This may have been resolved in the retry" >> $logs_folder/delete_${cluster_id}.log 2>&1
    if [ -f $monitoring_folder/activated ]
    then
      mysql -u $ENV_MYSQL_USER -p$ENV_MYSQL_PASS -e "use $ENV_MYSQL_DATABASE_NAME; INSERT INTO cluster_log.errors_timeserie (cluster_id,state,error_log,error_type,created_on_m) VALUES ('$cluster_id','deletion','$logs_folder/delete_${cluster_id}.log','Ansible Cleanup may not have finished properly `tail $logs_folder/delete_${cluster_id}.log | grep Error`','$end_timestamp');" >> $logs_folder/delete_${cluster_id}.log 2>&1
    fi
  fi
  if [ $status_compute_cleanup -ne 0 ]
  then
    echo "Compute name or resource cleanup failed before Terraform destroy" >> $logs_folder/delete_${cluster_id}.log 2>&1
  fi
  if [ $status_terraform_deletion -eq 0 ] && [ $status_compute_cleanup -eq 0 ]
  then
    if [[ "$verify_pool" == true ]]; then
      trap - EXIT
      if ! python3 "$folder/autoscaling_pool_check.py" verify >> "$logs_folder/delete_${cluster_id}.log" 2>&1; then
        echo "OCI cleanup unverified for $1; retaining workspace" >&2
        [[ -f .autoscale-delete.json ]] || rm -f currently_destroying
        exit 1
      fi
    fi
    echo "Successfully deleted cluster $1 in $runtime seconds"
    if [ -f $monitoring_folder/activated ]
    then
      mysql -u $ENV_MYSQL_USER -p$ENV_MYSQL_PASS -e "use $ENV_MYSQL_DATABASE_NAME; UPDATE cluster_log.clusters SET deleted='$end_timestamp',state='deleted',deletion_time=SEC_TO_TIME($runtime),deletion_log='$logs_folder/delete_${cluster_id}.log',deletion_tries=deletion_tries+1 WHERE id='$cluster_id'" >> $logs_folder/delete_${cluster_id}.log 2>&1
      mysql -u $ENV_MYSQL_USER -p$ENV_MYSQL_PASS -e "use $ENV_MYSQL_DATABASE_NAME; UPDATE cluster_log.nodes SET started_deletion='$start_timestamp',deleted='$end_timestamp',state='deleted' WHERE cluster_id='$cluster_id'" >> $logs_folder/delete_${cluster_id}.log 2>&1
    fi
    if [[ "$2" != AUTO && "$2" != RETRY ]]; then
      nodes=`scontrol show topology $1 2>&1 | grep Nodes | awk '{print $NF}' | sed "s/Nodes=//"`
      if [[ `echo $nodes | wc -w` > 0 ]]
      then
          for node in `scontrol show hostname $nodes 2>&1`
          do
              echo "Cleaning up node " $node
              /opt/oci-hpc/bin/resize.sh remove_unreachable --nodes $node --quiet
          done
      fi
    fi
    cd
    rm -rf $autoscaling_folder/clusters/$1 | tee -a $logs_folder/delete_${cluster_id}.log 2>&1
    exit 0
  else
    echo "Could not fully delete cluster $1 (Terraform status: $status_terraform_deletion, compute cleanup status: $status_compute_cleanup, Time: $runtime seconds)"
    [[ -f .autoscale-delete.json ]] || rm -f currently_destroying
    if [ -f $monitoring_folder/activated ]
    then
      mysql -u $ENV_MYSQL_USER -p$ENV_MYSQL_PASS -e "use $ENV_MYSQL_DATABASE_NAME; INSERT INTO cluster_log.errors_timeserie (cluster_id,state,error_log,error_type,created_on_m) VALUES ('$cluster_id','deletion','$logs_folder/delete_${cluster_id}.log','`tail $logs_folder/delete_${cluster_id}.log | grep Error`','$end_timestamp');" >> $logs_folder/delete_${cluster_id}.log 2>&1
      mysql -u $ENV_MYSQL_USER -p$ENV_MYSQL_PASS -e "use $ENV_MYSQL_DATABASE_NAME; UPDATE cluster_log.clusters SET started_deletion=NULL,state='running' WHERE id='$cluster_id'" >> $logs_folder/delete_${cluster_id}.log 2>&1
    fi
    if [ $status_terraform_deletion -ne 0 ]
    then
      exit $status_terraform_deletion
    fi
    exit $status_compute_cleanup
  fi
fi

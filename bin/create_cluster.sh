#!/bin/bash
if [ $# -eq 0 ] || [ $# -eq 1 ]
then
  echo "No enough arguments supplied, please supply number of nodes, cluster name, instance type, queue name, trigger Job ID and optional initial user tag value"
  echo "To avoid deleting clusters if an error occurs. Add -DEBUG as last argument"
  exit 1
fi

# --- debug 判定（従来通り） ---
if [ "${@: -1}" == "-DEBUG" ]
then
  debug=1
else
  debug=0
fi

if [ $EUID -eq 0 ]
then
  echo "Run this script as opc or ubuntu and not as root"
  exit 1
fi

date=`date '+%Y%m%d%H%M'`
scripts=`realpath $0`
folder=`dirname $scripts`
autoscaling_folder=$folder/../autoscaling
monitoring_folder=$folder/../monitoring
conf_folder=$folder/../conf
logs_folder=$folder/../logs
queues_conf=$conf_folder/queues.conf

# Never copy into an existing (possibly recovering) Terraform workspace.
mkdir "$autoscaling_folder/clusters/$2" || exit 1
cd "$autoscaling_folder/clusters/$2" || exit 1
exec 8>.autoscale-operation.lock || exit 1
flock -n 8 || exit 1
cp -R "$autoscaling_folder/tf_init/." . || exit 1
touch .before-first-apply .before-configure || exit 1

# --- queues.conf から各種設定値を取得 ---
shape=`yq eval ".queues.[] | select(.name == \"$4\") | .instance_types.[] | select(.name == \"$3\") | .shape " $queues_conf`
cluster_network=`yq eval ".queues.[] | select(.name == \"$4\") | .instance_types.[] | select(.name == \"$3\") | .cluster_network " $queues_conf`
compute_cluster=`yq eval ".queues.[] | select(.name == \"$4\") | .instance_types.[] | select(.name == \"$3\") | .compute_cluster " $queues_conf`
targetCompartment=`yq eval ".queues.[] | select(.name == \"$4\") | .instance_types.[] | select(.name == \"$3\") | .targetCompartment " $queues_conf`
ADNames=`yq eval ".queues.[] | select(.name == \"$4\") | .instance_types.[] | select(.name == \"$3\") | .ad " $queues_conf`
boot_volume_size=`yq eval ".queues.[] | select(.name == \"$4\") | .instance_types.[] | select(.name == \"$3\") | .boot_volume_size " $queues_conf`
use_marketplace_image=`yq eval ".queues.[] | select(.name == \"$4\") | .instance_types.[] | select(.name == \"$3\") | .use_marketplace_image " $queues_conf`
image=`yq eval ".queues.[] | select(.name == \"$4\") | .instance_types.[] | select(.name == \"$3\") | .image " $queues_conf`
instance_pool_ocpus=`yq eval ".queues.[] | select(.name == \"$4\") | .instance_types.[] | select(.name == \"$3\") | .instance_pool_ocpus " $queues_conf`
instance_pool_memory=`yq eval ".queues.[] | select(.name == \"$4\") | .instance_types.[] | select(.name == \"$3\") | .instance_pool_memory " $queues_conf`
instance_pool_custom_memory=`yq eval ".queues.[] | select(.name == \"$4\") | .instance_types.[] | select(.name == \"$3\") | .instance_pool_custom_memory " $queues_conf`
marketplace_listing=`yq eval ".queues.[] | select(.name == \"$4\") | .instance_types.[] | select(.name == \"$3\") | .marketplace_listing " $queues_conf`
hyperthreading=`yq eval ".queues.[] | select(.name == \"$4\") | .instance_types.[] | select(.name == \"$3\") | .hyperthreading " $queues_conf`
region=`yq eval ".queues.[] | select(.name == \"$4\") | .instance_types.[] | select(.name == \"$3\") | .region " $queues_conf`
private_subnet=`yq eval ".queues.[] | select(.name == \"$4\") | .instance_types.[] | select(.name == \"$3\") | .private_subnet " $queues_conf`
private_subnet_id=`yq eval ".queues.[] | select(.name == \"$4\") | .instance_types.[] | select(.name == \"$3\") | .private_subnet_id " $queues_conf`
use_local_block_volume=`yq eval ".queues.[] | select(.name == \"$4\") | .instance_types.[] | select(.name == \"$3\") | .use_local_block_volume // false" $queues_conf`
local_block_volume_size=`yq eval ".queues.[] | select(.name == \"$4\") | .instance_types.[] | select(.name == \"$3\") | .local_block_volume_size // 1000" $queues_conf`
local_block_volume_performance=`yq eval ".queues.[] | select(.name == \"$4\") | .instance_types.[] | select(.name == \"$3\") | .local_block_volume_performance // \"10. Balanced performance\"" $queues_conf`
local_block_volume_mount_point=`yq eval ".queues.[] | select(.name == \"$4\") | .instance_types.[] | select(.name == \"$3\") | .local_block_volume_mount_point // \"/scratch\"" $queues_conf`

cli_tags=""
if [ $debug -eq 1 ]; then
  if [ "${6-}" != "-DEBUG" ]; then
    cli_tags="${6-}"
  fi
else
  cli_tags="${6-}"
fi

# 2) queues.conf から取得（マルチドキュメント対応：EMPTY を除外し最初の行だけ取る）
q_tags="$(yq e '.queues[] | select(.name=="'"$4"'").tags // "EMPTY"' "$queues_conf" | grep -v '^EMPTY$' | head -n1)"
if [ -z "$q_tags" ]; then
  q_tags="$(yq e '.queues[] | select(.name=="'"$4"'") | .instance_types[]? | select(.name=="'"$3"'").tags // "EMPTY"' "$queues_conf" | grep -v '^EMPTY$' | head -n1)"
fi

# 3) 最終決定
if [ -n "$cli_tags" ]; then
  tags="$cli_tags"
elif [ -n "$q_tags" ]; then
  tags="$q_tags"
else
  tags="Management"
fi

# sed 安全化
esc_tags="$(printf '%s' "$tags" | sed -e 's/[~&]/\\&/g')"
esc_local_block_volume_performance="$(printf '%s' "$local_block_volume_performance" | sed -e 's/[~&]/\\&/g')"
esc_local_block_volume_mount_point="$(printf '%s' "$local_block_volume_mount_point" | sed -e 's/[~&]/\\&/g')"

if [ "$shape" == "" ]
then
  echo "There wan't an instance type with name $3 in the queue $4 defined in the file $queues_conf"
  echo "Please fix it and rerun /opt/oci-hpc/bin.slurm_config.sh"
  rm -rf $autoscaling_folder/clusters/$2
  exit 1
fi

if [[ "$use_local_block_volume" != "true" && "$use_local_block_volume" != "false" ]]
then
  echo "use_local_block_volume must be true or false for instance type $3 in queue $4"
  rm -rf "$autoscaling_folder/clusters/$2"
  exit 1
fi

if ! [[ "$local_block_volume_size" =~ ^[0-9]+$ ]] || [ "$local_block_volume_size" -lt 50 ]
then
  echo "local_block_volume_size must be an integer of at least 50 GB for instance type $3 in queue $4"
  rm -rf "$autoscaling_folder/clusters/$2"
  exit 1
fi

case "$local_block_volume_performance" in
  "0.  Lower performance"|"10. Balanced performance"|"20. High Performance") ;;
  *)
    echo "local_block_volume_performance has an unsupported value for instance type $3 in queue $4"
    rm -rf "$autoscaling_folder/clusters/$2"
    exit 1
    ;;
esac

if ! [[ "$local_block_volume_mount_point" =~ ^/[A-Za-z0-9._/-]+$ ]] || [ "$local_block_volume_mount_point" = "/" ] || [[ "$local_block_volume_mount_point" == *"//"* ]] || [[ "$local_block_volume_mount_point" =~ (^|/)\.\.?($|/) ]]
then
  echo "local_block_volume_mount_point must be a canonical absolute path other than / for instance type $3 in queue $4"
  rm -rf "$autoscaling_folder/clusters/$2"
  exit 1
fi

if [ "${#local_block_volume_mount_point}" -gt 200 ]
then
  echo "local_block_volume_mount_point must be at most 200 characters for instance type $3 in queue $4"
  rm -rf "$autoscaling_folder/clusters/$2"
  exit 1
fi

normalized_local_block_volume_mount_point="${local_block_volume_mount_point%/}"
for reserved_local_block_volume_path in /mnt/localdisk /nfs/scratch /nfs/cluster /mnt/localdisk/nfs /home /share
do
  if [ "$normalized_local_block_volume_mount_point" = "$reserved_local_block_volume_path" ] || [[ "$normalized_local_block_volume_mount_point" == "$reserved_local_block_volume_path/"* ]] || [[ "$reserved_local_block_volume_path" == "$normalized_local_block_volume_mount_point/"* ]]
  then
    echo "local_block_volume_mount_point conflicts with reserved path $reserved_local_block_volume_path for instance type $3 in queue $4"
    rm -rf "$autoscaling_folder/clusters/$2"
    exit 1
  fi
done

status=1
for ADName in $ADNames
do

  # Only retry another AD while all candidate nodes are still FUTURE.
  if [ -e inventory ] && ! grep -Eq '^[[:space:]]*slurm[[:space:]]*=[[:space:]]*false[[:space:]]*$' inventory; then
    verdict=$(python3 "$autoscaling_folder/crontab/autoscale_slurm_disable-resize.sh" --check-ad-retry "$2" "$1") || break
    [[ "$verdict" == SLURM_CHECK_PASSED ]] || break
  fi
  echo "$2_${date}" > cluster_id || exit 1
  echo "$3 $4" > cluster_options || exit 1
  if [[ "$debug" == 0 && "${OCI_HPC_AUTOMATIC_CREATE:-}" == 1 ]]; then
    cp cluster_id .autoscale-build || exit 1
  fi

  # variables.tf へ置換（##TAGS## は esc_tags を使用）
  sed "s~##NODES##~$1~g;s~##NAME##~$2~g;s~##SHAPE##~$shape~g;s~##CN##~$cluster_network~g;s~##QUEUE##~${4}~g;s~##COMP##~${targetCompartment}~g;s~##AD##~${ADName}~g;s~##BOOT##~${boot_volume_size}~g;s~##USE_LOCAL_BLOCK_VOLUME##~${use_local_block_volume}~g;s~##LOCAL_BLOCK_VOLUME_SIZE##~${local_block_volume_size}~g;s~##LOCAL_BLOCK_VOLUME_PERFORMANCE##~${esc_local_block_volume_performance}~g;s~##LOCAL_BLOCK_VOLUME_MOUNT_POINT##~${esc_local_block_volume_mount_point}~g;s~##USEMP##~${use_marketplace_image}~g;s~##IMAGE##~${image}~g;s~##OCPU##~${instance_pool_ocpus}~g;s~##MEM##~${instance_pool_memory}~g;s~##CUSTOM_MEM##~${instance_pool_custom_memory}~g;s~##MP_LIST##~${marketplace_listing}~g;s~##HT##~${hyperthreading}~g;s~##INST_TYPE##~$3~g;s~##TAGS##~${esc_tags}~g;s~##REGION##~${region}~g;s~##PRIVATE_SUBNET_ID##~${private_subnet_id}~g;s~##PRIVATE_SUBNET##~${private_subnet}~g;s~##CC##~$compute_cluster~g" $conf_folder/variables.tf > variables.tf

  echo "Started to build $2"
  start=`date -u +%s`
  start_timestamp=`date -u +'%F %T'`
  echo "$1 $3 $4" > .building.tmp && mv .building.tmp currently_building || exit 1
  if [ -f $monitoring_folder/activated ]
  then
    source $monitoring_folder/env
    mysql -u $ENV_MYSQL_USER -p$ENV_MYSQL_PASS -e "use $ENV_MYSQL_DATABASE_NAME; INSERT INTO cluster_log.clusters (id,creation_log,nodes,trigger_job_id,class_name,shape,CN,cpu_per_node,cluster_name,state,started_creation) VALUES ('$2_${date}','create_$2_${date}.log','$1','$5','$4','$shape',$cluster_network,36,'$2','creating','$start_timestamp');" >> $logs_folder/create_$2_${date}.log 2>&1
    for i in $(eval echo "{1..$1}"); do
      mysql -u $ENV_MYSQL_USER -p$ENV_MYSQL_PASS -e "use $ENV_MYSQL_DATABASE_NAME; INSERT INTO cluster_log.nodes (cluster_id,cluster_index,cpus,started_creation,state,class_name,shape) VALUES ('$2_${date}',$i,36,'$start_timestamp','provisioning','$4','$shape');" >> $logs_folder/create_$2_${date}.log 2>&1
      succeded=$?
      if [ $succeded -ne 0 ]
      then
        sleep 1
        mysql -u $ENV_MYSQL_USER -p$ENV_MYSQL_PASS -e "use $ENV_MYSQL_DATABASE_NAME; INSERT INTO cluster_log.nodes (cluster_id,cluster_index,cpus,started_creation,state,class_name,shape) VALUES ('$2_${date}',$i,36,'$start_timestamp','provisioning','$4','$shape');" >> $logs_folder/create_$2_${date}.log 2>&1
      fi
    done
  fi

  echo `date -u '+%Y%m%d%H%M'` >> $logs_folder/create_$2_${date}.log 2>&1
  if terraform init >> $logs_folder/create_$2_${date}.log 2>&1
  then
    rm -f .before-first-apply || exit 1
    terraform apply -auto-approve -parallelism 1 >> $logs_folder/create_$2_${date}.log 2>&1
    status=$?
  else
    status=$?
  fi
  end=`date -u +%s`
  end_timestamp=`date -u +'%F %T'`
  runtime=$((end-start))
  if [ $status -eq 0 ]
  then
    echo "Successfully created $2 in $runtime seconds"
    rm currently_building
    if [ -f $monitoring_folder/activated ]
    then
      ocid=`tail $logs_folder/create_$2_${date}.log | grep "cluster_ocid =" | awk '{print $3}'`
      mysql -u $ENV_MYSQL_USER -p$ENV_MYSQL_PASS -e "use $ENV_MYSQL_DATABASE_NAME; UPDATE cluster_log.clusters SET cluster_OCID='${ocid:1:-1}',created='$end_timestamp',state='running',creation_time=SEC_TO_TIME($runtime) WHERE id='$2_${date}';" >> $logs_folder/create_$2_${date}.log 2>&1
      if ! bash "$folder/resize.sh" --cluster_name "$2" --reconcile-monitoring >> $logs_folder/create_$2_${date}.log 2>&1
      then
        echo "Failed to reconcile compute monitoring with final OS hostnames" >> $logs_folder/create_$2_${date}.log
      fi
    fi
    break
  else
    ERROR_MSG=`cat $logs_folder/create_$2_${date}.log | grep Error: | grep -o 'Output.*'`
    if [ "$ERROR_MSG" == "" ]
    then
        ERROR_MSG=`cat $logs_folder/create_$2_${date}.log | grep Error:`
    fi
    # The autoscaling cron may omit the controller user's CLI install directory.
    oci_cli=$(command -v oci)
    if [[ -z "$oci_cli" ]]; then
      for candidate in "$HOME/.local/bin/oci" "$HOME/bin/oci" /usr/local/bin/oci /usr/bin/oci; do
        if [[ -f "$candidate" && -x "$candidate" ]]; then
          oci_cli="$candidate"
          break
        fi
      done
    fi
    inst_pool_work_request_error_messages=""
    cn_work_request_error_messages=""
    if [[ -n "$oci_cli" ]]; then
      compartment_ocid=`curl -sH "Authorization: Bearer Oracle" -L http://169.254.169.254/opc/v2/instance/ | jq -r '.compartmentId // empty'`

      inst_pool_ocid=`"$oci_cli" compute-management instance-pool list --compartment-id "$compartment_ocid"  --auth instance_principal --region "$region" --all --display-name "$2" | jq -r '.data | sort_by(."time-created" | split(".") | .[0] | strptime("%Y-%m-%dT%H:%M:%S")) | .[-1].id // empty'` >> $logs_folder/create_$2_${date}.log 2>&1
      if [[ -n "$inst_pool_ocid" ]]; then
          requestID=`"$oci_cli" work-requests work-request list --compartment-id "$compartment_ocid"  --auth instance_principal --region "$region" --all --resource-id "$inst_pool_ocid" | jq -r '.data | .[] | select(."operation-type"=="LaunchInstancesInPool") | .id'` >> $logs_folder/create_$2_${date}.log 2>&1
          inst_pool_work_request_error_messages=`"$oci_cli" work-requests work-request-error list --work-request-id "$requestID" --auth instance_principal --region "$region" --all | jq -r '.data | .[] | .message '` >> $logs_folder/create_$2_${date}.log 2>&1
      fi
      if [ "$inst_pool_work_request_error_messages" == "" ] && [ "$cluster_network" == "true" ]
      then
          cn_ocid=`"$oci_cli" compute-management cluster-network list --compartment-id "$compartment_ocid"  --auth instance_principal --region "$region" --all --display-name "$2" | jq -r '.data | sort_by(."time-created" | split(".") | .[0] | strptime("%Y-%m-%dT%H:%M:%S")) | .[-1].id // empty'` >> $logs_folder/create_$2_${date}.log 2>&1
          if [[ -n "$cn_ocid" ]]; then
            requestID=`"$oci_cli" work-requests work-request list --compartment-id "$compartment_ocid"  --auth instance_principal --region "$region" --all --resource-id "$cn_ocid" | jq -r '.data | .[] | select(."operation-type"=="CreateClusterNetworkReservation") | .id'` >> $logs_folder/create_$2_${date}.log 2>&1
            cn_work_request_error_messages=`"$oci_cli" work-requests work-request-log-entry list --work-request-id "$requestID" --auth instance_principal --region "$region" --all | jq -r '.data | .[] | .message '` >> $logs_folder/create_$2_${date}.log 2>&1
          fi
      fi
    else
      echo "OCI CLI unavailable; skipping Work Request diagnostics for $2" | tee -a "$logs_folder/create_$2_${date}.log"
    fi
    echo "Could not create $2 with $1 nodes in $runtime seconds"
    echo "$ERROR_MSG $inst_pool_work_request_error_messages $cn_work_request_error_messages" | tee -a  $logs_folder/create_$2_${date}.log 2>&1

    if [ -f $monitoring_folder/activated ]
    then
      mysql -u $ENV_MYSQL_USER -p$ENV_MYSQL_PASS -e "use $ENV_MYSQL_DATABASE_NAME; INSERT INTO cluster_log.errors_timeserie (cluster_id,state,error_log,error_type,nodes,created_on_m,class_name) VALUES ('$2_${date}','creation','$logs_folder/create_$2_${date}.log','$ERROR_MSG $inst_pool_work_request_error_messages $cn_work_request_error_messages','$1','$end_timestamp','$4');" >> $logs_folder/create_$2_${date}.log 2>&1
      mysql -u $ENV_MYSQL_USER -p$ENV_MYSQL_PASS -e "use $ENV_MYSQL_DATABASE_NAME; UPDATE cluster_log.clusters SET state='deleting',creation_error='`tail $logs_folder/create_$2_${date}.log | grep Error`' WHERE id='$2_${date}';" >> $logs_folder/create_$2_${date}.log 2>&1
    fi
  fi
done

if [ $status -ne 0 ]
then
  if [ "$compute_cluster" = "true" ]; then
    failure_mode=compute
  elif [ "$cluster_network" = "true" ]; then
    failure_mode=network
  else
    failure_mode=pool
  fi
  # Queue and attempt details are saved before FORCE cleanup removes the workspace.
  python3 "$folder/autoscaling_failure_notify.py" report \
    --cluster "$2" --queue "$4" --instance-type "$3" --nodes "$1" \
    --job-id "${5-}" --mode "$failure_mode" --started "$start" \
    --log "$logs_folder/create_$2_${date}.log" --workspace "$autoscaling_folder/clusters/$2" \
    >> "$logs_folder/create_$2_${date}.log" 2>&1 || \
    echo "Failed to queue autoscaling failure notification" >> "$logs_folder/create_$2_${date}.log"
  if [ $debug -eq 0 ]
  then
    if OCI_HPC_FAILED_BUILD_COUNT="$1" $folder/delete_cluster.sh $2 FORCE; then
      rm -f currently_building
    elif [[ ! -f .autoscale-build || -f .autoscale-delete.json ]]; then
      rm -f currently_building
    else
      echo "Leaving interrupted build for scheduler review: $2" >&2
    fi
  else
    rm -f currently_building
    echo "The cluster $2 will not be deleted as we are in debug mode"
  fi
fi

# Cleanup and notification results must not mask a failed creation.
exit "$status"

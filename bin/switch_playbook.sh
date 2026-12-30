#!/usr/bin/env bash
# ------------------------------------------------------------
# Switch playbook variant: normal <-> lite  (absolute paths)
# Usage: bash switch_playbook.sh lite
#        bash switch_playbook.sh normal
#        bash switch_playbook.sh image-ol9 INVENTORY [ANSIBLE_OPTIONS...]
# ------------------------------------------------------------
set -euo pipefail

usage() {
  echo "Usage: $0 {lite|normal|image-ol9 INVENTORY [ANSIBLE_OPTIONS...]}" >&2
  exit 1
}

BASE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../playbooks" && pwd)"

if [[ "${1:-}" == image-ol9 ]]; then
  [[ $# -ge 2 ]] || usage
  inventory="$2"
  shift 2
  if [[ ! -f "$inventory" || ! -r "$inventory" ]]; then
    printf 'Image builder inventory file not found or unreadable: %s\n' "$inventory" >&2
    exit 1
  fi

  playbook="$BASE_DIR/build_lite_image_ol9.yml"
  for option in "$@"; do
    case "$option" in
      --syntax-check|--list-tasks|--list-tags|--help|--version)
        exec ansible-playbook -i "$inventory" "$playbook" "$@"
        ;;
    esac
  done

  # Check the resolved hosts, including any --limit, before running tasks.
  host_list="$(ANSIBLE_NOCOLOR=1 ansible-playbook -i "$inventory" "$playbook" "$@" --list-hosts)"
  if ! grep -Eq '^[[:space:]]*hosts \(1\):[[:space:]]*$' <<<"$host_list"; then
    printf 'The [image_builder] group must select exactly one host: %s\n' "$inventory" >&2
    exit 1
  fi

  exec ansible-playbook -i "$inventory" "$playbook" "$@"
fi

[[ $# -eq 1 ]] || usage
mode="$1"
[[ "$mode" == "lite" || "$mode" == "normal" ]] || usage

# normal_file:lite_file pairs (absolute paths)
declare -a PAIRS=(
  "${BASE_DIR}/roles/nfs-server/tasks/el.yml:${BASE_DIR}/roles/nfs-server/tasks/lite_el.yml"
  "${BASE_DIR}/roles/nfs-client/tasks/el.yml:${BASE_DIR}/roles/nfs-client/tasks/lite_el.yml"
  "${BASE_DIR}/roles/nfs-client/tasks/ubuntu.yml:${BASE_DIR}/roles/nfs-client/tasks/lite_ubuntu.yml"
  "${BASE_DIR}/roles/sssd/tasks/el-8.yml:${BASE_DIR}/roles/sssd/tasks/lite_el-8.yml"
  "${BASE_DIR}/roles/sssd/tasks/debian.yml:${BASE_DIR}/roles/sssd/tasks/lite_debian.yml"
  "${BASE_DIR}/roles/slurm/tasks/compute.yml:${BASE_DIR}/roles/slurm/tasks/lite_compute.yml"
  "${BASE_DIR}/roles/slurm/tasks/common_pmix.yml:${BASE_DIR}/roles/slurm/tasks/lite_common_pmix.yml"
  "${BASE_DIR}/roles/slurm/tasks/common.yml:${BASE_DIR}/roles/slurm/tasks/lite_common.yml"
  "${BASE_DIR}/roles/desktop/tasks/el8.yml:${BASE_DIR}/roles/desktop/tasks/lite_el8.yml"
  "${BASE_DIR}/new_nodes.yml:${BASE_DIR}/lite_new_nodes.yml"
)

for pair in "${PAIRS[@]}"; do
  IFS=":" read -r normal lite <<<"$pair"

  if [[ "$mode" == "lite" ]]; then
    # keep backup only the first time
    [[ -f "${normal}.normal" ]] || cp "$normal" "${normal}.normal"
    cp "$lite" "$normal"
    echo "✔ Replaced: $normal -> lite version"
  else
    if [[ -f "${normal}.normal" ]]; then
      mv "${normal}.normal" "$normal"
      echo "✔ Restored: $normal -> normal version"
    else
      echo "⚠ No backup found, skip: $normal"
    fi
  fi
done

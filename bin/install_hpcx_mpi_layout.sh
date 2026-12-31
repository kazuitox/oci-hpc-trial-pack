#!/bin/bash
# Install the Open MPI layout expected by the existing latency role on an OL9 image builder.
set -euo pipefail

if [[ $# -ne 0 || $EUID -ne 0 ]]; then
    echo "Usage: sudo bash $0" >&2
    exit 2
fi

mpi_root=/usr/mpi/gcc
imb_version=2021.10
shopt -s nullglob
work=$(mktemp -d)
stage=
trap 'rm -rf -- "$work"; if [[ -n "$stage" ]]; then rm -rf -- "$stage"; fi' EXIT

hpcx_source=
for candidate in /usr/mpi/hpcx-2.26 /opt/hpcx-2.26 \
    /usr/mpi/hpcx-v2.26-* /opt/hpcx-v2.26-* /opt/hpcx; do
    if [[ -r "$candidate/hpcx-init.sh" ]]; then
        hpcx_source=$(realpath -e -- "$candidate")
        break
    fi
done

if [[ -z "$hpcx_source" ]]; then
    for candidate in "$mpi_root"/openmpi-4.1.*; do
        if [[ -f "$candidate/.hpcx-mpi-layout" && -r "$candidate/hpcx-init.sh" ]]; then
            hpcx_source=$(realpath -e -- "$candidate")
            break
        fi
    done
fi

if [[ -z "$hpcx_source" ]]; then
    archives=("$PWD"/hpcx-v2.26-gcc-*-redhat9*-x86_64.tbz "$PWD"/hpcx-v2.26-gcc-*-rhel9*-x86_64.tbz)
    if [[ ${#archives[@]} -ne 1 ]]; then
        echo 'Place one NVIDIA HPC-X v2.26 Red Hat 9 x86_64 tarball in the current directory, then rerun.' >&2
        exit 1
    fi
    mkdir "$work/hpcx"
    tar -xf "${archives[0]}" -C "$work/hpcx" --no-same-owner
    for candidate in "$work/hpcx" "$work/hpcx"/*; do
        if [[ -r "$candidate/hpcx-init.sh" ]]; then
            hpcx_source=$candidate
            break
        fi
    done
    if [[ -z "$hpcx_source" ]]; then
        echo 'The HPC-X archive does not contain hpcx-init.sh.' >&2
        exit 1
    fi
fi

# Read the Open MPI build version, not the HPC-X toolkit release number.
mpi_version=$(bash -e -o pipefail -c '
    export HPCX_HOME="$1"
    unset HPCX_ENABLE_OMPI5
    {
        source "$HPCX_HOME/hpcx-init.sh" && hpcx_load
    } >&2 || exit 1
    ompi_info --parsable | awk -F: '\''$1 == "ompi" && $2 == "version" && $3 == "full" {print $4}'\''
' _ "$hpcx_source")
if [[ ! "$mpi_version" =~ ^4\.1\.[0-9]+[[:alnum:].+_-]*$ ]]; then
    printf 'Expected an HPC-X Open MPI 4.1 build version, got: %s\n' "$mpi_version" >&2
    exit 1
fi
dest=$mpi_root/openmpi-$mpi_version

for match in "$mpi_root"/openmpi-*/bin/mpivars.sh "$mpi_root"/openmpi-*/tests/imb/IMB-MPI1; do
    if [[ "$match" != "$dest/"* ]]; then
        printf 'Conflicting MPI entry: %s\nUse an image where the existing latency-test globs resolve only to HPC-X.\n' "$match" >&2
        exit 1
    fi
done

install -d -m 0755 -- "$mpi_root"
stage=$(mktemp -d "$mpi_root/.hpcx-layout.XXXXXX")
cp -a --no-preserve=ownership -- "$hpcx_source/." "$stage/"
if [[ -L "$stage/bin" || -L "$stage/tests" || -L "$stage/tests/imb" ]]; then
    echo 'Unexpected directory symlink in the supplied HPC-X layout.' >&2
    exit 1
fi
install -d -m 0755 -- "$stage/bin" "$stage/tests/imb"
# Remove staging copies first so vendor symlinks cannot redirect the writes.
rm -f -- "$stage/bin/mpivars.sh" "$stage/tests/imb/IMB-MPI1"

cat > "$stage/bin/mpivars.sh" <<'EOF'
HPCX_HOME=$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd) || return 1
export HPCX_HOME
unset HPCX_ENABLE_OMPI5
source "$HPCX_HOME/hpcx-init.sh" || return 1
hpcx_load || return 1
hpcx_latency_mpirun=$(type -P mpirun) || return 1
case "$hpcx_latency_mpirun" in
    "$HPCX_HOME"/*/bin/mpirun) ;;
    *) printf 'Unexpected HPC-X launcher: %s\n' "$hpcx_latency_mpirun" >&2; return 1 ;;
esac

mpirun() {
    "$hpcx_latency_mpirun" -x LD_LIBRARY_PATH "$@"
}
EOF
chmod 0644 "$stage/bin/mpivars.sh"

if [[ -e "$dest" || -L "$dest" ]]; then
    if [[ ! -L "$dest" && -x "$dest/tests/imb/IMB-MPI1" ]] &&
        cmp -s "$stage/bin/mpivars.sh" "$dest/bin/mpivars.sh"; then
        printf 'Already installed: %s\n' "$dest"
        exit 0
    fi
    printf 'Destination already exists with different contents: %s\n' "$dest" >&2
    exit 1
fi

build_packages=()
command -v gcc >/dev/null || build_packages+=(gcc)
command -v g++ >/dev/null || build_packages+=(gcc-c++)
command -v make >/dev/null || build_packages+=(make)
command -v curl >/dev/null || build_packages+=(curl)
if [[ ${#build_packages[@]} -gt 0 ]]; then
    dnf install -y "${build_packages[@]}"
fi
curl --fail --silent --show-error --location --retry 3 \
    "https://github.com/intel/mpi-benchmarks/archive/refs/tags/IMB-v${imb_version}.tar.gz" \
    --output "$work/imb.tar.gz"
tar -xf "$work/imb.tar.gz" -C "$work" --no-same-owner
imb_source_dir="$work/mpi-benchmarks-IMB-v${imb_version}"
bash -e -c '
    source "$1" || exit 1
    jobs=$(nproc)
    cc=$(type -P mpicc)
    cxx=$(type -P mpicxx)
    make -C "$2" -j "$jobs" CC="$cc" CXX="$cxx" IMB-MPI1
' _ "$stage/bin/mpivars.sh" "$imb_source_dir"
install -m 0755 -- "$imb_source_dir/IMB-MPI1" "$stage/tests/imb/IMB-MPI1"

# The vendor initialization can reference unset variables in a fresh shell.
bash -e -o pipefail -c '
    source "$1" || exit 1
    launcher=$(realpath -e -- "$hpcx_latency_mpirun")
    version=$(mpirun --version)
    pml=$(ompi_info --param pml ucx)
    libraries=$(ldd "$2")
    if [[ "$launcher" != "$HPCX_HOME/"* || "$version" != *" $3"* || "$pml" != *"MCA pml: ucx"* ]]; then
        echo "The relocated HPC-X build must provide the expected Open MPI version and UCX PML." >&2
        exit 1
    fi
    if [[ "$libraries" == *"not found"* ]] ||
        ! awk -v prefix="$HPCX_HOME/" '\''$1 ~ /^libmpi\.so/ && index($3, prefix) == 1 {found = 1} END {exit !found}'\'' <<< "$libraries"; then
        printf "IMB-MPI1 must resolve libmpi from HPC-X.\n%s\n" "$libraries" >&2
        exit 1
    fi
' _ "$stage/bin/mpivars.sh" "$stage/tests/imb/IMB-MPI1" "$mpi_version"

chmod 0755 "$stage"
touch "$stage/.hpcx-mpi-layout"
mv -T --no-clobber -- "$stage" "$dest"
if [[ -d "$stage" ]]; then
    printf 'Destination appeared during installation: %s\n' "$dest" >&2
    exit 1
fi
printf 'Installed: %s\n' "$dest"

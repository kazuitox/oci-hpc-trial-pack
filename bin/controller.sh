#!/bin/bash
#
# Cluster init configuration script
#

#
# wait for cloud-init completion on the controller host
#
execution=1

ssh_options="-i ~/.ssh/cluster.key -o StrictHostKeyChecking=no"
sudo cloud-init status --wait

source /etc/os-release

vid=`echo $VERSION|awk -F. '{print $1}'`
if [ "$ID" = ol ] && [ "${VERSION_ID%%.*}" = 9 ]; then
  vid=9
  set -eo pipefail
  export PATH="/usr/local/bin:$PATH"
fi
if [ $ID == "ol" ] ; then
  if [ $vid == 7 ] ; then
     repo="ol7_developer_EPEL"
       elif [ $vid == 8 ] ; then
       repo="ol8_developer_EPEL"
  fi
elif [ $ID == "centos" ] ; then
  repo="epel"
fi

# to ensure existing enabled repos are available. 
if [ "$ID" = ol ] && [ "$vid" != 9 ]; then
  sudo osms unregister
fi 

# Install ansible and other required packages

if [ $ID == "ol" ] || [ $ID == "centos" ] ; then 
  if [ "$vid" = 9 ] && [ "$ID" = ol ]; then
    sudo dnf install -y dnf-plugins-core oracle-epel-release-el9 python3-pip python3-cryptography policycoreutils-python-utils
    sudo dnf config-manager --set-enabled ol9_codeready_builder ol9_developer_EPEL
    # Some OL9 HPC images contain MLNX development RPMs without their build dependencies.
    if rpm -q rdma-core-devel >/dev/null 2>&1; then
      sudo dnf install -y libnl3-devel
      rpm -q --whatprovides 'pkgconfig(libnl-3.0)' 'pkgconfig(libnl-route-3.0)' >/dev/null
    fi
    if rpm -q ucx-devel >/dev/null 2>&1; then
      sudo dnf install -y cmake-filesystem
      rpm -q --whatprovides 'cmake-filesystem(x86-64)' >/dev/null
    fi
    # Keep the control process and its bundled collections separate from system DNF.
    sudo python3 -m venv /opt/oci-hpc-ansible
    sudo /opt/oci-hpc-ansible/bin/python -m pip install 'ansible==6.7.0' 'netaddr<1'
    for tool in ansible ansible-playbook ansible-config ansible-galaxy; do
      sudo ln -sfn "/opt/oci-hpc-ansible/bin/$tool" "/usr/local/bin/$tool"
    done
    sudo python3 -m pip install oci-cli netaddr PyYAML ldap3
    sudo python3 -c 'import oci, yaml, netaddr, ldap3'
    ansible-playbook --version
  elif [ $vid == 7 ]; then
    sudo yum-config-manager --save --setopt=ol7_oci_included.skip_if_unavailable=true
    sudo yum makecache --enablerepo=$repo
    sudo yum install --enablerepo=$repo -y ansible python-netaddr
  elif [ $vid == 8 ] ; then
    sudo yum makecache --enablerepo=$repo
    sudo yum install --enablerepo=$repo -y python38.x86_64
    sudo python3.8 -m pip install ansible cryptography netaddr > /dev/null
    sudo mkdir /etc/ansible
    sudo ln -s /usr/local/bin/ansible-playbook /bin/ansible-playbook
    sudo ln -s /usr/local/bin/ansible /bin/ansible
  fi
  if [ "$ID" = ol ] && [ "$vid" = 9 ]; then
    sudo dnf config-manager --add-repo https://rpm.releases.hashicorp.com/RHEL/hashicorp.repo
  else
    sudo yum-config-manager --add-repo https://rpm.releases.hashicorp.com/RHEL/hashicorp.repo
  fi
  sudo sed -i 's/$releasever/'"${vid}"'/g' /etc/yum.repos.d/hashicorp.repo
  sudo yum install -y terraform
  if [ "$ID" != ol ] || [ "$vid" != 9 ]; then
    sudo python3 -m pip install -U pip > /dev/null
    sudo python3 -m pip install netaddr --upgrade > /dev/null
    sudo python3 -m pip install setuptools_rust --upgrade > /dev/null
    sudo python3 -m pip install requests --upgrade > /dev/null
    sudo python3 -m pip install urllib3 --upgrade > /dev/null
    sudo python3 -m pip install oci-cli --upgrade > /dev/null
  fi


elif [ $ID == "debian" ] || [ $ID == "ubuntu" ] ; then 
  # checking here as well to be sure that the lock file is not being held
  function fix_apt {
    apt_process=`ps aux | grep "apt update" | grep -v grep | wc -l`
    apt_process=$(( apt_process -1 ))
    while [ $apt_process -ge 1 ]
      do
        echo "wait until apt update is done"
        sleep 10s
        ps aux | grep "apt update" | grep -v grep
        apt_process=`ps aux | grep "apt update" | grep -v grep | wc -l`
        apt_process=$(( apt_process -1 ))
      done
  }
  fix_apt

  if [ $ID == "debian" ] && [ $VERSION_ID == "9" ] ; then 
    echo deb http://ppa.launchpad.net/ansible/ansible/ubuntu trusty main | sudo tee -a /etc/apt/sources.list
    sudo apt-key adv --keyserver keyserver.ubuntu.com --recv-keys 93C4A3FD7BB9C367
  fi 

  if [ -f /etc/apt/apt.conf.d/20auto-upgrades ] ; then
    sudo sed -i 's/"1"/"0"/g' /etc/apt/apt.conf.d/20auto-upgrades
  fi
  sudo apt purge -y --auto-remove unattended-upgrades
  sudo systemctl disable apt-daily-upgrade.timer
  sudo systemctl mask apt-daily-upgrade.service
  sudo systemctl disable apt-daily.timer
  sudo systemctl mask apt-daily.service

  sleep 10s

  for pkg in linux-oracle linux-headers-oracle linux-image-oracle; do
    if dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null | grep -q "install ok installed" ; then
      sudo apt-mark hold "$pkg"
    fi
  done

  fix_apt
  sleep 10s
  sudo apt -y --fix-broken install

  fix_apt
  
  sudo add-apt-repository --yes --update ppa:ansible/ansible
  sudo apt-get -y install ansible 
  output=$?
  if [ $output -ne 0 ]
  then
      fix_apt
      sleep 60s
      sudo apt-get -y install ansible 
  fi
  fix_apt

  if [ $ID == "ubuntu" ] && dpkg --compare-versions "$VERSION_ID" ge "22.04" ; then
    if [ -f /etc/needrestart/needrestart.conf ] ; then
      sudo sed -i 's/#$nrconf{restart} = '"'"'i'"'"';/$nrconf{restart} = '"'"'a'"'"';/g' /etc/needrestart/needrestart.conf
    fi
    sudo apt-get -y install python3 python3-netaddr python3-pip python-is-python3
  else
    sudo apt-get -y install python python-netaddr python3 python3-pip
  fi
  output=$?
  if [ $output -ne 0 ]
  then
      fix_apt
        if [ $ID == "ubuntu" ] && dpkg --compare-versions "$VERSION_ID" ge "22.04" ; then
          sudo apt-get -y install python3 python3-netaddr python3-pip python-is-python3

        else
          sudo apt-get -y install python python-netaddr python3 python3-pip
        fi
  fi
  fix_apt
  pip_args=""
  if [ $ID == "ubuntu" ] && dpkg --compare-versions "$VERSION_ID" ge "24.04" ; then
    pip_args="--break-system-packages"
  fi
  sudo python3 -m pip install $pip_args netaddr requests urllib3 > /dev/null
  python3 -m pip install $pip_args pyopenssl > /dev/null

  # install oci-cli and oci module
  python3 -m pip install $pip_args oci-cli > /dev/null
  python3 -m pip install $pip_args oci > /dev/null

  wget -O- https://apt.releases.hashicorp.com/gpg | \
  gpg --dearmor | \
  sudo tee /usr/share/keyrings/hashicorp-archive-keyring.gpg > /dev/null

  echo "deb [signed-by=/usr/share/keyrings/hashicorp-archive-keyring.gpg] \
    https://apt.releases.hashicorp.com $(lsb_release -cs) main" | \
    sudo tee /etc/apt/sources.list.d/hashicorp.list
  
  sudo apt update && sudo apt install -y terraform
  output=$?
  if [ $output -ne 0 ]
  then
      fix_apt  
      echo "Terraform second try"
      wget -O- https://apt.releases.hashicorp.com/gpg | \
      gpg --dearmor | \
      sudo tee /usr/share/keyrings/hashicorp-archive-keyring.gpg > /dev/null

      echo "deb [signed-by=/usr/share/keyrings/hashicorp-archive-keyring.gpg] \
      https://apt.releases.hashicorp.com $(lsb_release -cs) main" | \
      sudo tee /etc/apt/sources.list.d/hashicorp.list
  
      sudo apt update && sudo apt install -y terraform
  fi
  fix_apt
fi 

if [ "$ID" != ol ] || [ "$vid" != 9 ]; then
  ansible-galaxy collection install ansible.netcommon:=2.5.1 --force > /dev/null
  ansible-galaxy collection install community.general:=4.8.1 --force > /dev/null
  ansible-galaxy collection install ansible.posix --force > /dev/null
  ansible-galaxy collection install community.crypto --force > /dev/null
fi

threads=$(nproc)
forks=$(($threads * 8))

if [ ! -d /etc/ansible ] ; then
  sudo mkdir /etc/ansible
fi
sudo chown "$(id -u):$(id -g)" /etc/ansible

ansible-config init --disabled -t all | sudo tee /etc/ansible/ansible.cfg > /dev/null
sudo sed -i "s/^\(#\|;\)forks.*/forks = ${forks}/" /etc/ansible/ansible.cfg
sudo sed -i "s/^\(#\|;\)fact_caching=.*/fact_caching=jsonfile/" /etc/ansible/ansible.cfg
sudo sed -i "0,/^\(#\|;\)fact_caching_connection.*/s//fact_caching_connection=\/tmp\/ansible/" /etc/ansible/ansible.cfg
sudo sed -i "s/^\(#\|;\)bin_ansible_callbacks.*/bin_ansible_callbacks=True/" /etc/ansible/ansible.cfg
sudo sed -i "s/^\(#\|;\)stdout_callback.*/stdout_callback=default/" /etc/ansible/ansible.cfg
sudo sed -i "s/^\(#\|;\)retries.*/retries=5/" /etc/ansible/ansible.cfg
sudo sed -i "s/^\(#\|;\)connect_timeout.*/connect_timeout=300/" /etc/ansible/ansible.cfg
sudo sed -i "s/^\(#\|;\)command_timeout.*/command_timeout=120/" /etc/ansible/ansible.cfg

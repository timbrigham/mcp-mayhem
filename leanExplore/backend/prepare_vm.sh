#!/bin/bash
# In the VM, as root, once: Ubuntu's 6.8 kernel, no boot menu, and the source of the GPU driver.
# Reboot afterwards, then run build_dxgkrnl.sh.
set -euo pipefail
cloud-init status --wait || true
command -v docker >/dev/null || { echo 'first boot did not finish: see /var/log/cloud-init-output.log'; exit 1; }
# Before the seed disk is taken out: without it, a later first-boot pass makes new host keys.
touch /etc/cloud/cloud-init.disabled
# Copied from Windows, the files here can arrive readable by their owner only, and the containers run as
# another user.
chmod -R u=rwX,go=rX "$(dirname "$(readlink -f "$0")")"
systemctl disable --now unattended-upgrades apt-daily.timer apt-daily-upgrade.timer 2>/dev/null || true
export DEBIAN_FRONTEND=noninteractive
apt-get -o DPkg::Lock::Timeout=300 install -y -q linux-image-generic linux-headers-generic
# Cloud images made for Azure boot a newer kernel, for which the driver does not build.
apt-get -o DPkg::Lock::Timeout=300 purge -y -q 'linux-image-*azure*' 'linux-azure*' 'linux-headers-*azure*' 'linux-modules-*azure*' || true
printf 'GRUB_TIMEOUT=0\nGRUB_TIMEOUT_STYLE=hidden\nGRUB_RECORDFAIL_TIMEOUT=0\n' > /etc/default/grub.d/99-leanexplore.cfg
update-grub
# The commit this was built and measured with, of branch linux-msft-wsl-6.6.y.
commit=a07f9ea8a99139913acbcc1c160b132cb2a49c81
rm -rf /usr/src/wsl2-kernel; git init -q /usr/src/wsl2-kernel; cd /usr/src/wsl2-kernel
git remote add origin https://github.com/microsoft/WSL2-Linux-Kernel
git sparse-checkout set drivers/hv/dxgkrnl include/uapi/misc include/linux
git fetch -q --depth 1 --filter=blob:none origin "$commit"
git checkout -q FETCH_HEAD
echo "done: reboot the VM, then run build_dxgkrnl.sh /usr/src/wsl2-kernel"

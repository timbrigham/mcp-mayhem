#!/bin/bash
# Build Microsoft's dxgkrnl for the running kernel through DKMS. Run as root, from a checkout of
# microsoft/WSL2-Linux-Kernel (branch linux-msft-wsl-6.6.y) as $1.
set -euo pipefail
src=$1; ver=6.6-$(git -C "$src" -c safe.directory='*' rev-parse --short=9 HEAD); d=/usr/src/dxgkrnl-$ver
rm -rf "$d"; mkdir -p "$d/inc/uapi/misc"
cp "$src"/drivers/hv/dxgkrnl/*.[ch] "$src"/drivers/hv/dxgkrnl/Makefile "$d/"
cp "$src"/include/uapi/misc/d3dkmthk.h "$d/inc/uapi/misc/"
# Only the two device GUIDs are missing from the distribution's hyperv.h. The rest of that header
# stays the running kernel's own: its struct layouts must match the kernel, not WSL's.
{ echo '/* from WSL2-Linux-Kernel include/linux/hyperv.h */'
  awk '/define HV_GPUP_DXGK_(GLOBAL|VGPU)_GUID/{p=1} p{print} p&&!/\\$/{p=0}' "$src/include/linux/hyperv.h"; } > "$d/inc/dxgk_guids.h"
[ "$(grep -c 'define HV_GPUP' "$d/inc/dxgk_guids.h")" = 2 ]
sed -i '0,/#include <linux\/hyperv.h>/s//#include <linux\/hyperv.h>\n#include "inc\/dxgk_guids.h"/' "$d/dxgkrnl.h"
grep -q dxgk_guids "$d/dxgkrnl.h"
sed -i 's/eventfd_signal(event->cpu_event, 1)/eventfd_signal(event->cpu_event)/' "$d/dxgmodule.c"   # 6.8 API
sed -i 's/\$(CONFIG_DXGKRNL)/m/' "$d/Makefile"; echo 'ccflags-y += -I$(src)/inc' >> "$d/Makefile"
cat > "$d/dkms.conf" <<C
PACKAGE_NAME="dxgkrnl"
PACKAGE_VERSION="$ver"
BUILT_MODULE_NAME="dxgkrnl"
DEST_MODULE_LOCATION="/kernel/drivers/hv/dxgkrnl/"
AUTOINSTALL="yes"
C
dkms remove "dxgkrnl/$ver" --all >/dev/null 2>&1 || true
dkms install "dxgkrnl/$ver" || { grep -E 'error|warning: impl' "/var/lib/dkms/dxgkrnl/$ver/build/make.log" | head -30; exit 1; }
echo dxgkrnl > /etc/modules-load.d/dxgkrnl.conf
echo 'KERNEL=="dxg", MODE="0666"' > /etc/udev/rules.d/60-dxg.rules
udevadm control --reload
modprobe dxgkrnl

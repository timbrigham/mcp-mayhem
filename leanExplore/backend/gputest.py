"""Prove the GPU does real work in this container: a check that only asks "is it there" can pass
while every computation fails. Exits 1 on any failure."""
import sys
import time

import torch

print("torch", torch.__version__, "cuda", torch.version.cuda, "available", torch.cuda.is_available())
if not torch.cuda.is_available():
    torch.zeros(1).cuda()       # raises with the driver's own reason
print(torch.cuda.get_device_name(0), "free/total MB",
      [x >> 20 for x in torch.cuda.mem_get_info()])
x = torch.randn(4000, 4000, generator=torch.Generator().manual_seed(1))
small = x[:500, :500]
gpu = (small.cuda() @ small.cuda()).cpu()
ok = torch.allclose(gpu, small @ small, atol=1e-2)
g = x.cuda()
g @ g
torch.cuda.synchronize()
t = time.time()
for _ in range(50):
    y = g @ g
torch.cuda.synchronize()
gflops = 50 * 2 * 4000 ** 3 / (time.time() - t) / 1e9
half = (g.half() @ g.half()).isfinite().all().item()
hold = torch.zeros(4000, 1 << 20, dtype=torch.uint8, device="cuda")     # what the models need
print("matches cpu:", ok, "| half precision:", half, "| %.0f GFLOPS" % gflops, "| held 4000 MB")
sys.exit(0 if ok and half else 1)

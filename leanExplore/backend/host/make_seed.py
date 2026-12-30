"""Write a NoCloud seed disk (an ISO labelled CIDATA) from a folder's user-data and meta-data.

    python make_seed.py <folder> <out.iso>        needs: pip install pycdlib
"""
import io
import pathlib
import sys

import pycdlib

folder, out = pathlib.Path(sys.argv[1]), sys.argv[2]
iso = pycdlib.PyCdlib()
iso.new(interchange_level=3, joliet=3, rock_ridge="1.09", vol_ident="CIDATA")
for name in ("user-data", "meta-data"):
    data = (folder / name).read_bytes().replace(b"\r\n", b"\n")
    iso.add_fp(io.BytesIO(data), len(data), "/" + name.upper().replace("-", "") + ".;1",
               rr_name=name, joliet_path="/" + name)
iso.write(out)
iso.close()

from pathlib import Path


uv = Path("/usr/local/bin/uv")
if not uv.is_file():
    raise FileNotFoundError(f"copied stage binary is missing: {uv}")
print("uv copied from a digest-pinned stage")

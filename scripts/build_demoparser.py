"""Rebuild the pinned parser in a new temporary checkout; never replace live files."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def main():
    vendor = Path(__file__).resolve().parents[1] / "vendor" / "demoparser2"
    metadata = json.loads((vendor / "provenance.json").read_text())
    rust = subprocess.run(["rustc", "--version"], check=True, capture_output=True, text=True)
    if rust.stdout.split()[1] != metadata["rust"]:
        raise SystemExit(f"Use Rust {metadata['rust']} from provenance.json to rebuild this artifact")
    work = Path(tempfile.mkdtemp(prefix="cs2-demoparser-build-"))
    source = work / "source"
    subprocess.run(["git", "init", str(source)], check=True)
    subprocess.run(["git", "-C", str(source), "fetch", "--depth=1", metadata["upstream"], metadata["revision"]], check=True)
    subprocess.run(["git", "-C", str(source), "checkout", "--detach", "FETCH_HEAD"], check=True)
    subprocess.run(["git", "-C", str(source), "apply", "--check", str(vendor / "source.patch")], check=True)
    subprocess.run(["git", "-C", str(source), "apply", str(vendor / "source.patch")], check=True)
    env = {**os.environ, "CARGO_TARGET_DIR": str(work / "target")}
    subprocess.run(["uv", "tool", "run", "--from", f"maturin=={metadata['maturin']}",
                    "maturin", "build", "--release", "--locked", "-j", "4",
                    "--manifest-path", str(source / "src/python/Cargo.toml"),
                    "--interpreter", sys.executable, "--out", str(work / "wheels")], check=True, env=env)
    print(f"Review and test the wheel in {work / 'wheels'} before replacing the vendored artifact.")


if __name__ == "__main__":
    main()

"""Download a verified model:  python -m backend.download_model [model-id] [--list]"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .config import ROOT, Settings
from .errors import APIError
from .model_manager import Catalogue, ModelError, download


def main() -> int:
    parser = argparse.ArgumentParser(description="Download a verified GGUF model.")
    parser.add_argument("model", nargs="?", default=Settings.model_fields["default_model"].default)
    parser.add_argument("--list", action="store_true", help="show the verified models and exit")
    args = parser.parse_args()

    catalogue = Catalogue(Path(os.environ.get("MODELS_DIR", ROOT / "models")))
    if args.list:
        for m in catalogue.registry:
            mark = "installed" if (catalogue.dir / m["file"]).is_file() else f"{m['size'] / 1e9:.1f} GB"
            print(f"{m['id']:<48} {mark:>10}   needs ~{m['recommended_ram_gb']} GB RAM   {m['license']}")
        return 0

    shown = -1

    def progress(done: int, total: int) -> None:
        nonlocal shown
        if (percent := done * 100 // total) != shown:
            shown = percent
            print(f"\r{percent:3d}%  {done / 1e9:.2f} / {total / 1e9:.2f} GB", end="", flush=True)

    try:
        path = download(catalogue.get(args.model), progress)
    except (ModelError, APIError) as exc:
        print(f"\nError: {exc}", file=sys.stderr)
        return 1
    print(f"\nReady: {path} (SHA-256 verified)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

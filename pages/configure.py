#!/usr/bin/env python3
"""Configure pages/src/fleetModel.ts and pages/pages.bindings.json for your Grafana Cloud stack.

Usage:
  FLEET_BASE=https://fleet-management-prod-014.grafana.net \
  FLEET_INSTANCE_ID=1012307 \
  python pages/configure.py --out-dir /path/to/pages-draft
"""
import argparse
import os
import pathlib
import re
import shutil

HERE = pathlib.Path(__file__).resolve().parent


def configure_dir(src_dir: pathlib.Path, out_dir: pathlib.Path, fleet_base: str, instance_id: str) -> None:
    fleet_base = fleet_base.rstrip("/")
    out_dir.mkdir(parents=True, exist_ok=True)
    for rel in ("pages.bindings.json", "pages.design.json"):
        src = src_dir / rel
        if src.is_file():
            text = src.read_text(encoding="utf-8")
            text = re.sub(r"https://fleet-management-[^/\"']+\.grafana\.net", fleet_base, text)
            (out_dir / rel).write_text(text, encoding="utf-8")

    src_tree = src_dir / "src"
    dst_tree = out_dir / "src"
    if dst_tree.exists():
        shutil.rmtree(dst_tree)
    shutil.copytree(src_tree, dst_tree)

    model_path = dst_tree / "fleetModel.ts"
    if model_path.is_file():
        text = model_path.read_text(encoding="utf-8")
        text = re.sub(r"https://fleet-management-[^/\"']+\.grafana\.net", fleet_base, text)
        text = re.sub(
            r"(export const STACK_INSTANCE_ID\s*=\s*['\"])[^'\"]+(['\"])",
            rf"\g<1>{instance_id}\g<2>",
            text,
        )
        model_path.write_text(text, encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--fleet-base", default=os.environ.get("FLEET_BASE", ""))
    ap.add_argument("--instance-id", default=os.environ.get("FLEET_INSTANCE_ID", ""))
    ap.add_argument("--out-dir", required=True, help="Target Grafana Pages draft directory")
    args = ap.parse_args()
    if not args.fleet_base or not args.instance_id:
        raise SystemExit("set --fleet-base / FLEET_BASE and --instance-id / FLEET_INSTANCE_ID")
    configure_dir(HERE, pathlib.Path(args.out_dir), args.fleet_base, args.instance_id)
    print(f"configured Pages source in {args.out_dir} for {args.fleet_base} (instance {args.instance_id})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

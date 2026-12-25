import argparse
import ast
import json
import sys
from pathlib import Path

from tiara.config import ConfigError, load_config
from tiara.resources import list_templates, missing_templates, referenced_templates, resolve_root


def parse_arguments():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--output")
    parser.add_argument("--imports", action="store_true")
    parser.add_argument("--baseline", type=Path, help="Compare direct imports to a baseline inventory")
    parser.add_argument("--runtime")
    return parser.parse_args()


def imported_names(root):
    names = {}
    source_root = Path(root) / "tiara"
    if not source_root.is_dir():
        return names
    for path in sorted(source_root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for item in node.names:
                    names.setdefault(item.name.split(".")[0], set()).add(str(path.relative_to(root)))
            elif (
                isinstance(node, ast.ImportFrom)
                and node.level == 0
                and node.module
                and node.module != "__future__"
            ):
                names.setdefault(node.module.split(".")[0], set()).add(str(path.relative_to(root)))
    return names


def stdlib_names():
    if sys.version_info >= (3, 10):
        return set(sys.stdlib_module_names)
    return {
        "argparse",
        "ast",
        "copy",
        "datetime",
        "functools",
        "io",
        "json",
        "pathlib",
        "re",
        "sys",
        "threading",
        "time",
        "typing",
        "unittest",
    }


def import_report(root, runtime):
    root = Path(root)
    runtime = Path(runtime) if runtime else root / "runtime"
    site_packages = runtime / "Lib" / "site-packages"
    names = imported_names(root)
    standard = stdlib_names()
    external = []
    missing = []
    for name, callers in sorted(names.items()):
        if name in standard or name == "tiara":
            continue
        provider = "unknown"
        if (site_packages / name).exists() or (site_packages / f"{name}.py").exists():
            provider = str(site_packages)
        elif (root / name).exists():
            provider = str(root)
        if provider == "unknown":
            missing.append(name)
        external.append({
            "name": name,
            "provider": provider,
            "added": False,
            "callers": sorted(callers),
        })
    return {
        "imports": {name: sorted(callers) for name, callers in sorted(names.items())},
        "external_imports": external,
        "missing_imports": missing,
    }


def build_inventory(root, with_imports=False, runtime=None):
    root = Path(root).resolve()
    config_path = root / "config.json"
    config = None
    config_error = None
    if config_path.is_file():
        try:
            config = load_config(config_path)
        except ConfigError as exc:
            config_error = str(exc)
    if config is None:
        task_ids = []
        references = []
        missing = []
        templates = list_templates(resolve_root(root, "templates"))
    else:
        task_ids = [task["id"] for task in config["tasks"]]
        references = referenced_templates(config)
        missing = missing_templates(config, root)
        templates = list_templates(resolve_root(root, config["runtime"].get("template_dir", "templates")))
    result = {
        "root": str(root),
        "task_ids": task_ids,
        "templates": templates,
        "template_references": references,
        "missing_templates": missing,
    }
    if config_error is not None:
        result["config_error"] = config_error
    if with_imports:
        result.update(import_report(root, runtime))
    return result


def main():
    args = parse_arguments()
    inventory = build_inventory(args.root, with_imports=args.imports, runtime=args.runtime)
    if args.baseline:
        if not args.imports:
            raise SystemExit("--baseline requires --imports")
        previous = json.loads(args.baseline.read_text(encoding="utf-8-sig"))
        names = {item["name"] for item in previous["external_imports"]}
        for item in inventory["external_imports"]:
            item["added"] = item["name"] not in names
    if args.output:
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(inventory, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(inventory, ensure_ascii=False, indent=2))
    return 0 if not inventory.get("config_error") and not inventory.get("missing_imports") else 1


if __name__ == "__main__":
    raise SystemExit(main())

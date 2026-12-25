from pathlib import Path


class ResourceError(ValueError):
    pass


def resolve_root(base, configured):
    path = Path(configured)
    return path.resolve() if path.is_absolute() else (Path(base) / path).resolve()


def template_path(directory, name):
    if not name or Path(name).name != name or Path(name).suffix.lower() != ".png":
        raise ResourceError("模板名称必须是 templates 目录下的 PNG 文件名")
    return Path(directory) / name


def list_templates(directory):
    directory = Path(directory)
    if not directory.is_dir():
        return []
    return sorted(path.name for path in directory.glob("*.png") if path.is_file())


def referenced_templates(config):
    references = []

    def visit(steps):
        for step in steps or []:
            if step.get("type") in ("wait_image", "tap_image", "if_image"):
                image = step.get("image")
                if image and image not in references:
                    references.append(image)
            if step.get("type") == "repeat":
                visit(step.get("steps"))
            if step.get("type") == "if_image":
                visit(step.get("then"))
                visit(step.get("else"))

    for task in config.get("tasks", []):
        visit(task.get("steps"))
    return references


def missing_templates(config, base):
    template_dir = resolve_root(base, config.get("runtime", {}).get("template_dir", "templates"))
    return [
        name for name in referenced_templates(config)
        if not template_path(template_dir, name).is_file()
    ]

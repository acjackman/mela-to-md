from __future__ import annotations

import io
import json
import re
import zipfile
import base64
import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional, Dict, List

import typer


app = typer.Typer(
    add_completion=False,
    help="Convert Mela .melarecipe/.json in a ZIP to Markdown files.",
)


@dataclass
class Recipe:
    title: str
    ingredients: str | list[str] | None
    instructions: str | list[str] | None
    notes: str | None
    categories: list[str] | None
    nutrition: str | None
    servings: str | None
    prep_time: str | None
    cook_time: str | None
    total_time: str | None
    source: str | None


def _as_lines(value: Optional[str | list[str]]) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v).rstrip("\n") for v in value]
    # Value is a big string possibly with newlines
    return [line.rstrip("\n") for line in value.splitlines()]


def _sanitize_filename(name: str) -> str:
    sanitized = re.sub(r"[\s]+", " ", name).strip()
    sanitized = re.sub(r"[/\\:*?\"<>|]", "-", sanitized)
    return sanitized


def recipe_to_markdown(recipe: Recipe, image_paths: list[str] | None = None) -> str:
    lines: list[str] = []
    lines.append(f"# {recipe.title}")

    if image_paths:
        lines.append("")
        for rel_path in image_paths:
            lines.append(f"![{recipe.title}]({rel_path})")

    meta: list[str] = []
    if recipe.servings:
        meta.append(f"Servings: {recipe.servings}")
    if recipe.prep_time:
        meta.append(f"Prep: {recipe.prep_time}")
    if recipe.cook_time:
        meta.append(f"Cook: {recipe.cook_time}")
    if recipe.total_time:
        meta.append(f"Total: {recipe.total_time}")
    if meta:
        lines.append("")
        lines.append(" | ".join(meta))

    if recipe.categories:
        lines.append("")
        lines.append("Tags: " + ", ".join(recipe.categories))

    ingredients = _as_lines(recipe.ingredients)
    if ingredients:
        lines.append("")
        lines.append("## Ingredients")
        for item in ingredients:
            item = item.strip()
            if not item:
                continue
            lines.append(f"- {item}")

    instructions = _as_lines(recipe.instructions)
    if instructions:
        lines.append("")
        lines.append("## Instructions")
        step_no = 1
        for step in instructions:
            step = step.strip()
            if not step:
                continue
            # If steps already start with numbering or bullet, keep as-is
            if re.match(r"^(?:\d+\.|[-*])\s+", step):
                lines.append(step)
            else:
                lines.append(f"{step_no}. {step}")
                step_no += 1

    if recipe.notes:
        lines.append("")
        lines.append("## Notes")
        lines.extend(_as_lines(recipe.notes))

    if recipe.nutrition:
        lines.append("")
        lines.append("## Nutrition")
        lines.extend(_as_lines(recipe.nutrition))

    if recipe.source:
        lines.append("")
        lines.append(f"Source: {recipe.source}")

    return "\n".join(lines).rstrip() + "\n"


def _coerce_string_or_list(value: object) -> str | list[str] | None:
    if value is None:
        return None
    if isinstance(value, list):
        return [str(v) for v in value]
    return str(value)


def _load_recipe_from_json(data: dict) -> Recipe:
    # Mela appears to store many fields as single strings with newlines
    return Recipe(
        title=str(data.get("title") or data.get("name") or "Untitled"),
        ingredients=_coerce_string_or_list(data.get("ingredients")),
        instructions=_coerce_string_or_list(
            data.get("instructions") or data.get("steps") or data.get("directions")
        ),
        notes=str(data.get("notes")) if data.get("notes") is not None else None,
        categories=[str(c) for c in data.get("categories", [])] or None,
        nutrition=str(data.get("nutrition"))
        if data.get("nutrition") is not None
        else None,
        servings=str(data.get("servings") or data.get("yield"))
        if (data.get("servings") or data.get("yield")) is not None
        else None,
        prep_time=str(data.get("prepTime"))
        if data.get("prepTime") is not None
        else None,
        cook_time=str(data.get("cookTime"))
        if data.get("cookTime") is not None
        else None,
        total_time=str(data.get("totalTime"))
        if data.get("totalTime") is not None
        else None,
        source=str(data.get("id") or data.get("source"))
        if (data.get("id") or data.get("source")) is not None
        else None,
    )


_DATA_URL_RE = re.compile(
    r"^data:(?P<mime>[\w.+\-\/]+);base64,(?P<data>[A-Za-z0-9+/=\s]+)$"
)


def _mime_to_ext(mime: str) -> str:
    mapping = {
        "image/jpeg": "jpg",
        "image/jpg": "jpg",
        "image/png": "png",
        "image/gif": "gif",
        "image/webp": "webp",
        "image/svg+xml": "svg",
        "image/bmp": "bmp",
        "image/tiff": "tif",
        "image/x-icon": "ico",
    }
    return mapping.get(mime.lower(), "bin")


def _collect_data_url_images(obj: object) -> list[tuple[str, bytes]]:
    images: list[tuple[str, bytes]] = []

    def visit(node: object) -> None:
        if isinstance(node, dict):
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for item in node:
                visit(item)
        elif isinstance(node, str):
            match = _DATA_URL_RE.match(node.strip())
            if match:
                mime = match.group("mime")
                data_b64 = match.group("data")
                try:
                    payload = base64.b64decode(data_b64, validate=False)
                except Exception:  # noqa: BLE001
                    return
                ext = _mime_to_ext(mime)
                images.append((ext, payload))

    visit(obj)
    return images


def _is_base64_like(text: str) -> bool:
    # Heuristic: base64-like strings are long and contain only base64 chars
    return bool(re.fullmatch(r"[A-Za-z0-9+/=\s]{100,}", text))


def _sniff_ext_from_bytes(data: bytes) -> str:
    # Simple magic number sniffing for common image formats
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "gif"
    if data.startswith(b"BM"):
        return "bmp"
    if data.startswith(b"II*\x00") or data.startswith(b"MM\x00*"):
        return "tif"
    if data.startswith(b"\x00\x00\x01\x00"):
        return "ico"
    if data.startswith(b"RIFF") and b"WEBP" in data[:16]:
        return "webp"
    try:
        head = data[:256].decode("utf-8", errors="ignore").lstrip()
        if head.startswith("<svg") or "<svg" in head:
            return "svg"
    except Exception:  # noqa: BLE001
        pass
    return "bin"


def _collect_explicit_base64_images(obj: object) -> list[tuple[str, bytes]]:
    images: list[tuple[str, bytes]] = []

    base64_field_names = {"data", "imageData", "bytes", "base64", "content"}
    mime_field_names = {"mime", "mimeType", "type", "format"}
    ext_field_names = {"ext", "extension"}

    def add_if_image_payload(payload_text: str, meta: dict | None = None) -> None:
        text = payload_text.strip()
        if not _is_base64_like(text):
            return
        try:
            payload = base64.b64decode(text, validate=False)
        except Exception:  # noqa: BLE001
            return
        # Determine extension
        ext = "bin"
        mime: str | None = None
        if meta:
            for k in mime_field_names:
                if k in meta and isinstance(meta[k], str):
                    mime = meta[k]  # type: ignore[assignment]
                    break
            if not mime:
                for k in ext_field_names:
                    if k in meta and isinstance(meta[k], str):
                        ext = str(meta[k]).lstrip(".")
                        break
        if mime and mime.startswith("image/"):
            ext = _mime_to_ext(mime)
        if ext == "bin":
            ext = _sniff_ext_from_bytes(payload)
        images.append((ext, payload))

    def visit(node: object) -> None:
        if isinstance(node, dict):
            # If this dict looks like an image object with base64 field
            found_base64_key = None
            for key in base64_field_names:
                if key in node and isinstance(node[key], str):
                    found_base64_key = key
                    break
            if found_base64_key:
                add_if_image_payload(node[found_base64_key], node)
            # Also continue traversal
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for item in node:
                visit(item)
        elif isinstance(node, str):
            # Some exports might be plain base64 strings in arrays
            add_if_image_payload(node)

    visit(obj)
    return images


def _iter_zip_json_files(zip_bytes: bytes) -> Iterable[tuple[str, dict]]:
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for info in zf.infolist():
            name = info.filename
            lower = name.lower()
            if info.is_dir():
                continue
            if not (lower.endswith(".json") or lower.endswith(".melarecipe")):
                continue
            with zf.open(info, "r") as fp:
                try:
                    data = json.load(fp)
                except json.JSONDecodeError:
                    # Some .melarecipe may be single-line JSON; try decoding bytes and reloading
                    content = fp.read()
                    try:
                        data = json.loads(content.decode("utf-8"))
                    except Exception as exc:  # noqa: BLE001 - report and skip
                        typer.echo(f"Skipping {name}: invalid JSON ({exc})", err=True)
                        continue
            yield name, data


_IMAGE_EXT_RE = re.compile(
    r"\.(?:jpe?g|png|gif|webp|svg|bmp|tiff?|ico|heic)$", re.IGNORECASE
)


def _collect_referenced_image_strings(obj: object) -> list[str]:
    refs: list[str] = []

    def visit(node: object) -> None:
        if isinstance(node, dict):
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for item in node:
                visit(item)
        elif isinstance(node, str):
            text = node.strip()
            if _IMAGE_EXT_RE.search(text):
                refs.append(text)

    visit(obj)
    return refs


def _build_zip_index(
    zf: zipfile.ZipFile,
) -> tuple[Dict[str, zipfile.ZipInfo], Dict[str, List[zipfile.ZipInfo]]]:
    by_path: Dict[str, zipfile.ZipInfo] = {}
    by_basename: Dict[str, List[zipfile.ZipInfo]] = {}
    for info in zf.infolist():
        if info.is_dir():
            continue
        key = info.filename.replace("\\", "/").lstrip("./").lower()
        by_path[key] = info
        base = Path(info.filename).name.lower()
        by_basename.setdefault(base, []).append(info)
    return by_path, by_basename


@app.command()
def convert(
    zip_path: Path = typer.Argument(
        ...,
        exists=True,
        dir_okay=False,
        readable=True,
        help="ZIP containing .melarecipe/.json files",
    ),
    output_dir: Path = typer.Argument(
        ..., help="Directory to write recipe folders (each with recipe.md) to"
    ),
) -> None:
    """Convert recipes in ZIP into per-recipe folders with recipe.md.

    Each recipe becomes a folder named after the title, containing recipe.md
    and any embedded images extracted from data URLs.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    zip_bytes = zip_path.read_bytes()

    count = 0
    # Open ZIP to index non-JSON assets for reference copying
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        by_path, by_basename = _build_zip_index(zf)

        for name, data in _iter_zip_json_files(zip_bytes):
            recipe = _load_recipe_from_json(data)
            folder_name = _sanitize_filename(recipe.title) or "recipe"
            recipe_dir = output_dir / folder_name
            # Ensure unique folder name if needed
            suffix = 1
            while recipe_dir.exists():
                recipe_dir = output_dir / f"{folder_name} ({suffix})"
                suffix += 1
            recipe_dir.mkdir(parents=True, exist_ok=False)

            # Extract embedded images (data URLs and explicit base64)
            saved_images: list[str] = []
            seen_hashes: set[str] = set()
            embedded_images = _collect_data_url_images(
                data
            ) + _collect_explicit_base64_images(data)
            next_index = 1
            for ext, payload in embedded_images:
                digest = hashlib.sha256(payload).hexdigest()
                if digest in seen_hashes:
                    continue
                seen_hashes.add(digest)
                img_name = f"image-{next_index}.{ext}"
                (recipe_dir / img_name).write_bytes(payload)
                saved_images.append(img_name)
                next_index += 1

            # Copy referenced images present in the ZIP
            ref_strings = _collect_referenced_image_strings(data)
            for ref in ref_strings:
                norm = ref.replace("\\", "/").lstrip("./")
                found: Optional[zipfile.ZipInfo] = None
                # Try exact path match (case-insensitive)
                found = by_path.get(norm.lower())
                if not found:
                    # Fallback to basename match if unique
                    base = Path(norm).name.lower()
                    candidates = by_basename.get(base, [])
                    if len(candidates) == 1:
                        found = candidates[0]
                if not found:
                    continue
                # Write to recipe folder using original basename, avoid collisions
                out_name = Path(found.filename).name
                dest_path = recipe_dir / out_name
                suffix_n = 1
                while dest_path.exists():
                    stem = Path(out_name).stem
                    ext = Path(out_name).suffix
                    dest_path = recipe_dir / f"{stem} ({suffix_n}){ext}"
                    suffix_n += 1
                with zf.open(found, "r") as fp, open(dest_path, "wb") as out_fp:
                    out_fp.write(fp.read())
                # Deduplicate against already embedded images by content hash
                try:
                    payload = dest_path.read_bytes()
                    digest = hashlib.sha256(payload).hexdigest()
                    if digest in seen_hashes:
                        continue
                    seen_hashes.add(digest)
                except Exception:  # noqa: BLE001
                    pass
                saved_images.append(dest_path.name)

            md = recipe_to_markdown(recipe, image_paths=saved_images)
            (recipe_dir / "recipe.md").write_text(md, encoding="utf-8")
            count += 1

    typer.echo(f"Wrote {count} recipe folder(s) to {output_dir}")


# Keep a simple main for compatibility with existing script target if needed
def main() -> None:  # pragma: no cover - thin wrapper
    typer.run(convert)

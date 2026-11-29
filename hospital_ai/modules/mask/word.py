from collections.abc import Iterable
from dataclasses import dataclass
from io import BytesIO
from pathlib import PurePosixPath
import posixpath
from zipfile import ZipFile

from defusedxml.ElementTree import fromstring
from docx import Document
from docx.shared import Inches
from PIL import Image, UnidentifiedImageError

from ...core.jobs import JobError
from ...core.office import DRAWING, WORD


REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
VML_IMAGE = "{urn:schemas-microsoft-com:vml}imagedata"
ALTERNATE = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
OMIT = {WORD + tag for tag in ("del", "moveFrom", "delText", "instrText", "fldSimple")}
HIDDEN = {WORD + tag for tag in ("vanish", "webHidden", "specVanish")}


@dataclass(frozen=True)
class WordPart:
    name: str
    label: str
    blocks: tuple


def hidden_properties(node):
    return any(prop.tag in HIDDEN and prop.get(WORD + "val") not in {"false", "0", "off"}
               for prop in node.findall(f"{WORD}rPr/*"))


def hidden_styles(root):
    styles = {style.get(WORD + "styleId"): style for style in root.findall(WORD + "style")}
    hidden = {key for key, style in styles.items() if hidden_properties(style)}
    inherited = {}
    for key, style in styles.items():
        parent = style.find(WORD + "basedOn")
        if parent is not None:
            inherited.setdefault(parent.get(WORD + "val"), []).append(key)
    pending = list(hidden)
    while pending:
        for child in inherited.get(pending.pop(), ()):
            if child not in hidden:
                hidden.add(child)
                pending.append(child)
    return hidden


def read_word(raw, remaining) -> Iterable[WordPart]:
    try:
        with ZipFile(BytesIO(raw)) as archive:
            files = archive.infolist()
            names = set(archive.namelist())
            if (
                len(files) > 6000 or len(files) != len(names) or
                sum(x.file_size for x in files) > 512 * 1024**2 or
                any(x.flag_bits & 1 or x.file_size > 48 * 1024**2 for x in files) or
                not {"word/document.xml", "[Content_Types].xml"} <= names
            ):
                raise JobError("Wordの形式を確認してください。暗号化された文書や大きすぎる文書は処理できません。")
            paths = [("word/document.xml", "本文")]
            hidden = hidden_styles(fromstring(archive.read("word/styles.xml"))) if "word/styles.xml" in names else set()
            for filename in sorted(names):
                name = PurePosixPath(filename)
                if name.parent.as_posix() == "word" and name.suffix == ".xml":
                    for prefix, label in (("header", "ヘッダー"), ("footer", "フッター"),
                                          ("footnotes", "脚注"), ("endnotes", "文末脚注")):
                        if name.stem.startswith(prefix):
                            paths.append((filename, label))
            media_count = 0
            for filename, label in paths:
                resource = PurePosixPath(filename)
                relationship = str(resource.parent / "_rels" / (resource.name + ".rels"))
                targets = {}
                if relationship in names:
                    for link in fromstring(archive.read(relationship)):
                        if not link.get("Type", "").endswith("/image") or link.get("TargetMode") == "External":
                            continue
                        destination = link.get("Target", "")
                        target = posixpath.normpath(posixpath.join("word", destination)) if not destination.startswith("/") else destination[1:]
                        if target.startswith("word/media/") and target in names:
                            targets[link.get("Id")] = target
                root = fromstring(archive.read(filename))
                if filename == "word/document.xml" and root.tag != WORD + "document":
                    raise JobError("Wordの形式を確認してください。")

                def blocks(node):
                    nonlocal media_count
                    if node.tag in OMIT or hidden_properties(node):
                        return
                    if any(prop.get(WORD + "val") in hidden for prop in
                           (*node.findall(f"{WORD}pPr/{WORD}pStyle"), *node.findall(f"{WORD}rPr/{WORD}rStyle"))):
                        return
                    if node.tag == ALTERNATE + "AlternateContent":
                        fallback = node.find(ALTERNATE + "Fallback")
                        choice = node.find(ALTERNATE + "Choice")
                        if choice is not None:
                            parts = list(blocks(choice))
                            if any(value != ("omitted", None) for value in parts):
                                yield from parts
                                return
                        if fallback is not None:
                            yield from blocks(fallback)
                    elif node.tag in {WORD + "p", DRAWING + "p"}:
                        parts, embedded = [], []
                        for child in node:
                            for value in blocks(child):
                                if isinstance(value, str):
                                    parts.append(value)
                                else:
                                    embedded.append(value)
                        if parts:
                            yield ("text", "".join(parts))
                        yield from embedded
                    elif node.tag in {WORD + "t", DRAWING + "t"}:
                        yield node.text or ""
                    elif node.tag in {WORD + "tab", WORD + "br", WORD + "cr"}:
                        yield "\t" if node.tag == WORD + "tab" else "\n"
                    elif node.tag in {DRAWING + "blip", VML_IMAGE}:
                        path = targets.get(node.get(REL + "embed") or node.get(REL + "id"))
                        if not path:
                            yield ("omitted", None)
                            return
                        media_count += 1
                        if media_count > remaining:
                            raise JobError("作業のページ数が上限を超えています。")
                        yield ("image", archive.read(path))
                    else:
                        for child in node:
                            yield from blocks(child)

                text = []
                for kind, value in (block for block in blocks(root) if isinstance(block, tuple)):
                    if kind == "text":
                        text.append(value)
                    else:
                        if text:
                            yield WordPart("text", label, tuple(text))
                            text.clear()
                        yield WordPart(kind, label + "の画像", (value,))
                if text:
                    yield WordPart("text", label, tuple(text))
    except JobError:
        raise
    except Exception:
        raise JobError("Word文書を読み取れません。ファイル形式とパスワードを確認してください。") from None


def word_image(raw):
    try:
        with Image.open(BytesIO(raw)) as image:
            if image.width * image.height > 55_000_000 or getattr(image, "n_frames", 1) != 1:
                return None
            return image.copy()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
        return None


def make_word(pages):
    # Build a new package from reviewed content. No input relationships, styles,
    # revision history, properties, custom XML, or attachments are copied.
    doc = Document()
    for prop in ("author", "title", "subject", "comments", "keywords", "last_modified_by", "category", "identifier"):
        setattr(doc.core_properties, prop, "")
    section = doc.sections[0]
    used = set()
    for source, text, raster in pages:
        container = {"ヘッダー": section.header, "フッター": section.footer}.get(source)
        if container is None:
            paragraph = doc.add_paragraph
        else:
            def paragraph(value=""):
                if container not in used:
                    used.add(container)
                    first = container.paragraphs[0]
                    first.text = value
                    return first
                return container.add_paragraph(value)
        if raster is not None:
            png, width = raster
            paragraph().add_run().add_picture(png, width=Inches(min(6, width / 96)))
        else:
            for part in text.split("\n"):
                paragraph(part)
    output = BytesIO()
    doc.save(output)
    return output.getvalue()

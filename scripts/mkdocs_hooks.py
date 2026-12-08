import posixpath
import re
from pathlib import Path
from typing import Any

from mkdocs.structure.files import File, Files
from mkdocs.structure.pages import Page

BLOB = "https://github.com/VijayChamakuri/conductor/blob/main/"
LINK = re.compile(r"\]\((?!https?:|#|mailto:)([^)\s]+)\)")


def on_files(files: Files, config: Any) -> Files:
    files.append(File.generated(config, "index.md", content=Path("README.md").read_text()))
    return files


def on_page_markdown(markdown: str, page: Page, config: Any, files: Files) -> str:
    page_dir = posixpath.join("docs", posixpath.dirname(page.file.src_uri))
    here = "." if page.file.generated_by else page_dir

    def fix(match: re.Match[str]) -> str:
        path = posixpath.normpath(posixpath.join(here, match.group(1)))
        target = posixpath.relpath(path, page_dir) if path.startswith("docs/") else BLOB + path
        return f"]({target})"

    return LINK.sub(fix, markdown)

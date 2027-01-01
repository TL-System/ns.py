"""Check the pages of the documentation website, in docs/content/docs.

Programs, outputs and links on a page must keep up with the code. A Python block
with a title is a complete program. If the block after it has the title "Output",
it shows what the program prints.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

PAGES = Path(__file__).resolve().parents[2] / "docs/content/docs"
FILES = sorted(PAGES.rglob("*.mdx"))

# A block of code: its language, the rest of its first line, and its text.
BLOCK = re.compile(r"^```(\w+)([^\n]*)\n(.*?)^```$", re.MULTILINE | re.DOTALL)


def name(page: Path) -> str:
    """The name of a page in the names of the tests."""
    return page.relative_to(PAGES).as_posix()


def programs(page: Path) -> list[tuple[str, str, str | None]]:
    """Return the title, the code and the output of each program on a page."""
    found = []
    blocks = [
        (language, options, text) for language, options, text in BLOCK.findall(page.read_text())
    ]

    for number, (language, options, code) in enumerate(blocks):
        title = re.search(r'title="([^"]+)"', options)
        if language == "python" and title:
            _, following, text = blocks[number + 1] if number + 1 < len(blocks) else ("", "", "")
            shown = text if 'title="Output"' in following else None
            found.append((title[1], code, shown))

    return found


def anchors(page: Path) -> set[str]:
    """Return the anchors that the website and GitHub give to the headings of a page."""
    text = BLOCK.sub("", page.read_text())
    headings = re.findall(r"^#{2,} (.+)$", text, re.MULTILINE)
    return {re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-") for heading in headings}


@pytest.mark.parametrize("page", [page for page in FILES if programs(page)], ids=name)
def test_programs_print_what_the_page_shows(page: Path, tmp_path: Path) -> None:
    for title, code, shown in programs(page):
        (tmp_path / title).write_text(code)
        result = subprocess.run(
            [sys.executable, title],
            cwd=tmp_path,
            env=os.environ | {"MPLBACKEND": "Agg"},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

        assert result.returncode == 0, f"{title}: {result.stderr}"
        if shown is not None:
            assert result.stdout == shown, title


@pytest.mark.parametrize("page", FILES, ids=name)
def test_links_lead_to_files_and_headings(page: Path) -> None:
    text = BLOCK.sub("", page.read_text())
    links = re.findall(r'\]\(([^)\s]+)\)|href="([^"]+)"', text)

    for link in (first or second for first, second in links):
        if re.match(r"[a-z]+:", link):
            continue

        # Within the website too, a link is a relative path, so that it works on GitHub.
        assert not link.startswith("/"), link
        path, _, anchor = link.partition("#")
        target = (page.parent / path).resolve() if path else page
        assert target.exists(), link
        if anchor and target.suffix == ".mdx":
            assert anchor in anchors(target), link


def menu(folder: Path) -> list[Path]:
    """Return the pages that the menu of a folder leads to, in order."""
    found = []
    for entry in json.loads((folder / "meta.json").read_text())["pages"]:
        if re.fullmatch(r"---.+---", entry):
            continue  # a heading

        target = (folder / entry).resolve()
        if target.is_dir():
            # A folder is a chapter. Its name in the menu leads to its opening page.
            found += [target / "index.mdx", *menu(target)]
        else:
            found.append(target.with_name(f"{target.name}.mdx"))
    return found


def test_the_menu_names_every_page_once() -> None:
    assert sorted(menu(PAGES)) == FILES


@pytest.mark.parametrize("page", FILES, ids=name)
def test_figures_exist_in_both_themes_and_have_a_text(page: Path) -> None:
    for figure in re.findall(r"<Figure\b.*?/>", page.read_text(), re.DOTALL):
        source = re.search(r'src="/nspy-figures/([\w-]+)\.svg"', figure)
        assert source, figure
        for file in (f"{source[1]}.svg", f"{source[1]}-dark.svg"):
            assert (PAGES.parents[1] / "public/nspy-figures" / file).is_file(), file
        assert re.search(r'alt="[^"]{20,}"', figure), figure

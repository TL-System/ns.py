# The documentation website

The pages are in [`content/docs/`](content/docs/), written in MDX. The website is
built with [Fumadocs](https://fumadocs.dev) on TanStack Start, from the same code as
[the one of Days](https://github.com/iQua/days/tree/main/docs).

It needs [Bun](https://bun.sh):

```bash
cd docs
bun install
bun run dev    # http://localhost:3000/docs
```

Before you commit a change, run `bun run types:check`, `bun run lint` and `bun run build`.

## Writing a page

- `meta.json` in each folder sets the order in the menu.
- Links are relative file paths, for example `[Quickstart](quickstart.mdx)` or
  `[the port](../../../ns/port/port.py)`, so that they work on GitHub too.
  [`links.ts`](links.ts) turns them into addresses of the website.
- A Python block with a `title` is a complete program. If the next block has the title
  `Output`, it shows what the program prints. `tests/docs/test_pages.py` runs these
  programs, compares their output, and checks all links.

## Chapters

Each folder is a chapter, and its `index.mdx` is the opening page: the question of the chapter, what
the reader can do afterwards, and its pages with one line each. The number of a chapter is part of
the title of its opening page, so `meta.json` in the folder has no title. The first page, the
quickstart and the examples stand before the chapters, and the appendix after them.

## Figures

A figure is one of three kinds, and a page shows each in the same way:
`<Figure src="/nspy-figures/NAME.svg" height={...} alt="..." />`.

**Diagrams** are drawn by [`figures/figures.py`](figures/figures.py) with the
[Excalidraw skill](https://github.com/baochunli/excalidraw):

```bash
git clone https://github.com/baochunli/excalidraw /tmp/excalidraw
EXCALIDRAW_SKILL=/tmp/excalidraw python3 figures/figures.py NAME
```

It writes `figures/NAME.excalidraw`, and from that two SVG files in `public/nspy-figures/`, for the
light and the dark theme. Without a name it draws all diagrams. You can also open an `.excalidraw`
file on [excalidraw.com](https://excalidraw.com), change it, and run the same command with `--svg`,
which draws the files as they are.

**Plots** show real runs. [`figures/plots.py`](figures/plots.py) takes the program from the page or
from `examples/`, runs it, and writes what the plot shows to `figures/data/NAME.csv`.
[`figures/plots.R`](figures/plots.R) draws this file in the look of
[`figures/theme.R`](figures/theme.R). It needs the R packages `ggplot2`, `ggpattern`, `patchwork`
and `svglite`:

```bash
uv run python docs/figures/plots.py NAME
Rscript docs/figures/plots.R NAME
```

Run both again after a change of the program, or the figure no longer shows what the page says.

**Drawings of networks**, and of blocks of data, have their nodes and paths from ns.py.
[`figures/networks.py`](figures/networks.py) draws them without R:

```bash
uv run python docs/figures/networks.py NAME
```

[`figures/colours.py`](figures/colours.py) gives each colour its meaning: the packets of the first
flow are blue in every figure, a mark is orange, a switch is green. This file,
`figures/style.py` and `figures/theme.R` are the same in Days and in ns.py.

## Fonts

The website uses the fonts of [days.sh](https://days.sh). They are licensed, so they are
not in this repository. `bun run fonts` copies them from a checkout of Days beside this
one. Without them, the pages use a font of your system.

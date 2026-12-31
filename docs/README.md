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

## Figures

The diagrams are drawn by [`figures/figures.py`](figures/figures.py) with the
[Excalidraw skill](https://github.com/baochunli/excalidraw):

```bash
git clone https://github.com/baochunli/excalidraw /tmp/excalidraw
EXCALIDRAW_SKILL=/tmp/excalidraw python3 figures/figures.py
```

It writes an `.excalidraw` file for each figure, and from that two SVG files in
`public/nspy-figures/`, for the light and the dark theme. You can also open an
`.excalidraw` file on [excalidraw.com](https://excalidraw.com), change it, and run the
same command with `--svg`, which draws the files as they are. A page shows a figure with
`<Figure src="/nspy-figures/NAME.svg" height={...} alt="..." />`. `figures/style.py` is
the same file in Days and in ns.py.

## Fonts

The website uses the fonts of [days.sh](https://days.sh). They are licensed, so they are
not in this repository. `bun run fonts` copies them from a checkout of Days beside this
one. Without them, the pages use a font of your system.

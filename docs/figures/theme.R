# The look of all data plots, light and dark. plots.R draws them: see ../README.md.
# A plot is 700 wide, and the page shows it at 608 or, on a phone, at about 350.

user_lib <- path.expand("~/Library/R/arm64/4.6/library")
if (dir.exists(user_lib)) .libPaths(c(user_lib, .libPaths()))
suppressPackageStartupMessages({
  library(ggplot2)
  library(ggpattern)
  library(patchwork)
})

TEXT <- 20      # every letter, in units of the 700
VALUE <- 18     # letters in a box
LINE <- 1.5     # mm: a curve
POINT <- 4.2    # mm: a mark on it
GRID <- 0.2     # mm

# Each colour: light, dark. A `_fill` is pale and for areas, the other is strong and for lines and letters.
COLOURS <- list(
  ink = c("#12181a", "#eaf0ee"), quiet = c("#5b676a", "#93a09e"), panel = c("#ffffff", "#12191b"),
  grid = c("#12181a", "#435155"), border = c("#12181a", "#93a09e"), edge = c("#333333", "#b9c4c2"),
  pattern = c("#999999", "#8a9696"),
  # Measured times: other simulators, Days on a CPU, Days on a GPU, and two for anything else.
  other = c("#6c8ebf", "#8fb0e0"), other_fill = c("#aed6f1", "#2f5675"),
  cpu = c("#528b8b", "#7cc0b4"), cpu_fill = c("#d5f5e3", "#2c5f4b"),
  gpu = c("#642d2b", "#d79a98"), gpu_fill = c("#d8bfd8", "#6a4a6c"),
  rest = c("#b0763c", "#e0b184"), rest_fill = c("#ffdab9", "#7d5a38"),
  more = c("#6f6fb0", "#b4b4e6"), more_fill = c("#e6e6fa", "#47476b"),
  # Runs: the meanings that these colours have in the drawings. The values are those of colours.py.
  flow1 = c("#4f8fd0", "#86bdf5"), flow1_fill = c("#b4d3ff", "#0c4a9c"),
  flow2 = c("#a5528f", "#e39ad0"), flow2_fill = c("#df7cb8", "#6f1868"),
  flow3 = c("#8a8a12", "#dedb6a"), flow3_fill = c("#ffe88d", "#896500"),
  flow4 = c("#38a3ab", "#93e6e8"), flow4_fill = c("#8fe8ea", "#04707a"),
  queue = c("#7d6fd6", "#8f80f5"), queue_fill = c("#c9bff9", "#42377a"),
  marked = c("#dd6a10", "#f79a4b"), marked_fill = c("#ffb066", "#a85208"),
  dropped = c("#a40000", "#f43d34"), paused = c("#7a5230", "#cfa27c"), paused_fill = c("#dcc3a8", "#5b4026"),
  host = c("#a5625f", "#e08a98"), host_fill = c("#ffb4b0", "#a5334d")
)
C <- lapply(COLOURS, `[`, 1)  # those of the theme that is being drawn

look <- function() {
  grid <- element_line(colour = C$grid, linewidth = GRID)
  bold <- element_text(face = "bold", size = TEXT, colour = C$ink)
  theme_linedraw() +
    theme(
      text = element_text(size = TEXT, family = "Helvetica", colour = C$ink),
      axis.text = element_text(size = TEXT, colour = C$ink),
      axis.ticks = grid, axis.ticks.length = unit(5, "pt"),
      axis.title.x = merge_element(element_text(margin = margin(t = 10)), bold),
      axis.title.y = merge_element(element_text(margin = margin(r = 8), angle = 90), bold),
      panel.grid.major = grid, panel.grid.minor = grid, panel.grid.minor.x = element_blank(),
      panel.border = element_rect(colour = C$border, fill = NA, linewidth = 0.35),
      panel.background = element_rect(fill = C$panel, colour = NA),
      plot.background = element_blank(),
      plot.title = merge_element(element_text(hjust = 0, margin = margin(b = 8)), bold),
      plot.margin = margin(6, 6, 6, 2),
      legend.position = "top", legend.justification = "left", legend.title = element_blank(),
      legend.background = element_blank(), legend.key = element_blank(),
      legend.key.size = unit(20, "pt"), legend.key.width = unit(34, "pt"),
      legend.text = element_text(size = TEXT, colour = C$ink, margin = margin(l = 6, r = 16)),
      legend.margin = margin(0, 0, 0, 0), legend.box.spacing = unit(8, "pt")
    )
}

# Panels one below the other, over the same axis.
stack <- function(..., heights = NULL, titles = NULL)
  wrap_plots(..., ncol = 1, heights = heights, axis_titles = titles) +
    plot_annotation(theme = theme(plot.background = element_blank(), plot.margin = margin(0, 0, 0, 0)))

# A curve that keeps its value until the next point, and the area below it.
steps <- function(x, y) data.frame(x = c(rbind(x, c(x[-1], x[length(x)]))), y = rep(y, each = 2))
area <- function(x, y, colour)
  list(geom_ribbon(data = steps(x, y), inherit.aes = FALSE, aes(x = x, ymin = 0, ymax = y), fill = C[[paste0(colour, "_fill")]]),
       geom_path(data = steps(x, y), inherit.aes = FALSE, aes(x = x, y = y), colour = C[[colour]], linewidth = LINE * 0.6))

# Letters in a plot have a size in mm.
pt <- function(size) size / .pt

# Boxes with a thin border for the values that a reader needs.
boxes <- function(data, mapping, ...) {
  given <- list(...)
  if (is.null(mapping$vjust) && is.null(given$vjust)) given$vjust <- -0.35
  do.call(geom_label, c(list(
    data = data, mapping = mapping, inherit.aes = FALSE, fill = C$panel, colour = C$ink, linewidth = 0.25,
    label.r = unit(0, "pt"), label.padding = unit(c(3.5, 4.5, 2.5, 4.5), "pt"), size = pt(VALUE),
    family = "Helvetica", lineheight = 0.95, show.legend = FALSE
  ), given))
}

# Words beside a curve, in its colour.
words <- function(x, y, label, colour = "ink", hjust = 0, vjust = 0.5, ...)
  annotate("text", x = x, y = y, label = label, colour = C[[colour]], hjust = hjust, vjust = vjust,
           size = pt(TEXT), family = "Helvetica", lineheight = 0.95, ...)

# Bars with a dark outline: diagonal lines for other simulators, dots for Days, nothing for the rest.
# `data` has x, width, low, high and role.
bars <- function(data, spacing = 0.035) {
  density <- c(other = 0.02, cpu = 0.11, gpu = 0.11, rest = 0, more = 0)
  pattern <- c(other = "stripe", cpu = "circle", gpu = "circle", rest = "none", more = "none")
  list(
    geom_rect_pattern(
      data = data, inherit.aes = FALSE,
      aes(xmin = x - width / 2, xmax = x + width / 2, ymin = low, ymax = high, fill = role, pattern = role, pattern_density = role),
      colour = C$edge, linewidth = 0.35, pattern_colour = C$pattern, pattern_fill = C$pattern,
      pattern_spacing = spacing, pattern_size = 0.2, pattern_key_scale_factor = 0.5
    ),
    scale_fill_manual(values = unlist(setNames(C[paste0(names(pattern), "_fill")], names(pattern)))),
    scale_pattern_manual(values = pattern),
    scale_pattern_density_manual(values = density)
  )
}

times <- function(r) paste0(ifelse(r >= 99.95, plain(round(r)), ifelse(r >= 0.995, sprintf("%.1f", r), sprintf("%.2f", r))), "\u00d7")
secs <- function(s) paste(ifelse(s >= 99.95, plain(round(s)), ifelse(s >= 9.995, sprintf("%.1f", s), sprintf("%.2f", s))), "s")
plain <- function(v) format(v, big.mark = ",", scientific = FALSE, trim = TRUE, drop0trailing = TRUE)

# Names at the ends of curves: moved apart until each has `gap`, in the unit of the axis.
apart <- function(y, gap) {
  o <- order(y)
  z <- y[o]
  for (k in 1:200) for (i in seq_along(z)[-1]) {
    lack <- gap - (z[i] - z[i - 1])
    if (lack > 1e-9) z[c(i - 1, i)] <- z[c(i - 1, i)] + c(-lack, lack) / 2
  }
  replace(y, o, z)
}

here <- dirname(normalizePath(sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))))
table_of <- function(name) read.csv(file.path(here, "data", paste0(name, ".csv")), stringsAsFactors = FALSE)

# Draws plot() of data/NAME.csv as NAME.svg and NAME-dark.svg. The letters stay letters. A comment in the file
# has the hash of the data, so that a check can tell without R whether the picture belongs to them.
draw <- function(name, height, plot) {
  hash <- tools::sha256sum(file.path(here, "data", paste0(name, ".csv")))
  for (dark in c(FALSE, TRUE)) {
    C <<- lapply(COLOURS, `[`, 1 + dark)
    file <- file.path(here, "../public/figures", paste0(name, if (dark) "-dark", ".svg"))
    svglite::svglite(file, width = 700 / 72, height = height / 72, bg = "transparent")
    print(plot(table_of(name)))
    dev.off()
    s <- paste(readLines(file), collapse = "\n")
    s <- gsub("font-family: \"?Helvetica\"?", "font-family: Helvetica, Arial, \"Liberation Sans\", sans-serif", s)
    s <- sub("width='([0-9.]+)pt' height='([0-9.]+)pt'", "width='\\1' height='\\2'", s)
    s <- sub("(<svg [^>]*>)", sprintf("\\1\n<!-- %s.csv sha256 %s -->", name, hash), s)
    writeLines(s, file)
  }
  cat(name, height, "\n")
}

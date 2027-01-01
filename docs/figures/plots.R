# All data plots: Rscript figures/plots.R [NAME...]. Each reads data/NAME.csv, which plots.py writes from a run.

source(file.path(dirname(sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))), "theme.R"))
FIGURES <- list()

# ---- Parts that several plots share ----

# The look of the theme, with room for the last number of the axis.
view <- function() look() + theme(plot.margin = margin(6, 16, 6, 2))

# The marks of one kind, such as "line", with y as a number.
of <- function(d, mark, series = NULL, panel = NULL) {
  p <- d[d$mark == mark & (is.null(series) | d$series %in% series) & (is.null(panel) | d$panel %in% panel), ]
  p$y <- suppressWarnings(as.numeric(p$y))
  p
}
curve <- function(p, colour, width = 1, type = "solid") {
  if (p$mark[1] == "steps") p <- steps(p$x, p$y)
  geom_path(data = p, inherit.aes = FALSE, aes(x = x, y = y), colour = C[[colour]], linewidth = LINE * width, linetype = type)
}
level <- function(y, colour = "quiet") geom_hline(yintercept = y, colour = C[[colour]], linetype = "22", linewidth = LINE * 0.7)
crosses <- function(p, size = 1) geom_point(data = p, inherit.aes = FALSE, aes(x = x, y = y), shape = 4, size = POINT * 0.75 * size, stroke = 1.3, colour = C$dropped)
dots <- function(p, colour, size = 1)
  geom_point(data = p, inherit.aes = FALSE, aes(x = x, y = y), shape = 21, size = POINT * size, stroke = 0.6, colour = C$edge, fill = C[[paste0(colour, "_fill")]])
over <- function(title, breaks, limits = range(breaks), end = 0.01)
  scale_x_continuous(title, breaks = breaks, limits = limits, expand = expansion(c(0, end)), labels = plain)
up <- function(title, breaks, limits = range(breaks))
  scale_y_continuous(title, breaks = breaks, limits = limits, expand = expansion(0), labels = plain)
bare <- function() theme(axis.text.x = element_blank(), axis.title.x = element_blank())

# Rows of boxes along an axis. `p` has x, xend, row (1 is the first one), role, and words in `label`.
strips <- function(p, names, half = 0.4) {
  p$ymin <- p$row - half; p$ymax <- p$row + half
  C$open_fill <- C$panel  # an empty box: nothing happens
  fills <- unlist(C[paste0(unique(p$role), "_fill")]); names(fills) <- unique(p$role)
  list(
    geom_rect(data = p, inherit.aes = FALSE, aes(xmin = x, xmax = xend, ymin = ymin, ymax = ymax, fill = role), colour = C$edge, linewidth = 0.35),
    geom_text(data = p, inherit.aes = FALSE, aes(x = (x + xend) / 2, y = row, label = label), size = pt(TEXT), colour = C$ink, family = "Helvetica", lineheight = 0.9),
    scale_fill_manual(values = fills),
    scale_y_reverse(NULL, breaks = seq_along(names), labels = names, limits = c(length(names) + 0.6, 0.4), expand = expansion(0))
  )
}
flat <- function() theme(legend.position = "none", panel.grid.major.y = element_blank(), panel.grid.minor.y = element_blank())
named <- function(colours) sapply(colours, function(k) C[[k]])

# ---- Start and chapter 2 ----

FIGURES$`quickstart-queue` <- list(height = 640, plot = function(d) {
  rooms <- unique(d$panel)
  parts <- lapply(rooms, function(r) {
    q <- of(d, "steps", panel = r); most <- max(q$y); last <- r == rooms[3]
    peak <- data.frame(x = 78, y = most, label = paste(most, "packets"))
    ggplot() + area(q$x, q$y, "queue") + crosses(of(d, "cross", panel = r)) +
      (if (last) boxes(peak, aes(x, y, label = label), vjust = -0.4)) +
      over(if (last) "Time (ms)" else NULL, seq(0, 200, 50)) + up("Packets", if (last) c(0, 125, 250) else c(0, most / 2, most), c(0, most * 1.35)) +
      labs(title = sub("room", "Room", r)) + view() + (if (!last) bare())
  })
  do.call(stack, parts)
})

FIGURES$sources <- list(height = 430, plot = function(d) {
  kinds <- unique(d$series)
  p <- of(d, "bar"); p$row <- match(p$series, kinds); p$role <- paste0("flow", p$row)
  ggplot(p) +
    geom_rect(aes(xmin = x - 0.35, xmax = x + 0.35, ymin = -row, ymax = -row + 0.75 * y / 1000, fill = role), colour = C$edge, linewidth = 0.3) +
    scale_fill_manual(values = named(c(flow1 = "flow1_fill", flow2 = "flow2_fill", flow3 = "flow3_fill", flow4 = "flow4_fill"))) +
    scale_y_continuous(NULL, breaks = -(1:4), labels = kinds, limits = c(-4.15, 0), expand = expansion(0)) +
    over("Time (ms)", seq(0, 100, 20), c(-1, 101)) + view() +
    theme(legend.position = "none", panel.grid.minor.y = element_blank(), axis.text.y = element_text(vjust = -0.6))
})

FIGURES$monitors <- list(height = 460, plot = function(d) {
  q <- of(d, "steps")
  two <- of(d, "dot")
  ggplot() + curve(q, "queue") +
    geom_point(data = two, aes(x, y, fill = series), shape = 21, size = POINT * 1.25, stroke = 0.6, colour = C$edge) +
    scale_fill_manual(values = named(c(PortMonitor = "flow1_fill", ServerMonitor = "flow2_fill")),
                      labels = c("PortMonitor: all that have a place", "ServerMonitor: those that wait")) +
    guides(fill = guide_legend(ncol = 1)) +
    over("Time (s)", 0:4, c(0, 4.8)) + up("Packets at the output", 0:4, c(-0.25, 4.4)) + view()
})

FIGURES$`shared-places` <- list(height = 620, plot = function(d) {
  panels <- unique(d$panel)
  one <- function(k) {
    q <- of(d, "steps", panel = panels[k]); lost <- of(d, "cross", panel = panels[k])
    top <- if (k == 1) 12 else 8
    ggplot() + area(q$x, q$y, "queue") + level(4) + words(12.3, 4.1, "4 places", "quiet", hjust = 1, vjust = -0.3) +
      (if (nrow(lost)) list(crosses(lost), words(3, 6, paste(nrow(lost), "packets dropped"), "dropped"))
       else words(4.6, 10.4, "nothing dropped, no limit")) +
      over(if (k == 2) "Time (ms)" else NULL, seq(0, 12, 2), c(0, 12.5)) + up("Packets", seq(0, 12, if (k == 1) 2 else 4), c(0, top)) +
      labs(title = c("Two stages", "One buffer")[k]) + view() + (if (k == 1) bare())
  }
  stack(one(1), one(2), heights = c(1.25, 1))
})

FIGURES$`own-scheduler` <- list(height = 330, plot = function(d) {
  p <- d; p$row <- match(p$y, unique(p$y)); p$role <- p$series
  p$label <- ifelse(p$label > 100, p$label, "")
  mean_ms <- tapply(p$xend, p$row, mean)
  note <- data.frame(row = 1:2, label = sprintf("%.2f ms", mean_ms))
  ggplot() + strips(p, c("In order of\narrival", "Shortest\nfirst"), 0.34) +
    boxes(note, aes(x = 3.72, y = row, label = label), vjust = 0.5) +
    words(3.72, 0.47, "average", "quiet", hjust = 0.5) +
    over("Time (ms)", 0:3, c(0, 4.05), 0) + view() + flat()
})

# ---- Chapter 3 ----

FIGURES$schedulers <- list(height = 440, plot = function(d) {
  p <- d; kinds <- unique(p$y); p$row <- match(p$y, kinds); p$role <- p$series
  ggplot() + strips(p, sub("VirtualClock", "Virtual Clock", kinds)) + over("Time (s)", 0:8, end = 0) + view() + flat()
})

FIGURES$red <- list(height = 480, plot = function(d) {
  ggplot() + level(15) + level(5) + curve(of(d, "steps", "queue"), "queue", 0.5) + curve(of(d, "steps", "average"), "flow1") +
    crosses(of(d, "cross"), 0.7) +
    words(66, 17.6, "dropped", "dropped") + words(99, 14.9, "max_threshold", "quiet", 1, -0.4) + words(99, 5, "min_threshold", "quiet", 1, -0.4) +
    words(72, 8.5, "queue", "queue") + words(76, 13.4, "average", "flow1") +
    over("Time (s)", seq(0, 100, 20)) + up("Packets", seq(0, 15, 5), c(0, 19)) + view()
})

FIGURES$`ecn-run` <- list(height = 480, plot = function(d) {
  two <- of(d, "dot")
  ggplot() + level(2) + level(6, "marked") + level(8, "dropped") + curve(of(d, "steps"), "queue") +
    geom_point(data = two, aes(x, y, fill = series), shape = 21, size = POINT, stroke = 0.6, colour = C$edge) + crosses(of(d, "cross")) +
    scale_fill_manual(values = named(c("no mark" = "flow1_fill", mark = "marked_fill")), labels = c("arrives, no mark", "arrives, marked"), limits = c("no mark", "mark")) +
    words(18.8, 2, "kmin", "quiet", 1, -0.4) + words(18.8, 6, "kmax", "marked", 1, -0.4) + words(18.8, 8, "capacity", "dropped", 1, -0.4) +
    over("Time (\u00b5s)", seq(0, 18, 2), c(0, 19)) + up("Bytes waiting (kB)", seq(0, 10, 2), c(0, 10)) + view()
})

FIGURES$`ecn-ramp` <- list(height = 430, plot = function(d) {
  seen <- of(d, "dot"); told <- seen[seen$x %in% 3:5, ]
  ggplot() + curve(of(d, "line", "below kmax"), "marked") + curve(of(d, "line", "above kmax"), "marked") +
    annotate("segment", x = 6, xend = 6, y = 0.5, yend = 1, colour = C$marked, linetype = "22", linewidth = LINE * 0.7) +
    dots(seen, "marked") + boxes(told, aes(x, y, label = sprintf("%.2f", y)), vjust = -0.6) +
    words(2, 0.05, "kmin", "quiet", 0.7, 0) + words(6.15, 0.5, "pmax at kmax", "quiet") +
    over("Depth on arrival (kB)", seq(0, 8, 2), c(0, 8.4)) + up("Share marked", c(0, 0.5, 1), c(-0.04, 1.08)) + view()
})

FIGURES$`group-shares` <- list(height = 500, plot = function(d) {
  d$y <- factor(d$y, levels = c("one level", "two levels")); roles <- c("video a" = "flow1", "video b" = "flow2", "mail a" = "flow3", "mail b" = "flow4")
  one <- function(k) {
    p <- d[d$panel == unique(d$panel)[k] & d$x > 0.5, ]
    p$row <- as.integer(p$y); p$role <- roles[p$series]
    p$xend <- ave(p$x, p$row, FUN = cumsum); p$label <- paste0(p$series, "\n", round(p$x)); p$x <- p$xend - p$x
    ggplot() + strips(p, c("One level", "Two levels"), 0.42) + over(if (k == 2) "Throughput (Mbit/s)" else NULL, seq(0, 12, 2), end = 0) +
      labs(title = c("All four send", "Video a has stopped")[k]) + view() + flat() + (if (k == 1) bare())
  }
  stack(one(1), one(2))
})

FIGURES$incast <- list(height = 500, plot = function(d) {
  roles <- c(PFC = "paused", credits = "flow3", trimming = "flow1", dropping = "dropped")
  lines <- lapply(names(roles), function(k) curve(of(d, "steps", k), roles[[k]], 0.75))
  top <- do.call(rbind, lapply(names(roles)[1:3], function(k) { p <- of(d, "steps", k); data.frame(x = c(PFC = 0.018, credits = 0.1, trimming = 0.08)[[k]], y = max(p$y)) }))
  ggplot() + lines + boxes(top, aes(x, y, label = paste(round(y), "kB"))) +
    words(0.097, 375, "PFC", "paused") + words(0.127, 130, "credits", "flow3") + words(0.143, 50, "trimming", "flow1") +
    words(0.026, 24, "dropping: done at 6 ms", "dropped") +
    over("Time (ms)", seq(0, 0.2, 0.05), end = 0.02) + up("Bytes in the queue (kB)", seq(0, 400, 100), c(0, 470)) + view()
})

# ---- Chapter 4 ----

FIGURES$spraying <- list(height = 420, plot = function(d) {
  modes <- unique(d$y); cores <- sort(unique(d$panel))
  p <- do.call(rbind, lapply(seq_len(nrow(d)), function(i) if (d$x[i] > 0) data.frame(core = match(d$panel[i], cores), row = match(d$y[i], modes), k = seq_len(d$x[i]), role = d$series[i])))
  p$left <- p$core + (p$k - 1) * 0.11
  ggplot(p) + geom_rect(aes(xmin = left, xmax = left + 0.085, ymin = row - 0.26, ymax = row + 0.26, fill = role), colour = C$edge, linewidth = 0.3) +
    scale_fill_manual(values = named(c(flow1 = "flow1_fill", marked = "marked_fill")), labels = c("packet", "packet with a mark"), limits = c("flow1", "marked")) +
    scale_x_continuous(NULL, breaks = 1:5 - 0.04, labels = NULL, limits = c(0.96, 4.96), expand = expansion(0), sec.axis = sec_axis(~., breaks = 1:4 + 0.46, labels = paste("Core", 0:3))) +
    scale_y_reverse(NULL, breaks = seq_along(modes), labels = modes, limits = c(5.5, 0.5), expand = expansion(0)) + view() +
    theme(panel.grid.major.y = element_blank(), panel.grid.minor.y = element_blank(), axis.ticks.x = element_blank(), legend.box.spacing = unit(16, "pt"))
})

FIGURES$routings <- list(height = 470, plot = function(d) {
  roles <- c(ECMP = "flow2", random = "flow1", adaptive = "queue")
  ggplot() + lapply(names(roles), function(k) curve(of(d, "line", k), roles[[k]], 0.75)) +
    boxes(data.frame(x = 80, y = 75, label = "75 kB"), aes(x, y, label = label)) +
    words(96, 66, "ECMP", "flow2") + words(93, 20, "random spraying", "flow1") + words(93, 6, "adaptive", "queue") +
    over("Time (\u00b5s)", seq(0, 160, 40), c(0, 170)) + up("Longest queue (kB)", seq(0, 80, 20), c(0, 92)) + view()
})

# ---- Chapter 5 ----

FIGURES$`tcp-window` <- list(height = 560, plot = function(d) {
  one <- function(k) {
    name <- c("Reno", "CUBIC")[k]
    ggplot() + level(124) + curve(of(d, "line", name), c("flow1", "flow2")[k], 0.8) + words(2.98, 124, "path and queue are full", "quiet", 1, -0.5) +
      over(if (k == 2) "Time (s)" else NULL, 0:3) + up("Packets", c(0, 60, 120), c(0, 165)) + labs(title = paste(name, "window")) + view() + (if (k == 1) bare())
  }
  stack(one(1), one(2))
})

FIGURES$`tcp-queues` <- list(height = 800, plot = function(d) {
  names <- c("Reno", "CUBIC", "DCTCP", "BBR")
  parts <- lapply(names, function(n) {
    q <- of(d, "line", n)
    ggplot() + geom_area(data = q, aes(x, y), fill = C$queue_fill) + curve(q, "queue", 0.6) +
      (if (n == "DCTCP") list(level(12, "marked"), words(2.98, 12, "marks from 12 on", "marked", 1, -0.6))) +
      over(if (n == "BBR") "Time (s)" else NULL, 0:3) + up("Packets", c(0, 62), c(0, 68)) + labs(title = n) + view() + (if (n != "BBR") bare())
  })
  do.call(stack, parts)
})

FIGURES$sack <- list(height = 440, plot = function(d) {
  p <- of(d, "dot"); p$title <- factor(ifelse(p$panel == "SackTCP", "With SACK", "Without"), levels = c("Without", "With SACK"))
  ggplot(p[order(p$series == "again"), ], aes(x, y, colour = series, size = series)) + geom_point() + facet_wrap(~title) +
    scale_colour_manual(values = named(c(first = "flow1", again = "marked")), labels = c("sent", "sent again"), limits = c("first", "again")) +
    scale_size_manual(values = c(first = 1.3, again = 2.6), labels = c("sent", "sent again"), limits = c("first", "again")) +
    guides(colour = guide_legend(override.aes = list(size = 4))) +
    over("Time (ms)", seq(0, 20, 5), c(0, 24)) + up("Segment", seq(0, 200, 50), c(0, 205)) + view() +
    theme(strip.background = element_blank(), strip.text = element_text(face = "bold", size = TEXT, colour = C$ink, hjust = 0), panel.spacing = unit(18, "pt"))
})

FIGURES$bbr <- list(height = 480, plot = function(d) {
  b <- of(d, "band"); b$role <- c(startup = "flow4", drain = "flow3", cruise = "flow1", refill = "flow4", up = "flow2", down = "flow3")[b$series]
  fills <- named(c(flow1 = "flow1_fill", flow2 = "flow2_fill", flow3 = "flow3_fill", flow4 = "flow4_fill"))
  wide <- b[b$xend - b$x > 30, ]
  ggplot() + geom_rect(data = b, aes(xmin = x, xmax = xend, ymin = 0, ymax = 33, fill = role), alpha = 0.55) + scale_fill_manual(values = fills) +
    level(11) + words(150, 9, "one BDP", "quiet") + curve(of(d, "line"), "flow1") +
    geom_text(data = wide, aes(x = (x + xend) / 2, y = 30.6, label = series), size = pt(TEXT), colour = C$ink, family = "Helvetica") +
    over("Time (ms)", seq(0, 400, 100), c(0, 462)) + up("Packets in flight", c(0, 11, 22), c(0, 33)) + view() + theme(legend.position = "none")
})

FIGURES$`dcqcn-rate` <- list(height = 470, plot = function(d) {
  ggplot() + level(4) + curve(of(d, "steps", "flow 0"), "flow1", 2) + curve(of(d, "steps", "flow 1"), "flow2", 0.7) +
    words(3.5, 6.6, "flow 0", "flow1") + words(2.6, 2.4, "flow 1, done at 2.5 ms", "flow2") + words(5.5, 4, "half of the link", "quiet", 1, -0.5) +
    over("Time (ms)", 0:5, c(0, 5.6)) + up("Rate (Gbit/s)", seq(0, 8, 2), c(0, 8.8)) + view()
})

FIGURES$`hpcc-queue` <- list(height = 470, plot = function(d) {
  p <- of(d, "line", "without"); top <- p[which.max(p$y), ]
  ggplot() + curve(p, "dropped") + curve(of(d, "line", "HPCC"), "queue") + boxes(top, aes(x, y, label = y)) +
    words(185, 640, "without HPCC", "dropped", 1) + words(300, 60, "HPCC: soon at most 3 packets", "queue") +
    over("Time (\u00b5s)", seq(0, 600, 100), end = 0.02) + up("Packets in the queue", seq(0, 800, 200), c(0, 900)) + view()
})

FIGURES$swift <- list(height = 560, plot = function(d) {
  a <- ggplot() + level(of(d, "level")$y) + curve(of(d, "steps", "delay"), "flow1") + words(398, 10, "target", "quiet", 1, -0.9) +
    over(NULL, seq(0, 400, 100), end = 0.01) + up("Delay (\u00b5s)", seq(0, 30, 10), c(0, 35)) + labs(title = "Smoothed delay") + view() + bare()
  b <- ggplot() + curve(of(d, "steps", "window"), "flow2") + over("Time (\u00b5s)", seq(0, 400, 100), end = 0.01) + up("Packets", c(0, 8, 16), c(0, 18)) + labs(title = "Window") + view()
  stack(a, b, heights = c(1.3, 1))
})

FIGURES$falcon <- list(height = 400, plot = function(d) {
  p <- d; times <- unique(p$y); p$row <- match(p$y, times); miss <- p[p$series == "missing", ]; miss$y <- miss$row
  ggplot(p) + geom_rect(aes(xmin = x - 0.43, xmax = x + 0.43, ymin = row - 0.4, ymax = row + 0.4, fill = series), colour = C$edge, linewidth = 0.3) + crosses(miss) +
    scale_fill_manual(values = c(arrived = C$flow1_fill, missing = C$panel, open = C$panel)) +
    scale_x_continuous("Packet", breaks = seq(0, 19, 1), labels = function(v) ifelse(v %% 2 == 1, v, ""), limits = c(-0.6, 19.6), expand = expansion(0)) +
    scale_y_reverse("Time (\u00b5s)", breaks = seq_along(times), labels = sprintf("%.1f", as.numeric(times)), limits = c(6.55, 0.45), expand = expansion(0)) + view() +
    theme(legend.position = "none", panel.grid.major = element_blank(), panel.grid.minor = element_blank())
})

FIGURES$nscc <- list(height = 450, plot = function(d) {
  ggplot() + level(29) + curve(of(d, "steps", "a"), "flow1", 2) + curve(of(d, "steps", "b"), "flow2", 0.7) +
    words(10, 78, "a alone", "flow1") + words(104, 94, "b starts", "flow2") + words(398, 29, "half of the path", "quiet", 1, -0.5) +
    over("Time (\u00b5s)", seq(0, 400, 100)) + up("Window (kB)", seq(0, 80, 20), c(0, 102)) + view()
})

FIGURES$own <- list(height = 470, plot = function(d) {
  ggplot() + curve(of(d, "line", "Gentle"), "flow1", 0.8) + curve(of(d, "line", "Reno"), "flow2", 0.8) +
    words(20, 57, "Gentle", "flow1") + words(20, 29, "Reno", "flow2") +
    over("Time (s)", seq(0, 30, 5)) + up("Window (packets)", seq(0, 60, 20), c(0, 66)) + view()
})

# ---- Chapters 6 to 8 ----

FIGURES$schedules <- list(height = 1000, plot = function(d) {
  p <- of(d, "message"); p$to <- as.numeric(p$label)
  names <- unique(p$panel); big <- function(s) paste0(toupper(substr(s, 1, 1)), substring(s, 2))
  p$title <- factor(big(p$panel), levels = big(names))
  ggplot(p) + geom_segment(aes(x = x, y = y, xend = xend, yend = to, colour = series), linewidth = LINE * 0.6) + geom_point(aes(xend, to, colour = series), size = POINT * 0.5) +
    facet_wrap(~title, ncol = 2) +
    scale_colour_manual(values = named(c(adds = "flow1", keeps = "flow2")), labels = c("the receiver adds it", "the receiver keeps it")) +
    scale_y_reverse("Rank", breaks = 0:3, limits = c(3.35, -0.35), expand = expansion(0), minor_breaks = NULL) + over("Time (\u00b5s)", seq(0, 150, 50), c(-3, 173)) + view() +
    theme(strip.background = element_blank(), strip.text = element_text(face = "bold", size = TEXT, colour = C$ink, hjust = 0), panel.spacing.x = unit(18, "pt"))
})

FIGURES$`clear-to-send` <- list(height = 380, plot = function(d) {
  p <- d; p$row <- ifelse(p$y == "buffer 1", 2, 3); data <- p[p$series == "chunk", ]; cts <- p[p$series != "chunk", ]
  data$role <- "flow1"; data$label <- paste("chunk", data$label)
  wait <- data.frame(x = 0, xend = 50, row = 1, role = "open", label = "waits for rank 1")
  keep <- c("x", "xend", "row", "role", "label")
  ggplot() + geom_segment(data = cts, aes(x = x, y = row - 0.34, xend = xend, yend = 1.34), colour = C$ink, linetype = "22", linewidth = LINE * 0.6) +
    strips(rbind(wait, data[keep]), c("Rank 0", "Rank 1,\nbuffer 1", "Rank 1,\nbuffer 2"), 0.34) + words(48, 1.75, "clear-to-send", "ink", 1) +
    over("Time (\u00b5s)", seq(0, 100, 20), c(0, 104), 0) + view() + flat()
})

FIGURES$training <- list(height = 400, plot = function(d) {
  p <- of(d, "box"); p <- p[p$xend > p$x, ]; p$row <- p$y + 1
  p$role <- c(computes = "host", waits = "open", AllReduce = "flow1")[p$series]; p$label <- ""
  ggplot() + strips(p, paste("Rank", 0:3), 0.36) +
    scale_fill_manual(values = named(c(host = "host_fill", open = "panel", flow1 = "flow1_fill")), labels = c("computes", "waits for rank 2", "AllReduce"), limits = c("host", "open", "flow1")) +
    over("Time (\u00b5s)", seq(0, 700, 100), c(0, 730), 0) + view() + theme(panel.grid.major.y = element_blank(), panel.grid.minor.y = element_blank())
})

FIGURES$record <- list(height = 520, plot = function(d) {
  one <- function(k) {
    p <- d[d$panel == c("Days", "ns.py")[k], ]; links <- c("link 0", "link 3", "link 4"); p$row <- match(p$y, links)
    p$role <- p$series
    ggplot() + strips(p, sub("link", "Link", links), 0.36) + over(if (k == 2) "Time (\u00b5s)" else NULL, 0:8, c(0, 8.4), 0) + labs(title = c("Days", "ns.py")[k]) + view() + flat() + (if (k == 1) bare())
  }
  stack(one(1), one(2))
})

FIGURES$`against-ns3` <- list(height = 480, plot = function(d) {
  cases <- unique(d$y); k <- match(d$y, cases)
  p <- data.frame(x = k + ifelse(d$series == "ns-3", -0.2, 0.2), width = 0.4, low = 0, high = d$x, role = ifelse(d$series == "ns-3", "other", "rest"), ours = d$series == "ns.py")
  p$label <- ifelse(p$ours, paste0(secs(p$high), "\n", sprintf("%.1f\u00d7", d$x / ave(ifelse(d$series == "ns-3", d$x, NA), k, FUN = function(v) max(v, na.rm = TRUE)))), secs(p$high))
  ggplot() + bars(p) + boxes(p, aes(x, high, label = label), vjust = -0.15) +
    scale_fill_manual(values = named(c(other = "other_fill", rest = "rest_fill")), labels = c("ns-3", "ns.py")) +
    scale_pattern_manual(values = c(other = "stripe", rest = "none"), labels = c("ns-3", "ns.py")) +
    scale_pattern_density_manual(values = c(other = 0.02, rest = 0), labels = c("ns-3", "ns.py")) +
    scale_x_continuous(NULL, breaks = 1:4, labels = sub(", ", ",\n", cases), limits = c(0.5, 4.5), expand = expansion(0)) +
    up("Running time (seconds)", 0:7, c(0, 7.6)) + view() + theme(axis.text.x = element_text(lineheight = 0.95))
})

FIGURES$`event-cost` <- list(height = 400, plot = function(d) {
  n <- nrow(d); p <- rbind(data.frame(x = 0, xend = 1000, row = 1:n, role = "flow1", label = ""), data.frame(x = 1000, xend = d$x, row = 1:n, role = "marked", label = "")[d$x > 1000, ])
  ends <- data.frame(x = d$x, row = 1:n)
  ggplot() + strips(p, sub("^(.)", "\\U\\1", d$y, perl = TRUE), 0.33) + boxes(ends, aes(x, row, label = plain(x)), hjust = -0.15, vjust = 0.5) +
    over("Events for 1,000 packets", seq(0, 4000, 1000), c(0, 4700), 0) + view() + flat()
})

FIGURES$sweep <- list(height = 470, plot = function(d) {
  p <- of(d, "dot"); p$role <- paste0("flow", match(p$x, sort(unique(p$x)))); middle <- aggregate(y ~ x, p, mean)
  ggplot() + curve(of(d, "line"), "quiet", 0.7, "22") +
    geom_point(data = p, aes(x, y, fill = role), shape = 21, size = POINT, stroke = 0.6, colour = C$edge) +
    scale_fill_manual(values = named(c(flow1 = "flow1_fill", flow2 = "flow2_fill", flow3 = "flow3_fill", flow4 = "flow4_fill"))) +
    boxes(middle, aes(x, y, label = sprintf("%.2f", y)), hjust = 1.25, vjust = -0.3) + words(0.7, 2.3, "theory", "quiet") +
    over("Load", seq(0, 0.8, 0.2), c(0, 0.9)) + up("Mean delay (s)", 0:6, c(0, 6.3)) + view() + theme(legend.position = "none")
})

# The theme is the same file as in the documentation of Days, and draws into public/figures. Here the
# figures are in public/nspy-figures.
drawn <- file.path(here, "../public/figures")
dir.create(drawn)
wanted <- commandArgs(TRUE)
for (name in if (length(wanted)) wanted else names(FIGURES)) {
  draw(name, FIGURES[[name]]$height, FIGURES[[name]]$plot)
  for (file in paste0(name, c(".svg", "-dark.svg"))) file.rename(file.path(drawn, file), file.path(here, "../public/nspy-figures", file))
}
unlink(drawn, recursive = TRUE)

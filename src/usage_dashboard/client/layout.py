"""Resolution-independent layout model for the touch GUI.

This is the *what to draw*, computed purely from readings and the screen size —
no pygame, no I/O — so it can be unit-tested. ``gui.py`` is the thin layer that
blits these descriptors and routes touches through :func:`hit_test`.

Geometry is derived from the screen dimensions (margins/fonts as fractions), so
the same code lays out an 800x480 panel, a portrait 720x1280, or a dev window.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from usage_dashboard.client import format as fmt
from usage_dashboard.shared.models import (
    ALERT_CRIT,
    ALERT_WARN,
    ModelUsage,
    Provider,
    Reading,
    ReadingStatus,
)
from usage_dashboard.shared.offpeak import (
    zai_is_peak,
    zai_peak_label,
)

# Fixed tile order so a provider always lands in the same place frame to frame.
# A provider absent from this list gets no tile: CLAUDE_WORK folds into the
# CLAUDE tile as a second, muted set of bars.
_PROVIDER_ORDER: list[Provider] = [
    Provider.CLAUDE,
    Provider.CODEX,
    Provider.ANTIGRAVITY,
    Provider.ZAI,
    Provider.OLLAMA,
]

# Adjacent providers rendered half-width, sharing one row to free vertical
# space. Pairs are explicit rather than "any two members of a set" so that one
# absent provider never re-pairs its neighbours: without Antigravity, Codex
# keeps its full-width row instead of pairing up with z.ai.
_PAIRED_ROWS: frozenset[tuple[Provider, Provider]] = frozenset({
    (Provider.CODEX, Provider.ANTIGRAVITY),
    (Provider.ZAI, Provider.OLLAMA),
})

# Pairs whose half-width tiles show only weekly windows (owner request,
# 2026-11-01): the weekly limits are the ones that run out for Codex and
# Gemini 4 Argon, and dropping the 5h bars keeps the shared row short. The
# detail view still lists every window.
_WEEKLY_ONLY_ROWS: frozenset[tuple[Provider, Provider]] = frozenset({
    (Provider.CODEX, Provider.ANTIGRAVITY),
})

# Tile titles where the enum value is not what the tile measures. The
# Antigravity tile's bars are the Gemini pool plus Gemini 4 Argon.
_TILE_NAMES: dict[Provider, str] = {
    Provider.ANTIGRAVITY: "GEMINI",
}


def _tile_name(provider: Provider) -> str:
    return _TILE_NAMES.get(provider, provider.value.upper())
# Below this per-cell width, the label/reset columns leave an unhelpful sliver
# for a bar even with compact labels.
_MIN_PAIRED_TILE_WIDTH = 150

# The two smallest supported fallback framebuffers cannot give four normal
# tiles a full text row each. At this size the renderer switches to a summary
# tile (percentages only, reset countdowns omitted) and this module lays the
# tiles out according to the orientation instead of allowing bar rows to
# collapse into one another.
_ULTRA_COMPACT_MAX_EDGE = 320

# Pygame coordinates are pixels, so this is also the minimum useful finger
# target on the touch panel.  Keeping it in the geometry module lets the
# renderer and layout tests use the same contract.
MIN_TOUCH_TARGET = 44
_NARROW_OVERLAY_PAD = 8

Color = tuple[int, int, int]


@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    w: int
    h: int

    def contains(self, px: int, py: int) -> bool:
        return self.x <= px < self.x + self.w and self.y <= py < self.y + self.h


@dataclass(frozen=True)
class BarSpec:
    label: str
    percent_text: str
    fraction: float  # 0.0–1.0 of the track to fill
    color: Color
    reset_text: str
    reset_highlight: bool
    account: str = ""   # non-empty (e.g. "work") tags a second account's bars
    muted: bool = False  # render the fill quieter (the secondary account)


@dataclass(frozen=True)
class TileSpec:
    provider: Provider
    title: str           # includes any [stale]/[offline] suffix
    rect: Rect
    bars: list[BarSpec]
    detail: str | None   # quota-less providers show this instead of bars
    accent: Color        # worst-of bar colours, for a status edge
    subtitle: str = ""   # right-aligned model breakdown for the tile header
    compact: bool = False  # half-width paired tile: S/W labels, bare countdown
    title_color: Color = fmt.TEXT  # off-peak tint for plans with peak windows
    # Colour for the quota-less ``detail`` line, tinted by the volume alert the
    # same way the detail view tints it. Irrelevant when ``detail`` is None.
    detail_color: Color = fmt.TEXT
    # Subtitle tint. Defaults to gray (Ollama's model breakdown is neutral
    # information), but the z.ai subtitle is the peak-window countdown — the
    # same signal as title_color — so it matches the title rather than reading
    # as unrelated grey text. Quota reset countdowns are deliberately NOT
    # tinted this way: they answer a different question.
    subtitle_color: Color = fmt.GRAY
    # Tiny (240x320 / 320x240) displays draw a two-line percentage summary
    # instead of individual bars and reset columns. Keep ``bars`` populated so
    # the detail view and status colouring retain the complete reading.
    ultra_compact: bool = False
    # Short provider label and status marker used only by the tiny summary tile.
    # ``title`` remains the full, semantic title for normal rendering/tests.
    compact_title: str = ""
    status_marker: str = ""
    status_marker_color: Color = fmt.GRAY


@dataclass(frozen=True)
class MainLayout:
    size: tuple[int, int]
    tiles: list[TileSpec]
    status_text: str
    status_rect: Rect
    refresh_rect: Rect | None = None  # on-demand refresh tap target (WI-012)
    refresh_pending: bool = False  # True while a refresh POST is in flight
    # Umans wallet corner line (Plan 004), e.g. "Umans: $16.32, promo: $7.14".
    # Rendered right-aligned in the status band; None when the wallet provider
    # is unconfigured, offline, or has no detail yet.
    wallet_text: str | None = None


@dataclass(frozen=True)
class DetailLine:
    label: str
    value: str
    color: Color


@dataclass(frozen=True)
class DetailLayout:
    provider: Provider
    title: str
    lines: list[DetailLine] = field(default_factory=list)


def _grid_dimensions(n: int) -> tuple[int, int]:
    """Columns, rows for *n* tiles: one column for 1, else two columns."""
    if n <= 1:
        return 1, 1
    cols = 2
    rows = (n + cols - 1) // cols
    return cols, rows


def _is_ultra_compact(size: tuple[int, int]) -> bool:
    """Whether *size* needs the tiny-display summary treatment.

    The fallback is intentionally bounded to frames no larger than the two
    audited 240/320 orientations. The established responsive layout remains
    unchanged for the real panel and ordinary development windows.
    """
    return max(size) <= _ULTRA_COMPACT_MAX_EDGE


def _ultra_compact_columns(size: tuple[int, int], tile_count: int) -> int:
    """Choose a tiny fallback column count from the display orientation.

    Portrait gets a two-column matrix so each tile has enough width for its
    provider marker and percentage summary. Landscape has room for up to four
    columns, so up to four providers share one touchable row; a fifth wraps to
    a second row (still two summary lines per tile at 320x240).

    Past four tiles (Plan 007 added Antigravity), portrait goes to three
    columns: a third row would leave each tile ~83px on 240x320, a few pixels
    short of a title plus two summary lines. The narrower cell still fits
    them; the renderer drops the S/W prefix before it would truncate a value.
    """
    if tile_count <= 1:
        return 1
    width, height = size
    if height > width:
        return min(2 if tile_count <= 4 else 3, tile_count)
    return min(4, tile_count)


_ULTRA_COMPACT_TITLES: dict[Provider, str] = {
    Provider.CLAUDE: "CLD",
    Provider.CODEX: "CDX",
    Provider.ANTIGRAVITY: "GEM",
    Provider.ZAI: "ZAI",
    Provider.OLLAMA: "OLL",
}


def _compact_title(provider: Provider) -> str:
    """Return a short, unambiguous provider marker for a tiny tile."""
    return _ULTRA_COMPACT_TITLES.get(provider, provider.value[:3].upper())


def _status_marker(reading: Reading) -> tuple[str, Color]:
    """Return a compact status marker and its colour for a summary tile."""
    if reading.status is ReadingStatus.OFFLINE:
        return "X", fmt.RED
    if reading.status is ReadingStatus.STALE or reading.stale:
        return "!", fmt.ORANGE
    return "", fmt.GRAY


def _bars_for(
    reading: Reading,
    now: datetime | None,
    account: str = "",
    muted: bool = False,
    compact: bool = False,
    weekly_only: bool = False,
) -> list[BarSpec]:
    bars: list[BarSpec] = []
    # Full-width tiles spell out "Session"/"Weekly"; the compact S/W
    # abbreviations are reserved for the narrow half-width paired tiles,
    # where the freed label width directly extends the bar.
    s_label, w_label = ("S", "W") if compact else ("Session", "Weekly")
    windows: list[tuple[str, float | None, datetime | None]] = [
        (s_label, reading.session_percent, reading.session_resets_at),
        (w_label, reading.weekly_percent, reading.weekly_resets_at),
    ]
    if weekly_only and any(pct is not None for _, pct, _ in windows[1:]):
        # Scoped windows stay: the only one a weekly-only row carries is
        # Argon's, which is itself weekly. A reading with *no* weekly-shaped
        # window (e.g. Codex reporting only a session limit) keeps what it has
        # rather than rendering a blank tile.
        windows = windows[1:]
    # Per-model scoped windows (e.g. Fable) render as extra bars after the
    # aggregate two; the label is the model name so the tile stays legible.
    # On a compact tile the scoped label is cut to its initial, matching the
    # S/W abbreviations beside it. The label column is sized to the widest label
    # in the compact group, so leaving a full word here would shrink the bars on
    # every paired tile, not just this one.
    for sl in reading.scoped_limits or []:
        label = sl.name[:1].upper() if compact and sl.name else sl.name
        windows.append((label, sl.percent, sl.resets_at))
    # Skip windows with no data (e.g. Codex weekly-only mode has no session
    # limit; showing a grayed "N/A" bar is misleading).
    windows = [(lbl, pct, rst) for lbl, pct, rst in windows if pct is not None]
    for label, pct, reset in windows:
        reset_text, highlight = fmt.format_countdown(reset, now=now)
        bars.append(
            BarSpec(
                label=label,
                percent_text=fmt.percent_text(pct),
                fraction=(min(pct, 100.0) / 100.0) if pct is not None else 0.0,
                # Keep the semantic palette colour (so the accent ranking still
                # works); the GUI mutes the fill when ``muted`` is set.
                color=fmt.bar_color(pct),
                reset_text=reset_text,
                reset_highlight=highlight,
                account=account,
                muted=muted,
            )
        )
    return bars


def _claude_tile_bars(
    by_provider: dict[Provider, Reading], now: datetime | None,
    compact: bool = False,
) -> list[BarSpec]:
    """Bars for the Claude tile, merging the personal and (optional) work
    accounts. With only one account the bars are untagged and unmuted — i.e.
    identical to a single-provider tile."""
    accounts = [
        (Provider.CLAUDE, "me"),
        (Provider.CLAUDE_WORK, "work"),
    ]
    present = [(p, label) for p, label in accounts if p in by_provider]
    if len(present) <= 1:
        # Single account: no tag, no muting (unchanged from the original look).
        provider = present[0][0] if present else Provider.CLAUDE
        return _bars_for(by_provider[provider], now, compact=compact)
    bars: list[BarSpec] = []
    for provider, label in present:
        bars.extend(
            _bars_for(by_provider[provider], now, account=label,
                      muted=(provider is Provider.CLAUDE_WORK), compact=compact)
        )
    return bars


def _accent(bars: list[BarSpec], detail: str | None) -> Color:
    """The 'worst' bar colour (red > orange > green > gray) for a status edge."""
    if not bars:
        return fmt.GRAY if detail is None else fmt.GREEN
    rank = {fmt.RED: 3, fmt.ORANGE: 2, fmt.GREEN: 1, fmt.GRAY: 0}
    return max((b.color for b in bars), key=lambda c: rank.get(c, 0))


def _alert_color(alert: str) -> Color:
    """Colour for a provider's ``detail`` line, tinted by its volume alert."""
    if alert == ALERT_CRIT:
        return fmt.RED
    if alert == ALERT_WARN:
        return fmt.ORANGE
    return fmt.TEXT


def _model_subtitle(models: list[ModelUsage] | None, top_n: int = 2) -> str:
    """Compact 'top N models' string for the tile title.

    e.g. ``minimax-m3 68% · nemotron-3-ultra 28%``
    """
    if not models:
        return ""
    top = [m for m in models if m.share_percent > 0][:top_n]
    return " · ".join(f"{m.name} {m.share_percent:.0f}%" for m in top)


def _estimate_tile_overhead(size: tuple[int, int]) -> int:
    """Estimate the fixed per-tile vertical overhead (title + padding) the GUI
    subtracts before drawing bars.  Mirrors the font/pad sizing in
    :class:`DashboardGui` so tile heights give every bar the same row height.
    The GUI passes the *exact* overhead (from the rendered font height); this
    fallback is used by layout-only tests and when no GUI is involved."""
    short_edge = min(size)
    pad = max(8, short_edge // 40)
    # The GUI scales from the short edge.  Scaling from height alone makes a
    # portrait framebuffer choose a desktop-sized font and leaves no room for
    # the paired tiles' bars.
    unit = max(24, short_edge // 15)
    # pygame's default font surface is roughly three quarters of the nominal
    # title size (and the GUI passes its exact measured value).
    title_nominal = max(32, unit * 5 // 4)
    title_h = max(24, title_nominal * 3 // 4)
    # top: pad + title + pad//2;  bottom: pad
    return pad + title_h + pad // 2 + pad


def _wallet_text(by_provider: dict[Provider, Reading]) -> str | None:
    """The Umans wallet corner line (Plan 004), or None when there is nothing
    honest to show. The rule lives in ``shared.format.umans_wallet_line`` so
    the web header capsule renders the identical string (WI-020/WI-030)."""
    return fmt.umans_wallet_line(by_provider.values())


def build_main_layout(
    readings: list[Reading],
    size: tuple[int, int],
    now: datetime | None = None,
    refresh_interval: int | None = None,
    tile_overhead: int | None = None,
    refresh_pending: bool = False,
    age_seconds: float | None = None,
    source_label: str = "",
) -> MainLayout:
    """Lay out provider tiles in a grid plus a bottom status bar.

    *tile_overhead* is the fixed vertical cost per tile (title + padding) that
    the GUI subtracts before drawing bars.  When provided (by the GUI, which
    knows the real font height), row heights are distributed so that every
    tile's bars get the same row height regardless of bar count.  When None,
    an estimate from the screen size is used.

    *age_seconds* is how long ago the readings were last read successfully
    from the server, and *source_label* names a route other than the normal
    one that carried them (Plan 010). Both decorate the status line; see
    :func:`_status_text`.

    """
    width, height = size
    by_provider = {r.provider: r for r in readings}

    # Which tiles to show, with the reading that drives each tile's title. The
    # Claude tile appears if either Claude account reported, and its title comes
    # from the personal account when present (else the work account).
    tile_plan: list[tuple[Provider, Reading]] = []
    for provider in _PROVIDER_ORDER:
        if provider is Provider.CLAUDE:
            primary = by_provider.get(Provider.CLAUDE) or by_provider.get(Provider.CLAUDE_WORK)
            if primary is not None:
                tile_plan.append((Provider.CLAUDE, primary))
        elif provider in by_provider:
            tile_plan.append((provider, by_provider[provider]))

    margin = max(4, round(width * 0.02))
    # A slim status band leaves more height for the tiles (the Claude tile in
    # particular needs room for its third bar).
    # The status line owns the refresh button.  Reserve a full touch target at
    # the shortest resolutions rather than putting a visually large button in
    # a target that is too short to tap reliably.
    status_h = max(MIN_TOUCH_TARGET, round(height * 0.085))
    grid_h = height - status_h - margin

    ultra_compact = _is_ultra_compact(size)
    rows_plan: list[list[tuple[Provider, Reading]]] = []
    if ultra_compact:
        # At 240x320 four full bar rows give each row less than one body line.
        # Use a deliberately different grid for the two tiny orientations: a
        # 2x2 matrix in portrait and one row of four in landscape. The tile
        # renderer turns these into percentage summaries without reset columns.
        cols = _ultra_compact_columns(size, len(tile_plan))
        rows_plan = [
            tile_plan[start:start + cols]
            for start in range(0, len(tile_plan), cols)
        ]
    else:
        # Pack normal tiles into rows: two consecutive PAIRED providers share a
        # row (half-width each); everything else spans the full width on its
        # own row.
        pair_cell_w = (width - margin * 3) // 2
        can_pair = pair_cell_w >= _MIN_PAIRED_TILE_WIDTH
        idx = 0
        while idx < len(tile_plan):
            provider = tile_plan[idx][0]
            nxt = tile_plan[idx + 1][0] if idx + 1 < len(tile_plan) else None
            if can_pair and nxt is not None and (provider, nxt) in _PAIRED_ROWS:
                rows_plan.append([tile_plan[idx], tile_plan[idx + 1]])
                idx += 2
            else:
                rows_plan.append([tile_plan[idx]])
                idx += 1

    n_rows = max(len(rows_plan), 1)

    # Build each tile's content first so rows can be sized by bar count: a tile
    # with more bars (Claude, with its extra Fable window) gets a proportionally
    # taller row, so every bar renders at the same height regardless of how many
    # bars its tile has.
    BuiltTile = tuple[Provider, "Reading", list[BarSpec], "str | None", str, str, bool, Color]
    built_rows: list[list[BuiltTile]] = []
    row_weights: list[int] = []
    for row_tiles in rows_plan:
        built: list[BuiltTile] = []
        weight = 1
        is_paired = len(row_tiles) > 1
        weekly_only = (
            is_paired and (row_tiles[0][0], row_tiles[1][0]) in _WEEKLY_ONLY_ROWS
        )
        for provider, reading in row_tiles:
            # Quota-less providers have no percentages — show detail instead.
            # But a reading whose only windows are scoped ones is NOT
            # quota-less: it has bars to draw, and treating it as quota-less
            # would drop them and render a blank tile. Only go quota-less when
            # there is genuinely nothing bar-shaped to show.
            has_scoped = any(
                sl.percent is not None for sl in reading.scoped_limits or []
            )
            is_quotaless = (
                reading.session_percent is None
                and reading.weekly_percent is None
                and not has_scoped
            )
            if provider is Provider.CLAUDE:
                bars = _claude_tile_bars(by_provider, now, compact=is_paired)
                detail = None
            else:
                bars = [] if is_quotaless else _bars_for(
                    reading, now, compact=is_paired, weekly_only=weekly_only
                )
                detail = reading.detail if is_quotaless else None
            # Provider name + status; model breakdown goes in the subtitle,
            # but only on full-width tiles — the narrow paired tile is too
            # tight for a model breakdown next to the title. The z.ai tile's
            # subtitle slot carries the peak-window countdown instead ("peak
            # in 3h 24m" / "ends in 1h 24m") so the burn-price hint in the
            # title colour gets a "when" attached.
            title = _tile_name(provider) + fmt.status_suffix(reading)
            if provider is Provider.OLLAMA and not is_paired:
                subtitle = _model_subtitle(reading.models)
            elif provider is Provider.ZAI:
                subtitle = zai_peak_label(now)
            else:
                subtitle = ""
            # z.ai's plan burns quota at a discount off-peak (peak = Mon–Fri
            # 14:00–18:00 Singapore time): tint the tile title so "use it now"
            # vs "wait it out" is glanceable.
            title_color = (
                fmt.ORANGE if zai_is_peak(now) else fmt.GREEN
            ) if provider is Provider.ZAI else fmt.TEXT
            built.append((provider, reading, bars, detail, title, subtitle, is_paired, title_color))
            weight = max(weight, len(bars))
        built_rows.append(built)
        # Summary tiles need equal-sized touch regions even when one provider
        # has no percentage bars (for example quota-less Ollama).
        row_weights.append(1 if ultra_compact else weight)

    total_weight = sum(row_weights)

    if tile_overhead is None:
        tile_overhead = _estimate_tile_overhead((width, height))

    avail = grid_h - margin * (n_rows + 1)
    # Subtract the fixed per-tile overhead before proportional distribution so
    # every tile's bars get the same row height.  Without this the overhead
    # eats a disproportionate share of the shorter tiles (e.g. 2-bar Codex),
    # squishing their bars to the minimum height while the 3-bar Claude tile
    # gets excess bottom padding.
    usable = max(0, avail - tile_overhead * n_rows)
    row_heights: list[int] = []
    used = 0
    for idx, weight in enumerate(row_weights):
        if idx == n_rows - 1:
            row_heights.append(usable - used + tile_overhead)  # last absorbs remainder
        else:
            h = usable * weight // total_weight
            used += h
            row_heights.append(h + tile_overhead)

    tiles: list[TileSpec] = []
    y = margin
    for row_idx, built in enumerate(built_rows):
        cell_h = row_heights[row_idx]
        ncols = len(built)
        cell_w = (width - margin * (ncols + 1)) // ncols
        for col_idx, built_tile in enumerate(built):
            provider, reading, bars, detail, title, subtitle, compact, title_color = built_tile
            marker, marker_color = _status_marker(reading)
            rect = Rect(
                x=margin + col_idx * (cell_w + margin),
                y=y,
                w=cell_w,
                h=cell_h,
            )
            tiles.append(
                TileSpec(
                    provider=provider,
                    title=title,
                    rect=rect,
                    bars=bars,
                    detail=detail,
                    accent=_accent(bars, detail),
                    subtitle=subtitle,
                    compact=compact,
                    title_color=title_color,
                    detail_color=_alert_color(reading.alert),
                    subtitle_color=(
                        title_color if provider is Provider.ZAI else fmt.GRAY
                    ),
                    ultra_compact=ultra_compact,
                    compact_title=(
                        _compact_title(provider) if ultra_compact else ""
                    ),
                    status_marker=marker if ultra_compact else "",
                    status_marker_color=(
                        marker_color if ultra_compact else fmt.GRAY
                    ),
                )
            )
        y += cell_h + margin

    status_rect = Rect(x=0, y=height - status_h, w=width, h=status_h)
    return MainLayout(
        size=size,
        tiles=tiles,
        status_text=_status_text(
            readings, len(tiles), now, refresh_interval, age_seconds, source_label,
        ),
        status_rect=status_rect,
        refresh_rect=refresh_button_rect(status_rect),
        refresh_pending=refresh_pending,
        wallet_text=_wallet_text(by_provider),
    )


def refresh_button_rect(status_rect: Rect) -> Rect:
    """A small square tap target at the right edge of the status bar.

    The on-demand refresh button (WI-012): sized to a finger target where the
    slim status bar allows (a share of the bar height), anchored to the bar's
    right edge of the status bar.
    """
    # Keep the target inside the footer even on a short landscape dev window.
    # ``build_main_layout`` reserves MIN_TOUCH_TARGET pixels, so the minimum
    # is feasible for every audited resolution.
    side = min(max(MIN_TOUCH_TARGET, status_rect.h - 12), status_rect.h)
    inset = min(10, max(4, side // 3))
    x = status_rect.x + status_rect.w - side - inset
    y = status_rect.y + (status_rect.h - side) // 2
    return Rect(x, y, side, side)


# A reading's age is stated once it is older than the cadence printed beside
# it can account for (twice the refresh interval), and never for anything
# younger than this — so a healthy panel does not flicker "4m ago" on and off.
_MIN_AGE_TO_SHOW_SECONDS = 600


def age_worth_mentioning(refresh_interval: int | None) -> int:
    """The age, in seconds, at which the status line starts stating it."""
    if refresh_interval is None or refresh_interval <= 0:
        return _MIN_AGE_TO_SHOW_SECONDS
    return max(_MIN_AGE_TO_SHOW_SECONDS, 2 * refresh_interval)


def _status_text(
    readings: list[Reading],
    provider_count: int,
    now: datetime | None,
    refresh_interval: int | None = None,
    age_seconds: float | None = None,
    source_label: str = "",
) -> str:
    if not readings:
        return "Waiting for data…"
    latest = max(r.fetched_at for r in readings)
    local = fmt.to_local(latest)
    parts = [f"Updated {local.strftime('%H:%M:%S')}"]
    # Which route carried these readings, when it was not the normal one.
    if source_label:
        parts.append(source_label)
    if age_seconds is not None and age_seconds >= age_worth_mentioning(refresh_interval):
        parts.append(fmt.format_age(age_seconds))
    if refresh_interval is not None:
        parts.append(f"refresh {fmt.format_interval(refresh_interval)}")
    provider_word = "provider" if provider_count == 1 else "providers"
    parts.append(f"{provider_count} {provider_word}")
    return " · ".join(parts)


def rotate_touch_norm(nx: float, ny: float, degrees: int) -> tuple[float, float]:
    """Map a device-normalised touch point onto the *rotated* framebuffer.

    Under the KMS console / SDL ``kmsdrm`` path there is no compositor to apply
    a libinput transform matrix, so the touch controller keeps reporting in the
    panel's native (portrait) frame even after ``video=DSI-1:...,rotate=N`` has
    rotated what's drawn. This maps the normalised device point ``(nx, ny)`` to
    the normalised on-screen point so a tap lands on the tile under the finger.

    *degrees* is the clockwise display rotation (0/90/180/270); it should match
    the ``rotate=`` value in ``cmdline.txt``. If taps come out mirrored, swap
    90 ↔ 270 (panel handedness varies) — all four cases are reachable here.
    """
    d = degrees % 360
    if d == 90:
        return ny, 1.0 - nx
    if d == 180:
        return 1.0 - nx, 1.0 - ny
    if d == 270:
        return 1.0 - ny, nx
    return nx, ny


def hit_test(layout: MainLayout, pos: tuple[int, int]) -> Provider | None:
    """Provider whose tile contains *pos*, or None."""
    px, py = pos
    for tile in layout.tiles:
        if tile.rect.contains(px, py):
            return tile.provider
    return None


def refresh_hit_test(layout: MainLayout, pos: tuple[int, int]) -> bool:
    """True if *pos* lands on the on-demand refresh button (WI-012)."""
    r = layout.refresh_rect
    return r is not None and r.contains(*pos)


@dataclass(frozen=True)
class ViewState:
    """Which screen is showing. With ``overlay`` False and ``detail_provider``
    None the main grid is up; ``detail_provider`` set shows that provider's
    detail; ``overlay`` True shows the status overlay — unit diagnostics on the
    left, brightness ``−``/``+`` on the right — on top of the grid."""

    detail_provider: Provider | None = None
    overlay: bool = False


@dataclass(frozen=True)
class BrightnessOverlay:
    """Tap regions for the brightness controls: a big ``−`` and ``+`` flanking a
    centre readout, laid into *region* (the overlay's right column)."""

    region: Rect
    minus: Rect
    plus: Rect
    level_rect: Rect


@dataclass(frozen=True)
class StatusOverlay:
    """The status card opened by tapping the "Updated…" line: a *panel* split
    into a left *diag_rect* (unit diagnostics text) and right *brightness*
    controls. A tap outside *panel* closes it."""

    panel: Rect
    diag_rect: Rect
    brightness: BrightnessOverlay
    # The "Reconnect Wi-Fi" button under the diagnostics (WI-043), or None
    # where the unit has no reconnect helper.
    wifi_button: Rect | None = None


def status_overlay_padding(size: tuple[int, int]) -> int:
    """Return the panel inset used by the overlay and its renderer.

    The old inset was based on the overlay's height.  That made a portrait
    screen spend most of its horizontal room on padding before splitting the
    card into columns.  Base it on the short edge instead so the same card has
    useful columns in both orientations.
    """
    return max(8, min(size) // 30)


def status_overlay_footer_height(size: tuple[int, int]) -> int:
    """Reserve a bottom band for the overlay's close hint."""
    return max(18, min(size) // 24)


def build_brightness_overlay(region: Rect) -> BrightnessOverlay:
    """Lay the ``−`` | readout | ``+`` controls into *region* as three columns,
    so the same code sizes finger targets on the 5" panel and the dev window.
    A narrow region gets a readout row above two wider +/- targets instead."""
    # Keep a small, stable inset in the narrow stacked/readout arrangement so
    # two 44px buttons plus their gap have a predictable minimum width.
    pad = (
        _NARROW_OVERLAY_PAD
        if region.w < 160
        else max(_NARROW_OVERLAY_PAD, min(region.w, region.h) // 12)
    )
    # Keep the actual rendered title below the control row even on the short
    # 320x240 landscape fallback.  The GUI's smallest title surface is 24px
    # high, so a 26px header gives it a couple of pixels of breathing room.
    title_h = max(26, region.h // 5)
    row_y = region.y + title_h
    if (region.w - 2 * pad) // 3 < MIN_TOUCH_TARGET:
        # Three columns leave only ~20px-wide buttons on the 240px fallback
        # display.  Give the readout its own short row and make +/- broad
        # side-by-side touch targets below it instead.
        # At the audited 240/320-wide screens this is exactly 44px or wider.
        # If a caller supplies a still narrower custom region, side-by-side
        # targets are no longer geometrically feasible; stack them vertically
        # instead of letting them overlap or escape the card.
        if region.w >= 2 * MIN_TOUCH_TARGET + 3 * pad:
            button_h = max(MIN_TOUCH_TARGET, region.h // 3)
            level_h = max(1, region.h - title_h - 2 * pad - button_h)
            level_rect = Rect(
                region.x + pad, row_y, max(1, region.w - 2 * pad), level_h
            )
            button_y = row_y + level_h + pad
            button_w = (region.w - 3 * pad) // 2
            minus = Rect(region.x + pad, button_y, button_w, button_h)
            plus = Rect(
                region.x + region.w - pad - button_w, button_y, button_w, button_h
            )
        else:
            usable = max(1, region.h - title_h - 3 * pad)
            button_h = max(1, min(MIN_TOUCH_TARGET, usable // 2))
            level_h = max(1, usable - 2 * button_h)
            level_rect = Rect(
                region.x + pad, row_y, max(1, region.w - 2 * pad), level_h
            )
            button_y = row_y + level_h + pad
            button_w = max(1, region.w - 2 * pad)
            minus = Rect(region.x + pad, button_y, button_w, button_h)
            plus = Rect(
                region.x + pad,
                button_y + button_h + pad,
                button_w,
                button_h,
            )
        return BrightnessOverlay(
            region=region, minus=minus, plus=plus, level_rect=level_rect
        )
    row_h = region.h - title_h - pad
    col_w = (region.w - 2 * pad) // 3
    minus = Rect(region.x + pad, row_y, col_w, row_h)
    plus = Rect(region.x + region.w - pad - col_w, row_y, col_w, row_h)
    level_rect = Rect(
        minus.x + col_w, row_y, region.w - 2 * pad - 2 * col_w, row_h
    )
    return BrightnessOverlay(
        region=region, minus=minus, plus=plus, level_rect=level_rect
    )


def build_status_overlay(size: tuple[int, int], wifi: bool = False) -> StatusOverlay:
    """Centred status card sized as a fraction of the screen, split into a wider
    left column for diagnostics text and a right column for brightness.

    With *wifi*, the bottom of the diagnostics column is a full-width
    "Reconnect Wi-Fi" button and the text area shrinks to make room."""
    width, height = size
    # A 240px-wide fallback display can still fit the diagnostics column and
    # two 44px brightness buttons if the card uses the available width.  Keep
    # the usual 82% card on larger screens.
    pw = min(width, max(int(width * 0.82), 240))
    ph = int(height * 0.6)
    px, py = (width - pw) // 2, (height - ph) // 2
    panel = Rect(px, py, pw, ph)
    pad = status_overlay_padding(size)
    inner = Rect(px + pad, py + pad, pw - 2 * pad, ph - 2 * pad)
    # Brightness has a title plus three touch columns.  Give it enough of the
    # narrow card that those controls don't collide with the diagnostics side;
    # the diagnostics renderer truncates or stacks its own label/value rows.
    min_brightness_w = 2 * MIN_TOUCH_TARGET + 3 * _NARROW_OVERLAY_PAD
    right_w = min(
        max(min_brightness_w, int(inner.w * 0.44)),
        max(1, inner.w - pad - 1),
    )
    left_w = max(1, inner.w - pad - right_w)
    diag_rect = Rect(inner.x, inner.y, left_w, inner.h)
    right_x = inner.x + left_w + pad
    footer_h = min(status_overlay_footer_height(size), max(0, inner.h - 1))
    content_h = max(1, inner.h - footer_h)
    right = Rect(right_x, inner.y, inner.x + inner.w - right_x, content_h)
    diag_rect = Rect(diag_rect.x, diag_rect.y, diag_rect.w, content_h)
    wifi_button: Rect | None = None
    if wifi:
        # Level with the bottom of the brightness controls, above the close
        # hint, so the hint stays a tap-free band.
        button_h = min(MIN_TOUCH_TARGET + MIN_TOUCH_TARGET // 2, max(1, content_h // 3))
        button_h = max(min(MIN_TOUCH_TARGET, content_h), button_h)
        wifi_button = Rect(diag_rect.x, inner.y + content_h - button_h, diag_rect.w, button_h)
        diag_rect = Rect(
            diag_rect.x, diag_rect.y, diag_rect.w, max(1, content_h - button_h - pad)
        )
    return StatusOverlay(
        panel=panel,
        diag_rect=diag_rect,
        brightness=build_brightness_overlay(right),
        wifi_button=wifi_button,
    )


def tap_transition(
    state: ViewState, layout: MainLayout, pos: tuple[int, int]
) -> ViewState:
    """Next view after a tap at *pos*.

    From the detail screen, any tap returns to the grid. From the grid, a tap
    inside a tile opens that provider's detail; a tap elsewhere does nothing.
    """
    if state.detail_provider is not None:
        return ViewState(detail_provider=None)
    provider = hit_test(layout, pos)
    if provider is None:
        return state
    return ViewState(detail_provider=provider)


def _detail_lines(reading: Reading, now: datetime | None) -> list[DetailLine]:
    lines: list[DetailLine] = []
    if reading.session_percent is not None:
        s_reset, _ = fmt.format_countdown(reading.session_resets_at, now=now)
        lines.append(
            DetailLine("Session", fmt.percent_text(reading.session_percent),
                       fmt.bar_color(reading.session_percent))
        )
        if s_reset:
            lines.append(DetailLine("  resets in", s_reset, fmt.GRAY))
    if reading.weekly_percent is not None:
        w_reset, _ = fmt.format_countdown(reading.weekly_resets_at, now=now)
        lines.append(
            DetailLine("Weekly", fmt.percent_text(reading.weekly_percent),
                       fmt.bar_color(reading.weekly_percent))
        )
        if w_reset:
            lines.append(DetailLine("  resets in", w_reset, fmt.GRAY))
    for sl in reading.scoped_limits or []:
        lines.append(
            DetailLine(sl.name, fmt.percent_text(sl.percent), fmt.bar_color(sl.percent))
        )
        sl_reset, _ = fmt.format_countdown(sl.resets_at, now=now)
        if sl_reset:
            lines.append(DetailLine("  resets in", sl_reset, fmt.GRAY))
    if reading.detail:
        # Colour by the volume alert. Since umans was retired nothing on the Pi
        # rendered `alert` at all, so z.ai's warn/crit tiers were computed and
        # then thrown away; the detail view is where the number lives, so it is
        # where the "close to the wall" cue belongs.
        lines.append(DetailLine("Detail", reading.detail, _alert_color(reading.alert)))
    if reading.models:
        label = "API tools" if reading.provider is Provider.ZAI else "Models"
        lines.append(DetailLine(label, "", fmt.GRAY))
        for m in reading.models:
            lines.append(
                DetailLine(
                    f"  {m.name}",
                    f"{m.share_percent:.0f}% · {m.requests} req",
                    fmt.GRAY,
                )
            )
    lines.append(DetailLine("Status", reading.status.value, fmt.TEXT))
    lines.append(
        DetailLine(
            "Fetched",
            fmt.to_local(reading.fetched_at).strftime("%Y-%m-%d %H:%M:%S"),
            fmt.GRAY,
        )
    )
    return lines


def build_detail_layout(
    reading: Reading,
    now: datetime | None = None,
    secondary: tuple[str, Reading] | None = None,
) -> DetailLayout:
    """Full-screen breakdown for a provider (the tap-through view).

    *secondary* is an optional ``(label, reading)`` for a second account (the
    work Claude login); its lines are appended under a header so one tap shows
    both accounts.
    """
    lines = _detail_lines(reading, now)
    if secondary is not None:
        label, sec_reading = secondary
        lines.append(DetailLine(f"— {label} —", "", fmt.GRAY))
        lines.extend(_detail_lines(sec_reading, now))
    return DetailLayout(
        provider=reading.provider,
        title=_tile_name(reading.provider) + fmt.status_suffix(reading),
        lines=lines,
    )

"""
Overview of the PT lines (bus + rail) serving the Furttal - baseline simulation.

For every line with at least one stop inside the Furttal operation area:
  - line number and mode
  - fully / partially within Furttal (stop based: fully = every stop of every
    route lies inside the polygon)
  - operation hours from the transit schedule (first departure, last departure,
    last arrival at the terminal)
  - frequency: median headway per direction for AM peak, midday and PM peak,
    measured at the line's busiest Furttal stop, plus runs per day
  - occupancy reconstructed from the events file: passengers on board on every
    stop-to-stop segment of every simulated trip, once for the whole line and
    once for the Furttal segments only (segments starting or ending at a
    Furttal stop). Loads are scaled by SAMPLE_SCALE (10 % sample -> x10).
  - all averages use the overall load factor: passengers on board vs. places
    offered (seats + standing), both weighted by segment length (straight line
    between stops):  overall load factor = passenger-km / place-km
    Used for the line summary, the hourly usage, the underused-hour rule and
    the underused periods.

Outputs (folder Results/):
  - PT_lines_Furttal.xlsx   (Summary, Underused periods, Hourly usage,
                               Hourly load factor, Furttal stops, Segments, Method)
  - map_lines_Furttal.png, occupancy_by_line.png, load_factor_by_hour.png
  - summary printed to the console
"""
import gzip
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path

import geopandas as gpd
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import shapely
from matplotlib.lines import Line2D

# --- Settings ----------------------------------------------------------------
BASE = Path(__file__).resolve().parent
SIM_DIR = BASE / "Baseline_simulation_Output"
SCHEDULE_FILE = SIM_DIR / "output_transitSchedule.xml.gz"
VEHICLES_FILE = SIM_DIR / "output_transitVehicles.xml.gz"
EVENTS_FILE = SIM_DIR / "output_events.xml.gz"
BOUNDARY_FILE = BASE.parent / "Zurich_10pct" / "Boundary" / "operation_area_Furttal.shp"
OUT_DIR = BASE / "Results"
CACHE_FILE = OUT_DIR / "segments_cache.pkl"  # parsed events, reused on re-runs

TARGET_CRS = "EPSG:2056"
MODES = {"bus", "rail"}
SAMPLE_SCALE = 10  # 10 % population sample
PERIODS = {  # name: (start hour, end hour)
    "AM peak 07-09": (7, 9),
    "Midday 09-16": (9, 16),
    "PM peak 16-19": (16, 19),
}
DIRECTIONS = ("H", "R")  # GTFS directions encoded as route-id suffix

# An hour of a line counts as "underused" when its overall load factor
# (passenger-km / place-km) is below the threshold. Rail uses the km-weighted mean
# number of passengers on board instead, because 1 % of a 3000-place train is
# already 30 passengers.
UNDERUSED_RULE = {  # mode: (metric, threshold)  metric = "lf" [%] or "pax"
    "bus": ("lf", 30.0),
    "rail": ("pax", 50.0),
}

FULLY = "fully within Furttal"
PARTIALLY = "partially within Furttal"

# Chart colours (validated reference palette, light mode)
C_FULLY, C_PARTIAL = "#257de0", "#f47230"
C_RAIL, C_BUS = C_PARTIAL, C_FULLY  # map: colour by mode, line style by coverage
LS_PARTIAL = (0, (4, 1.5))
C_TEXT, C_TEXT2, C_GRID = "#191919", "#666666", "#e6e6e6"


# --- Helpers -----------------------------------------------------------------
def hms_to_s(value):
    if value is None:
        return None
    h, m, s = value.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def s_to_hm(t):
    """Seconds -> 'HH:MM' (hours may exceed 24 for after-midnight runs)."""
    if t is None or pd.isna(t):
        return ""
    t = int(round(t))
    return f"{t // 3600:02d}:{(t % 3600) // 60:02d}"


def s_to_hms(t):
    t = int(round(t))
    return f"{t // 3600:02d}:{(t % 3600) // 60:02d}:{t % 60:02d}"


def natural_key(text):
    return [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in re.split(r"(\d+)", str(text))]


# --- 1. Input data -----------------------------------------------------------
def load_schedule(path):
    root = ET.parse(gzip.open(path)).getroot()

    stops = {}
    for sf in root.iter("stopFacility"):
        sid = sf.get("id")
        stops[sid] = {
            "x": float(sf.get("x")),
            "y": float(sf.get("y")),
            "name": sf.get("name") or sid,
            "area": sf.get("stopAreaId") or sid,
        }

    routes = []
    for line in root.iter("transitLine"):
        line_id = line.get("id")
        line_name = line.get("name") or line_id
        for r in line.iter("transitRoute"):
            route_id = r.get("id")
            profile = [
                (s.get("refId"), hms_to_s(s.get("arrivalOffset")), hms_to_s(s.get("departureOffset")))
                for s in r.find("routeProfile").iter("stop")
            ]
            # Offset used for the time at each stop: departure offset, except at the
            # terminal (arrival). Guards against placeholder "00:00:00" offsets.
            offsets = []
            for i, (_, arr, dep) in enumerate(profile):
                if i == len(profile) - 1:
                    off = arr if arr is not None else dep
                elif dep is not None and (arr is None or dep >= arr):
                    off = dep
                else:
                    off = arr
                offsets.append(off or 0.0)

            suffix = route_id.rsplit(".", 1)[-1]
            routes.append({
                "line_id": line_id,
                "line_name": line_name,
                "route_id": route_id,
                "mode": (r.findtext("transportMode") or "").strip(),
                "direction": suffix if suffix in DIRECTIONS else "-",
                "stop_ids": [p[0] for p in profile],
                "offsets": offsets,
                "departures": [
                    (d.get("id"), hms_to_s(d.get("departureTime")), d.get("vehicleRefId"))
                    for d in r.iter("departure")
                ],
            })
    return stops, routes


def load_vehicle_capacity(path):
    root = ET.parse(gzip.open(path)).getroot()
    type_cap, veh_cap = {}, {}
    for el in root:
        tag = el.tag.split("}")[-1]
        if tag == "vehicleType":
            cap = el.find("{*}capacity")
            type_cap[el.get("id")] = (
                float(cap.get("seats", 0)) + float(cap.get("standingRoomInPersons", 0))
            )
        elif tag == "vehicle":
            veh_cap[el.get("id")] = type_cap.get(el.get("type"), np.nan)
    return veh_cap


def load_furttal(path):
    gdf = gpd.read_file(path)
    if gdf.crs is None:
        gdf = gdf.set_crs(TARGET_CRS)
    return gdf.to_crs(TARGET_CRS).geometry.union_all()


# --- 2. Events -> stop-to-stop segment loads ---------------------------------
ATTR = re.compile(rb'(\w+)="([^"]*)"')


def parse_events(path, line_ids):
    """Stream the events and rebuild the on-board load between consecutive stops.

    Returns one row per simulated segment of every trip of the selected lines.
    """
    line_ids_b = {lid.encode() for lid in line_ids}
    # vehicle -> [load, driver, line_id, route_id, departure_id, pending_departure]
    state = {}
    segments = []

    with gzip.open(path, "rb") as f:
        for n, raw in enumerate(f, 1):
            if n % 10_000_000 == 0:
                print(f"    {n / 1e6:.0f} M lines read, {len(segments):,} segments")
            if b"Vehicle" not in raw and b"TransitDriverStarts" not in raw:
                continue

            if b'"TransitDriverStarts"' in raw:
                a = dict(ATTR.findall(raw))
                veh = a[b"vehicleId"]
                if a[b"transitLineId"] in line_ids_b:
                    state[veh] = [0, a[b"driverId"], a[b"transitLineId"],
                                  a[b"transitRouteId"], a[b"departureId"], None]
                else:
                    state.pop(veh, None)  # vehicle reused by a non-selected line

            elif b'"PersonEntersVehicle"' in raw or b'"PersonLeavesVehicle"' in raw:
                a = dict(ATTR.findall(raw))
                st = state.get(a[b"vehicle"])
                if st is not None and a[b"person"] != st[1]:  # ignore the driver
                    st[0] += 1 if b"Enters" in raw else -1

            elif b'"VehicleDepartsAtFacility"' in raw:
                a = dict(ATTR.findall(raw))
                st = state.get(a[b"vehicle"])
                if st is not None:
                    st[5] = (a[b"facility"], float(a[b"time"]), st[0])

            elif b'"VehicleArrivesAtFacility"' in raw:
                a = dict(ATTR.findall(raw))
                veh = a[b"vehicle"]
                st = state.get(veh)
                if st is not None and st[5] is not None:
                    from_stop, dep_t, load = st[5]
                    segments.append((st[2], st[3], st[4], veh, from_stop, a[b"facility"],
                                     dep_t, float(a[b"time"]), load))
                    st[5] = None

    cols = ["line_id", "route_id", "departure_id", "vehicle",
            "from_stop", "to_stop", "dep_time", "arr_time", "load_sim"]
    df = pd.DataFrame(segments, columns=cols)
    for c in ["line_id", "route_id", "departure_id", "vehicle", "from_stop", "to_stop"]:
        df[c] = df[c].str.decode("utf-8")
    return df


def get_segments(line_ids):
    stat = EVENTS_FILE.stat()
    key = (stat.st_size, stat.st_mtime, tuple(sorted(line_ids)))
    if CACHE_FILE.exists():
        cached = pd.read_pickle(CACHE_FILE)
        if cached.get("key") == key:
            print("  using cached segments:", CACHE_FILE.name)
            return cached["segments"]
    print("  parsing events (this takes a few minutes) ...")
    seg = parse_events(EVENTS_FILE, line_ids)
    pd.to_pickle({"key": key, "segments": seg}, CACHE_FILE)
    return seg


# --- 3. Line indicators ------------------------------------------------------
def frequency(rs, stops, inside):
    """Median headway per direction & period at the line's busiest Furttal stop."""
    count = Counter()
    for r in rs:
        for area in {stops[s]["area"] for s in r["stop_ids"] if s in inside}:
            count[area] += len(r["departures"])
    ref_area = count.most_common(1)[0][0]
    ref_name = next(stops[s]["name"] for r in rs for s in r["stop_ids"]
                    if stops[s]["area"] == ref_area)

    times = defaultdict(list)
    for r in rs:
        off = next((o for s, o in zip(r["stop_ids"], r["offsets"])
                    if stops[s]["area"] == ref_area), None)
        if off is not None:
            times[r["direction"]] += [t0 + off for _, t0, _ in r["departures"]]

    out = {"Frequency ref. stop": ref_name}
    for d in DIRECTIONS:
        ts = np.unique(np.asarray(times.get(d, []), dtype=float))
        for period, (h0, h1) in PERIODS.items():
            w = ts[(ts >= h0 * 3600) & (ts < h1 * 3600)]
            out[f"Headway {d} {period} [min]"] = (
                round(float(np.median(np.diff(w))) / 60, 1) if len(w) >= 2 else np.nan
            )
    return out


def add_segment_km(seg, stops):
    """Segment length (straight line between the two stops, LV95) and the
    passenger-km / place-km of every segment."""
    km = {}
    for a, b in seg[["from_stop", "to_stop"]].drop_duplicates().itertuples(index=False):
        km[(a, b)] = np.hypot(stops[b]["x"] - stops[a]["x"], stops[b]["y"] - stops[a]["y"]) / 1000
    seg["km"] = [km[k] for k in zip(seg["from_stop"], seg["to_stop"])]
    seg["pkm"] = seg["load"] * seg["km"]
    seg["ckm"] = seg["capacity"] * seg["km"]
    return seg


def ratio(num, den, factor=1.0):
    """num / den * factor, NaN where den is 0 (works on scalars and Series)."""
    den = den.where(den > 0) if isinstance(den, pd.Series) else (den if den > 0 else np.nan)
    return num / den * factor


def occupancy_stats(seg, prefix):
    """Absolute (scaled pax) and relative occupancy.
    avg occ. = passenger-km / vehicle-km, avg load factor = passenger-km / place-km
    (overall load factor). min / max load factor = lowest / highest overall load
    factor of a single trip. min / max occ. = lowest / highest segment load."""
    if seg.empty:
        vals = [np.nan] * 6
    else:
        t = seg.groupby("departure_id")[["pkm", "ckm"]].sum()
        trip_lf = ratio(t["pkm"], t["ckm"], 100)
        vals = [seg["load"].min(), ratio(seg["pkm"].sum(), seg["km"].sum()), seg["load"].max(),
                trip_lf.min(), ratio(seg["pkm"].sum(), seg["ckm"].sum(), 100), trip_lf.max()]
    names = ["min occ. [pax]", "avg occ. [pax]", "max occ. [pax]",
             "min load factor [%]", "avg load factor [%]", "max load factor [%]"]
    return {f"{prefix} {n}": round(float(v), 1) for n, v in zip(names, vals)}


def build_summary(lines, stops, inside, segments):
    rows = []
    for line, rs in lines.items():
        stop_set = {s for r in rs for s in r["stop_ids"]}
        areas = {stops[s]["area"] for s in stop_set}
        areas_in = {stops[s]["area"] for s in stop_set if s in inside}
        fully = all(s in inside for s in stop_set)

        starts = [t0 + r["offsets"][0] for r in rs for _, t0, _ in r["departures"]]
        ends = [t0 + r["offsets"][-1] for r in rs for _, t0, _ in r["departures"]]
        runs = Counter()
        terminals = defaultdict(Counter)
        for r in rs:
            runs[r["direction"]] += len(r["departures"])
            terminals[r["direction"]][stops[r["stop_ids"][-1]]["name"]] += len(r["departures"])

        row = {
            "Line": line,
            "Mode": rs[0]["mode"],
            "Furttal coverage": FULLY if fully else PARTIALLY,
            "Stops in Furttal / total": f"{len(areas_in)} / {len(areas)}",
            "Directions (main terminal)": " | ".join(
                f"{d}: to {terminals[d].most_common(1)[0][0]}" for d in sorted(terminals)),
            "First departure": s_to_hm(min(starts)),
            "Last departure": s_to_hm(max(starts)),
            "Last arrival": s_to_hm(max(ends)),
        }
        for d in DIRECTIONS:
            row[f"Runs/day {d}"] = runs.get(d, 0)
        row.update(frequency(rs, stops, inside))

        seg = segments[segments["line"] == line]
        row["Trips scheduled"] = len(starts)
        row["Trips simulated"] = seg["departure_id"].nunique()
        caps = sorted(seg["capacity"].dropna().unique())
        row["Vehicle capacity [pax]"] = ", ".join(f"{c:.0f}" for c in caps)
        row.update(occupancy_stats(seg, "Line"))
        row.update(occupancy_stats(seg[seg["in_furttal"]], "Furttal"))
        rows.append(row)

    rows.sort(key=lambda r: ({"rail": 0, "bus": 1}.get(r["Mode"], 2), natural_key(r["Line"])))
    return pd.DataFrame(rows)


# --- 3b. Usage by hour & underused periods -----------------------------------
# All averages use the overall method: passengers on board vs. places offered,
# both weighted by segment length (passenger-km / place-km).
def usage_totals(d, keys):
    """Per group of segments: trips, places offered, km totals, km-weighted mean
    occupancy, overall load factor, peak load and share of empty segments."""
    g = (d.assign(empty=d["load_sim"] == 0)
         .groupby(keys)
         .agg(trips=("departure_id", "nunique"), vkm=("km", "sum"), pkm=("pkm", "sum"),
              ckm=("ckm", "sum"), max_pax=("load", "max"), empty=("empty", "mean")))
    g["offered"] = (d.groupby(keys + ["departure_id"])["capacity"].max()
                    .groupby(level=list(range(len(keys)))).sum())
    g["avg_pax"] = ratio(g["pkm"], g["vkm"])
    g["lf"] = ratio(g["pkm"], g["ckm"], 100)
    g["empty"] *= 100
    return g.reset_index()


USAGE_COLS = {  # internal name -> Excel column
    "trips": "Trips",
    "offered": "Offered places [trips x capacity]",
    "vkm": "Vehicle-km",
    "pkm": f"Passenger-km x{SAMPLE_SCALE}",
    "ckm": "Place-km",
    "avg_pax": f"Avg occ. x{SAMPLE_SCALE} [pax] (km-weighted)",
    "max_pax": f"Max occ. x{SAMPLE_SCALE} [pax]",
    "lf": "Overall load factor [%]",
    "empty": "Empty segments [%]",
}


def hourly_usage(seg, line_mode):
    """Per line and hour (segment departure) usage, and whether the hour is underused."""
    d = seg.assign(hour=(seg["dep_time"] // 3600).astype(int))
    h = usage_totals(d, ["line", "hour"])
    h["mode"] = h["line"].map(line_mode)

    def is_underused(r):
        metric, thr = UNDERUSED_RULE.get(r["mode"], ("lf", 10.0))
        return (r["lf"] if metric == "lf" else r["avg_pax"]) < thr

    h["underused"] = h.apply(is_underused, axis=1)
    order = sorted(line_mode, key=lambda x: ({"rail": 0, "bus": 1}.get(line_mode[x], 2),
                                             natural_key(x)))
    h["_o"] = h["line"].map({ln: i for i, ln in enumerate(order)})
    return h.sort_values(["_o", "hour"]).drop(columns="_o").reset_index(drop=True)


def underused_periods(hourly, seg):
    """Merge consecutive underused hours of a line into periods."""
    d = seg.assign(hour=(seg["dep_time"] // 3600).astype(int))
    rows = []
    for line, g in hourly[hourly["underused"]].groupby("line", sort=False):
        mode = g["mode"].iloc[0]
        metric, thr = UNDERUSED_RULE.get(mode, ("lf", 10.0))
        hours = g["hour"].tolist()
        start = prev = hours[0]
        for hr in hours[1:] + [None]:
            if hr is not None and hr == prev + 1:
                prev = hr
                continue
            s = d[(d["line"] == line) & d["hour"].between(start, prev)].assign(_k=0)
            tot = usage_totals(s, ["_k"]).iloc[0]
            rows.append({
                "Line": line, "Mode": mode,
                "Period": f"{start:02d}:00-{prev + 1:02d}:00", "Hours": prev - start + 1,
                **{col: round(float(tot[k]), 1) for k, col in USAGE_COLS.items()},
                "Rule": f"{'overall load factor' if metric == 'lf' else 'avg pax'} < {thr:g}"
                        + (" %" if metric == "lf" else ""),
            })
            if hr is not None:
                start = prev = hr
    return pd.DataFrame(rows)


# --- 4. Plots ----------------------------------------------------------------
def style_axis(ax):
    ax.tick_params(colors=C_TEXT2, labelsize=8)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(C_GRID)
    ax.grid(axis="x", color=C_GRID, linewidth=0.8)
    ax.set_axisbelow(True)


def label_lines(ax, lines, stops, inside):
    """Write the line number on each line, inside the Furttal. Candidate spots are
    the line's Furttal stops and the midpoints between consecutive ones; each label
    takes the spot farthest from the labels already placed, to limit overlaps."""
    order = sorted(lines, key=lambda ln: ({"rail": 0, "bus": 1}.get(lines[ln][0]["mode"], 2),
                                          natural_key(ln)))
    placed = []
    for line in order:
        cands = set()
        for r in lines[line]:
            seq = r["stop_ids"]
            for a, b in zip(seq, seq[1:] + [None]):
                if a in inside:
                    cands.add((stops[a]["x"], stops[a]["y"]))
                    if b in inside:
                        cands.add(((stops[a]["x"] + stops[b]["x"]) / 2,
                                   (stops[a]["y"] + stops[b]["y"]) / 2))
        if not cands:
            continue
        cands = sorted(cands)
        cx = np.mean([c[0] for c in cands])
        cy = np.mean([c[1] for c in cands])

        def score(c):
            free = min((np.hypot(c[0] - p[0], c[1] - p[1]) for p in placed), default=np.inf)
            return (min(free, 1500.0), -np.hypot(c[0] - cx, c[1] - cy))

        x, y = max(cands, key=score)
        placed.append((x, y))
        color = C_RAIL if lines[line][0]["mode"] == "rail" else C_BUS
        ax.text(x, y, line, fontsize=7, fontweight="bold", color=color,
                ha="center", va="center", zorder=4,
                bbox=dict(boxstyle="round,pad=0.2", facecolor="white",
                          edgecolor=color, linewidth=0.8, alpha=0.9))


def plot_map(lines, summary, stops, inside, poly, path):
    coverage = dict(zip(summary["Line"], summary["Furttal coverage"]))
    fig, ax = plt.subplots(figsize=(10, 9))
    gpd.GeoSeries([poly], crs=TARGET_CRS).plot(
        ax=ax, facecolor="#eef3fa", edgecolor="#4a5b70", linewidth=1.2, zorder=1)

    for line, rs in lines.items():
        rail = rs[0]["mode"] == "rail"
        color = C_RAIL if rail else C_BUS
        ls = "-" if coverage[line] == FULLY else LS_PARTIAL
        drawn = set()
        for r in rs:
            seq = tuple(r["stop_ids"])
            if seq in drawn:
                continue
            drawn.add(seq)
            ax.plot([stops[s]["x"] for s in seq], [stops[s]["y"] for s in seq],
                    color=color, linewidth=2.6 if rail else 1.4,
                    linestyle=ls, alpha=0.85, zorder=2)

    xs = [stops[s]["x"] for s in inside]
    ys = [stops[s]["y"] for s in inside]
    ax.scatter(xs, ys, s=10, color=C_TEXT, zorder=3, linewidths=0)

    label_lines(ax, lines, stops, inside)

    minx, miny, maxx, maxy = poly.bounds
    ax.set_xlim(minx - 3000, maxx + 3000)
    ax.set_ylim(miny - 3000, maxy + 3000)
    ax.set_aspect("equal")
    ax.set_axis_off()
    for s in ax.spines.values():
        s.set_visible(False)
    handles = [
        Line2D([], [], color=C_RAIL, lw=2.6, label=f"Rail - {FULLY}"),
        Line2D([], [], color=C_RAIL, lw=2.6, ls=LS_PARTIAL, label=f"Rail - {PARTIALLY}"),
        Line2D([], [], color=C_BUS, lw=1.4, label=f"Bus - {FULLY}"),
        Line2D([], [], color=C_BUS, lw=1.4, ls=LS_PARTIAL, label=f"Bus - {PARTIALLY}"),
        Line2D([], [], color=C_TEXT, marker="o", lw=0, ms=4, label="Stop in Furttal"),
    ]
    ax.legend(handles=handles, loc="upper left", fontsize=8, frameon=False)
    ax.set_title("PT lines serving the Furttal (stop-to-stop, straight lines)",
                 color=C_TEXT, fontsize=11, loc="left")
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


def plot_occupancy(summary, path, unit="occ. [pax]",
                   xlabel=f"Passengers on board (x{SAMPLE_SCALE} scaled)",
                   title="Occupancy per line (stop-to-stop segments)", ref_line=None):
    modes = [m for m in ("rail", "bus") if (summary["Mode"] == m).any()]
    counts = [int((summary["Mode"] == m).sum()) for m in modes]
    fig, axes = plt.subplots(len(modes), 2, figsize=(11, 1.2 + 0.28 * sum(counts) + 0.8 * len(modes)),
                             gridspec_kw={"height_ratios": counts}, squeeze=False)
    for i, mode in enumerate(modes):
        df = summary[summary["Mode"] == mode].iloc[::-1]
        y = np.arange(len(df))
        xmax = np.nanmax(df[[f"Line max {unit}", f"Furttal max {unit}"]].to_numpy())
        if ref_line is not None:
            xmax = max(xmax, ref_line)
        for j, prefix in enumerate(("Line", "Furttal")):
            ax = axes[i, j]
            ax.hlines(y, df[f"{prefix} min {unit}"], df[f"{prefix} max {unit}"],
                      color="#a8c8ef", linewidth=3)
            ax.scatter(df[f"{prefix} avg {unit}"], y, color=C_FULLY, s=28, zorder=3,
                       edgecolors="white", linewidths=1)
            if ref_line is not None:
                ax.axvline(ref_line, color=C_TEXT2, linewidth=1, linestyle=(0, (3, 2)), zorder=1)
            ax.set_yticks(y, df["Line"])
            ax.set_xlim(0, (xmax if np.isfinite(xmax) and xmax > 0 else 1) * 1.05)
            style_axis(ax)
            scope = "whole line" if prefix == "Line" else "Furttal segments"
            ax.set_title(f"{mode.capitalize()} - {scope}", color=C_TEXT, fontsize=10, loc="left")
            if i == len(modes) - 1:
                ax.set_xlabel(xlabel, color=C_TEXT2, fontsize=8)
    handles = [Line2D([], [], color="#a8c8ef", lw=3, label="min - max"),
               Line2D([], [], color=C_FULLY, marker="o", lw=0, ms=6, label="average (km-weighted)")]
    if ref_line is not None:
        handles.append(Line2D([], [], color=C_TEXT2, lw=1, ls=(0, (3, 2)),
                              label=f"{ref_line:.0f} % = full vehicle"))
    fig.legend(handles=handles, loc="upper right", fontsize=8, frameon=False, ncol=len(handles))
    fig.suptitle(title, x=0.01, ha="left",
                 color=C_TEXT, fontsize=12)
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


def plot_hourly(hourly, path):
    fig, ax = plt.subplots(figsize=(12, 1.5 + 0.3 * len(hourly)))
    # Colour scale capped at 100 % so single outliers do not wash out the rest
    im = ax.imshow(hourly.to_numpy(dtype=float), aspect="auto", cmap="Blues",
                   vmin=0, vmax=100, interpolation="nearest")
    ax.set_xticks(range(hourly.shape[1]), [f"{h:02d}" for h in hourly.columns], fontsize=8)
    ax.set_yticks(range(hourly.shape[0]), hourly.index, fontsize=8)
    ax.set_xlabel("Hour of day (segment departure)", color=C_TEXT2, fontsize=8)
    ax.tick_params(colors=C_TEXT2, length=0)
    for s in ax.spines.values():
        s.set_visible(False)
    ax.set_facecolor("#f4f4f4")  # hours without service
    cb = fig.colorbar(im, ax=ax, fraction=0.025, pad=0.01, extend="max")
    cb.set_label("Overall load factor [%] (capped at 100)", color=C_TEXT2, fontsize=8)
    cb.ax.tick_params(labelsize=8, colors=C_TEXT2)
    cb.outline.set_visible(False)
    ax.set_title("Overall load factor on Furttal segments by hour (grey = no service)",
                 color=C_TEXT, fontsize=11, loc="left")
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


# --- 5. Excel ----------------------------------------------------------------
def write_excel(path, sheets):
    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        for name, df in sheets.items():
            df.to_excel(xw, sheet_name=name, index=name == "Hourly load factor")
            ws = xw.sheets[name]
            ws.freeze_panes = "B2"
            for col in ws.columns:
                width = max(len(str(c.value)) if c.value is not None else 0 for c in col[:200])
                ws.column_dimensions[col[0].column_letter].width = min(max(width + 2, 8), 45)


# --- Main --------------------------------------------------------------------
def main():
    sys.stdout.reconfigure(encoding="utf-8")
    OUT_DIR.mkdir(exist_ok=True)

    print("1) Loading schedule, vehicles and Furttal boundary ...")
    stops, routes = load_schedule(SCHEDULE_FILE)
    veh_cap = load_vehicle_capacity(VEHICLES_FILE)
    poly = load_furttal(BOUNDARY_FILE)

    ids = list(stops)
    mask = shapely.contains_xy(poly, [stops[s]["x"] for s in ids], [stops[s]["y"] for s in ids])
    inside = {s for s, m in zip(ids, mask) if m}
    print(f"   {len(stops):,} stops, {len(inside)} inside Furttal")

    # Line IDs (bus/rail) with at least one stop in Furttal. Grouping by name is
    # done only among these IDs, so unrelated lines sharing a number elsewhere in
    # the canton are not merged in.
    sel_ids = {r["line_id"] for r in routes
               if r["mode"] in MODES and any(s in inside for s in r["stop_ids"])}
    sel_routes = [r for r in routes if r["line_id"] in sel_ids and r["mode"] in MODES]
    name_modes = Counter(n for n, _ in {(r["line_name"], r["mode"]) for r in sel_routes})
    lines = defaultdict(list)
    for r in sel_routes:
        r["line"] = (r["line_name"] if name_modes[r["line_name"]] == 1
                     else f"{r['line_name']} ({r['mode']})")
        lines[r["line"]].append(r)
    print(f"   {len(lines)} lines ({len(sel_ids)} line IDs) serve the Furttal")

    print("2) Reconstructing occupancy from events ...")
    seg = get_segments(sel_ids)
    route_line = {r["route_id"]: r["line"] for r in sel_routes}
    seg["line"] = seg["route_id"].map(route_line)
    seg = seg.dropna(subset=["line"])
    seg["load"] = seg["load_sim"] * SAMPLE_SCALE
    seg["capacity"] = seg["vehicle"].map(veh_cap)
    seg["lf"] = seg["load"] / seg["capacity"]
    seg["in_furttal"] = seg["from_stop"].isin(inside) | seg["to_stop"].isin(inside)
    seg = add_segment_km(seg, stops)
    print(f"   {len(seg):,} segments, {seg['departure_id'].nunique():,} trips")

    print("3) Computing line indicators ...")
    summary = build_summary(lines, stops, inside, seg)

    usage = hourly_usage(seg, dict(zip(summary["Line"], summary["Mode"])))
    periods = underused_periods(usage, seg)
    per_line = (periods.groupby("Line")
                .agg(h=("Hours", "sum"), p=("Period", ", ".join)) if not periods.empty
                else pd.DataFrame(columns=["h", "p"]))
    served = usage.groupby("line")["hour"].count()
    summary["Underused hours / served hours"] = summary["Line"].map(
        lambda ln: f"{int(per_line['h'].get(ln, 0))} / {int(served.get(ln, 0))}")
    summary["Underused periods"] = summary["Line"].map(lambda ln: per_line["p"].get(ln, ""))
    usage_out = usage.assign(hour=usage["hour"].map(lambda x: f"{x:02d}:00")).round(1).rename(
        columns={"line": "Line", "mode": "Mode", "hour": "Hour", "underused": "Underused",
                 **USAGE_COLS})
    usage_out = usage_out[["Line", "Mode", "Hour", *USAGE_COLS.values(), "Underused"]]

    fseg = seg[seg["in_furttal"]].assign(hour=(seg["dep_time"] // 3600).astype(int))
    fh = fseg.groupby(["line", "hour"])[["pkm", "ckm"]].sum()
    hourly = (ratio(fh["pkm"], fh["ckm"], 100).round(1)
              .unstack("hour").reindex(summary["Line"]))
    if not hourly.empty:
        hourly = hourly.reindex(columns=range(hourly.columns.min(), hourly.columns.max() + 1))
    hourly.index.name = "Line"

    furttal_stops = (pd.DataFrame(
        [{"Stop": stops[s]["name"], "Stop area": stops[s]["area"],
          "Line": r["line"], "Mode": r["mode"]}
         for r in sel_routes for s in set(r["stop_ids"]) if s in inside])
        .drop_duplicates()
        .groupby(["Stop", "Stop area"])
        .agg(Lines=("Line", lambda x: ", ".join(sorted(set(x), key=natural_key))),
             Modes=("Mode", lambda x: ", ".join(sorted(set(x)))))
        .reset_index())

    seg_out = seg.assign(
        from_name=seg["from_stop"].map(lambda s: stops[s]["name"]),
        to_name=seg["to_stop"].map(lambda s: stops[s]["name"]),
        dep=seg["dep_time"].map(s_to_hms),
        arr=seg["arr_time"].map(s_to_hms),
        lf=(seg["lf"] * 100).round(1),
        km=seg["km"].round(3),
    )[["line", "route_id", "departure_id", "vehicle", "from_name", "to_name", "dep", "arr",
       "km", "load_sim", "load", "capacity", "lf", "in_furttal"]].rename(columns={
        "line": "Line", "route_id": "Route", "departure_id": "Departure", "vehicle": "Vehicle",
        "from_name": "From stop", "to_name": "To stop", "dep": "Departure time",
        "arr": "Arrival time", "km": "Length [km]", "load_sim": "Load (simulated)",
        "load": f"Load x{SAMPLE_SCALE} [pax]", "capacity": "Capacity",
        "lf": "Load factor [%]", "in_furttal": "Furttal segment"})
    seg_out = seg_out.sort_values(["Line", "Departure", "Departure time"])
    if len(seg_out) > 1_000_000:  # Excel row limit
        print("   >1M segments: writing only Furttal segments to Excel")
        seg_out = seg_out[seg_out["Furttal segment"]]

    print("4) Writing outputs ...")
    xlsx = OUT_DIR / "PT_lines_Furttal.xlsx"
    method = pd.DataFrame({"Note": [
        "Overall load factor = sum(passengers x segment km) / sum(capacity x segment km) "
        "= passenger-km / place-km: all passengers on board vs. all places offered.",
        "Avg occ. = passenger-km / vehicle-km (passengers on board, weighted by distance).",
        "Segment km = straight-line distance between the two stops (LV95).",
        f"Passengers scaled x{SAMPLE_SCALE} (10 % sample); capacity = seats + standing.",
        "Summary: min / max load factor = lowest / highest overall load factor of a single "
        "trip; min / max occ. = lowest / highest load on a single segment.",
        "Hour = hour of segment departure. Hourly usage and underused periods cover the "
        "whole line; 'Hourly load factor' covers Furttal segments only.",
        "Offered places = sum over trips of the vehicle capacity.",
    ]})
    write_excel(xlsx, {"Summary": summary, "Underused periods": periods,
                       "Hourly usage": usage_out, "Hourly load factor": hourly,
                       "Furttal stops": furttal_stops, "Segments": seg_out, "Method": method})
    plot_map(lines, summary, stops, inside, poly, OUT_DIR / "map_lines_Furttal.png")
    plot_occupancy(summary, OUT_DIR / "occupancy_by_line.png")
    plot_occupancy(summary, OUT_DIR / "occupancy_relative_by_line.png",
                   unit="load factor [%]",
                   xlabel="Overall load factor = passenger-km / place-km [%]",
                   title="Overall load factor per line (range = single trips)", ref_line=100)
    if not hourly.empty:
        plot_hourly(hourly, OUT_DIR / "load_factor_by_hour.png")
    print(f"   written to {OUT_DIR}")

    pd.set_option("display.width", 250, "display.max_columns", 50, "display.max_rows", 200)
    cols = ["Line", "Mode", "Furttal coverage", "First departure", "Last departure",
            f"Headway H {list(PERIODS)[0]} [min]", f"Headway R {list(PERIODS)[0]} [min]",
            "Line min occ. [pax]", "Line avg occ. [pax]", "Line max occ. [pax]",
            "Furttal avg occ. [pax]", "Furttal max occ. [pax]"]
    print("\nAbsolute occupancy\n" + summary[cols].to_string(index=False))
    cols = ["Line", "Mode", "Vehicle capacity [pax]",
            "Line min load factor [%]", "Line avg load factor [%]", "Line max load factor [%]",
            "Furttal min load factor [%]", "Furttal avg load factor [%]",
            "Furttal max load factor [%]"]
    print("\nRelative occupancy (overall load factor = passenger-km / place-km)\n"
          + summary[cols].to_string(index=False))
    rules = ", ".join(f"{m}: {'load factor' if k == 'lf' else 'avg pax'} < {t:g}"
                      for m, (k, t) in UNDERUSED_RULE.items())
    print(f"\nUnderused periods ({rules})\n"
          + summary[["Line", "Mode", "Underused hours / served hours", "Underused periods"]]
          .to_string(index=False))


if __name__ == "__main__":
    main()

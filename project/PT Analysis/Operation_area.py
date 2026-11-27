"""
Create the DRT operation area shapefile for the Furttal region.

Steps:
1. Load swissBOUNDARIES3D municipality polygons (HOHEITSGEBIET) and make sure
   they are in CH1903+ / LV95 (EPSG:2056).
2. Select the Furttal municipalities.
3. Dissolve them into one polygon and write operation_area_Furttal.shp.
4. Save a PNG plot for a visual check.
"""
from pathlib import Path

import geopandas as gpd
import matplotlib.pyplot as plt

# --- Paths -------------------------------------------------------------------
INPUT_SHP = Path(
    r"C:\Users\degr\Downloads\swissboundaries3d_2025-04_2056_5728.shp"
    r"\swissBOUNDARIES3D_1_5_TLM_HOHEITSGEBIET.shp"
)
OUTPUT_DIR = Path(__file__).resolve().parents[1] / "Zurich_10pct" / "Boundary"
OUTPUT_SHP = OUTPUT_DIR / "operation_area_Furttal.shp"
OUTPUT_PNG = OUTPUT_DIR / "operation_area_Furttal.png"

TARGET_CRS = "EPSG:2056"  # CH1903+ / LV95

MUNICIPALITIES = [
    "Boppelsen",
    "Buchs (ZH)",
    "Dällikon",
    "Dänikon",
    "Hüttikon",
    "Otelfingen",
    "Regensdorf",
]
CANTON_ZH = 1  # KANTONSNUM of Zürich

# --- 1. Load and convert to CH1903+ -----------------------------------------
gdf = gpd.read_file(INPUT_SHP)
if gdf.crs is None:
    gdf = gdf.set_crs(TARGET_CRS)
gdf = gdf.to_crs(TARGET_CRS)

# Drop Z coordinates (swissBOUNDARIES3D is 3D) -> plain 2D polygons
gdf["geometry"] = gdf.geometry.force_2d()

# --- 2. Select municipalities -----------------------------------------------
sel = gdf[
    (gdf["OBJEKTART"] == "Gemeindegebiet")
    & (gdf["KANTONSNUM"] == CANTON_ZH)
    & (gdf["NAME"].isin(MUNICIPALITIES))
]

missing = set(MUNICIPALITIES) - set(sel["NAME"])
if missing:
    raise ValueError(f"Municipalities not found: {missing}")

# A municipality can consist of several parts -> merge per municipality
sel = sel.dissolve(by="NAME", as_index=False, aggfunc={"BFS_NUMMER": "first"})
sel = sel[["NAME", "BFS_NUMMER", "geometry"]]
sel["area_km2"] = sel.geometry.area / 1e6

print(sel[["NAME", "BFS_NUMMER", "area_km2"]].to_string(index=False))
print(f"Total area: {sel['area_km2'].sum():.2f} km2")

# --- 3. Dissolve into one polygon and write shapefile -----------------------
dissolved = sel.dissolve()[["geometry"]]
dissolved["NAME"] = "Furttal"
dissolved["area_km2"] = dissolved.geometry.area / 1e6

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
dissolved.to_file(OUTPUT_SHP, encoding="utf-8")
print(f"Written: {OUTPUT_SHP}")

# --- 4. Plot for visual check -----------------------------------------------
fig, ax = plt.subplots(figsize=(10, 8))
dissolved.plot(ax=ax, facecolor="#cfe3f3", edgecolor="#1f4e79", linewidth=2)
# Municipal borders and names (only for checking, not part of the output)
sel.boundary.plot(ax=ax, color="#1f4e79", linewidth=0.6, linestyle="--")
for _, row in sel.iterrows():
    p = row.geometry.representative_point()
    ax.annotate(row["NAME"], (p.x, p.y), ha="center", fontsize=9)
ax.set_title(
    f"Operation area Furttal ({dissolved['area_km2'].iloc[0]:.2f} km², EPSG:2056)"
)
ax.set_xlabel("E [m]")
ax.set_ylabel("N [m]")
ax.ticklabel_format(useOffset=False, style="plain")
ax.set_aspect("equal")
fig.tight_layout()
fig.savefig(OUTPUT_PNG, dpi=150)
print(f"Written: {OUTPUT_PNG}")

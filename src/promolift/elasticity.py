"""Estimate price elasticity from sales history.

Elasticity answers one question: when the price drops by 1%, by how many percent do sales rise?
An elasticity of -3 means a 1% cut sells about 3% more. Anything between 0 and -1 is "inelastic":
the product sells at roughly the same rate whatever the price, so discounting it gives money away.

The estimate is an ordinary least squares fit of log(units) against log(price). It is written out
by hand so the package needs nothing beyond the standard library, and so the arithmetic is readable.
"""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


# Two-sided 95% critical values of Student's t, for 1 to 30 degrees of freedom.
_T95 = [
    12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228,
    2.201, 2.179, 2.160, 2.145, 2.131, 2.120, 2.110, 2.101, 2.093, 2.086,
    2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048, 2.045, 2.042,
]


def t_critical(degrees: int) -> float:
    """The multiplier for a 95% range. Few weeks means a wider range, so the table matters."""
    if degrees < 1:
        raise ValueError("need at least 1 degree of freedom")
    if degrees <= len(_T95):
        return _T95[degrees - 1]
    z = 1.959964  # beyond the table, the usual series around the normal value is accurate enough
    return z + (z**3 + z) / (4 * degrees) + (5 * z**5 + 16 * z**3 + 3 * z) / (96 * degrees**2)


@dataclass(frozen=True)
class Elasticity:
    sku: str
    elasticity: float
    """Percent change in units for a 1% change in price. Normally negative."""
    r_squared: float
    """How much of the movement in sales the price explains, from 0 to 1."""
    observations: int
    base_price: float
    """The highest price seen, taken as the regular price."""
    base_units: float
    """Typical weekly units at the regular price, read off the fitted line."""
    std_error: float = 0.0
    """Standard error of the elasticity: how far it would wander with another set of weeks."""
    low: float = 0.0
    """Lower end of the 95% range for the elasticity."""
    high: float = 0.0
    """Upper end of the 95% range for the elasticity."""
    flagged: tuple[int, ...] = ()
    """Positions (0-based, in the order given) of weeks that sit far from the fitted line."""
    dropped: int = 0
    """How many of the flagged weeks were left out of this fit."""

    @property
    def reliable(self) -> bool:
        """A fit worth acting on: enough weeks, and the price explains a fair share of the sales."""
        return self.observations >= 8 and self.r_squared >= 0.5 and self.elasticity < 0


def _line(xs: list[float], ys: list[float]) -> tuple[float, float, float, float]:
    """Least squares through the points: slope, intercept, residual sum and spread of x."""
    n = len(xs)
    mean_x, mean_y = sum(xs) / n, sum(ys) / n
    spread_x = sum((x - mean_x) ** 2 for x in xs)
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / spread_x
    intercept = mean_y - slope * mean_x
    residual = sum((y - (intercept + slope * x)) ** 2 for x, y in zip(xs, ys))
    return slope, intercept, residual, spread_x


# A week is flagged when it misses the line fitted without it by more than this many typical misses.
OUTLIER_CUTOFF = 4.0
# Floor for the typical miss, in log units (about 2%), so a near-perfect fit does not flag rounding noise.
_MIN_SCALE = 0.02


def _outliers(xs: list[float], ys: list[float]) -> list[int]:
    """Positions of points far from the fitted line. Each week is judged against a line fitted
    to all the other weeks, so one stock-out cannot bend the line towards itself and hide.
    """
    n = len(xs)
    if n < 6:
        return []
    found = []
    for i in range(n):
        rest_x, rest_y = xs[:i] + xs[i + 1:], ys[:i] + ys[i + 1:]
        if max(rest_x) - min(rest_x) < 1e-9:
            continue
        slope, intercept, residual, _ = _line(rest_x, rest_y)
        scale = max(math.sqrt(residual / (n - 3)), _MIN_SCALE)
        if abs(ys[i] - (intercept + slope * xs[i])) > OUTLIER_CUTOFF * scale:
            found.append(i)
    return found


def fit_elasticity(sku: str, prices: Iterable[float], units: Iterable[float], drop_outliers: bool = False) -> Elasticity:
    """Fit one product. `prices` and `units` are matching weekly observations.

    Weeks far from the fitted line (often a stock-out) are always reported in `flagged`.
    With `drop_outliers` they are left out and the line is fitted again.
    """
    points = [(i, p, u) for i, (p, u) in enumerate(zip(prices, units)) if p > 0 and u > 0]
    if len(points) < 3:
        raise ValueError(f"{sku}: need at least 3 weeks with sales, got {len(points)}")
    xs = [math.log(p) for _, p, _ in points]
    ys = [math.log(u) for _, _, u in points]
    flagged = _outliers(xs, ys) if max(xs) - min(xs) > 1e-9 else []
    names = tuple(points[i][0] for i in flagged)
    dropped = 0
    if drop_outliers and flagged and len(points) - len(flagged) >= 3:
        keep = [i for i in range(len(points)) if i not in set(flagged)]
        points = [points[i] for i in keep]
        xs, ys = [xs[i] for i in keep], [ys[i] for i in keep]
        dropped = len(flagged)
    n = len(points)
    mean_y = sum(ys) / n
    spread_x = sum((x - sum(xs) / n) ** 2 for x in xs)
    if spread_x < 1e-9:
        raise ValueError(f"{sku}: the price never changed, so elasticity cannot be measured")
    slope, intercept, residual, _ = _line(xs, ys)
    total = sum((y - mean_y) ** 2 for y in ys)
    r_squared = 1 - residual / total if total > 1e-12 else 0.0
    base_price = max(p for _, p, _ in points)
    base_units = math.exp(intercept + slope * math.log(base_price))
    # Residual variance uses n - 2 because two numbers (slope and intercept) were fitted.
    std_error = math.sqrt(residual / (n - 2) / spread_x)
    half = t_critical(n - 2) * std_error
    return Elasticity(sku, slope, max(0.0, r_squared), n, base_price, base_units,
                      std_error, slope - half, slope + half, names, dropped)


def read_sales(path: str | Path) -> dict[str, tuple[list[float], list[float]]]:
    """Read a CSV with the columns sku, price and units (one row per product per week)."""
    by_sku: dict[str, tuple[list[float], list[float]]] = {}
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        missing = {"sku", "price", "units"} - {name.strip().lower() for name in (reader.fieldnames or [])}
        if missing:
            raise ValueError(f"{path}: missing column(s): {', '.join(sorted(missing))}")
        for row in reader:
            clean = {key.strip().lower(): (value or "").strip() for key, value in row.items() if key}
            if not clean.get("sku"):
                continue
            prices, units = by_sku.setdefault(clean["sku"], ([], []))
            prices.append(float(clean["price"]))
            units.append(float(clean["units"]))
    return by_sku


def read_weeks(path: str | Path) -> dict[str, list[str]]:
    """The week label of each row, per product, in file order. Uses the `week` column when there
    is one, and the row's place in the product's list (from 1) when there is not.
    """
    labels: dict[str, list[str]] = {}
    for row in _read_rows(path, {"sku"}):
        if row.get("sku"):
            rows = labels.setdefault(row["sku"], [])
            rows.append(row.get("week") or str(len(rows) + 1))
    return labels


def fit_all(path: str | Path, drop_outliers: bool = False) -> tuple[list[Elasticity], list[str]]:
    """Fit every product in a sales file. Returns the fits, and a note for each product skipped."""
    fits: list[Elasticity] = []
    skipped: list[str] = []
    for sku, (prices, units) in read_sales(path).items():
        try:
            fits.append(fit_elasticity(sku, prices, units, drop_outliers))
        except ValueError as problem:
            skipped.append(str(problem))
    return sorted(fits, key=lambda fit: fit.elasticity), skipped


def _check_margin(where: str, value: float) -> float:
    if not 0 < value < 1:
        raise ValueError(f"{where}: margin must be between 0 and 1, got {value:g}")
    return value


def _read_rows(path: str | Path, required: set[str]) -> list[dict[str, str]]:
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        names = {name.strip().lower() for name in (reader.fieldnames or [])}
        if required - names:
            raise ValueError(f"{path}: missing column(s): {', '.join(sorted(required - names))}")
        return [{key.strip().lower(): (value or "").strip() for key, value in row.items() if key} for row in reader]


def read_margins(sales: str | Path | None = None, margins: str | Path | None = None) -> dict[str, float]:
    """Per-product margins: an optional `margin` column in the sales file, and an optional file
    with the columns sku and margin. The separate file wins. Products with no margin are left out,
    so the caller's default applies to them.
    """
    found: dict[str, float] = {}
    if sales is not None:
        with open(sales, newline="", encoding="utf-8-sig") as handle:
            has_column = "margin" in {name.strip().lower() for name in (csv.DictReader(handle).fieldnames or [])}
        if has_column:
            for row in _read_rows(sales, {"sku"}):
                if row.get("sku") and row.get("margin"):
                    value = _check_margin(f"{sales}: {row['sku']}", float(row["margin"]))
                    if found.setdefault(row["sku"], value) != value:
                        raise ValueError(f"{sales}: {row['sku']} has more than one margin")
    if margins is not None:
        for row in _read_rows(margins, {"sku", "margin"}):
            if row.get("sku") and row.get("margin"):
                found[row["sku"]] = _check_margin(f"{margins}: {row['sku']}", float(row["margin"]))
    return found

import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from promolift import best_discount, fit_all, fit_elasticity, plan_budget, profit_change, read_margins, t_critical, units_multiplier  # noqa: E402

SALES = ROOT / "examples" / "sales.csv"
TRUE = {
    "fridge-family-650": -5.5, "fridge-compact-300": -4.2, "washer-front-9kg": -3.6,
    "washer-top-12kg": -2.0, "dryer-heat-pump": -0.6, "ac-split-1.5t": -0.9,
}


class Elasticity(unittest.TestCase):
    def test_exact_data_gives_the_exact_answer(self):
        prices = [100, 90, 80, 70, 60]
        units = [50 * (p / 100) ** -2.5 for p in prices]
        fit = fit_elasticity("x", prices, units)
        self.assertAlmostEqual(fit.elasticity, -2.5, places=6)
        self.assertAlmostEqual(fit.r_squared, 1.0, places=6)
        self.assertAlmostEqual(fit.base_units, 50, places=4)
        self.assertEqual(fit.base_price, 100)

    def test_noisy_sample_recovers_the_true_elasticities(self):
        fits, skipped = fit_all(SALES)
        self.assertEqual(skipped, [])
        self.assertEqual({fit.sku for fit in fits}, set(TRUE))
        for fit in fits:
            self.assertAlmostEqual(fit.elasticity, TRUE[fit.sku], delta=0.5, msg=fit.sku)
            self.assertTrue(fit.reliable, fit.sku)

    def test_range_matches_a_case_worked_out_by_hand(self):
        # log price 0..4 against log units 1,3,2,5,4: slope 0.8, residual sum 3.6,
        # variance 3.6 / 3 = 1.2, standard error sqrt(1.2 / 10), t for 3 degrees = 3.182.
        prices = [math.exp(x) for x in range(5)]
        units = [math.exp(y) for y in (1, 3, 2, 5, 4)]
        fit = fit_elasticity("x", prices, units)
        half = 3.182 * math.sqrt(0.12)
        self.assertAlmostEqual(fit.elasticity, 0.8, places=9)
        self.assertAlmostEqual(fit.std_error, math.sqrt(0.12), places=9)
        self.assertAlmostEqual(fit.low, 0.8 - half, places=9)
        self.assertAlmostEqual(fit.high, 0.8 + half, places=9)

    def test_exact_data_has_no_range(self):
        fit = fit_elasticity("x", [100, 90, 80, 70, 60], [50 * (p / 100) ** -2.5 for p in (100, 90, 80, 70, 60)])
        self.assertAlmostEqual(fit.high - fit.low, 0.0, places=6)

    def test_range_contains_the_estimate_and_narrows_with_more_weeks(self):
        fits, _ = fit_all(SALES)
        for fit in fits:
            self.assertLess(fit.low, fit.elasticity)
            self.assertGreater(fit.high, fit.elasticity)
        self.assertGreater(t_critical(3), t_critical(10))
        self.assertGreater(t_critical(30), t_critical(100))
        self.assertAlmostEqual(t_critical(100), 1.984, places=3)

    def test_a_price_that_never_moves_cannot_be_measured(self):
        with self.assertRaises(ValueError):
            fit_elasticity("flat", [100, 100, 100, 100], [10, 12, 9, 11])

    def test_too_few_weeks_is_refused(self):
        with self.assertRaises(ValueError):
            fit_elasticity("new", [100, 90], [10, 14])

    def test_weeks_with_no_sales_are_ignored(self):
        fit = fit_elasticity("x", [100, 90, 80, 70], [50, 0, 50 * 0.8 ** -2, 50 * 0.7 ** -2])
        self.assertEqual(fit.observations, 3)


class Discounts(unittest.TestCase):
    def test_no_discount_changes_nothing(self):
        self.assertEqual(units_multiplier(-3, 0), 1)
        self.assertAlmostEqual(profit_change(-3, 0.3, 0), 0)

    def test_inelastic_products_never_repay_a_discount(self):
        self.assertEqual(best_discount(-0.6, 0.3), 0)
        self.assertEqual(best_discount(-1.0, 0.3), 0)
        self.assertLess(profit_change(-0.6, 0.3, 0.1), 0)

    def test_best_discount_is_where_profit_peaks(self):
        best = best_discount(-5.5, 0.3)
        self.assertAlmostEqual(best, 0.14, places=2)
        peak = profit_change(-5.5, 0.3, best)
        self.assertGreater(peak, 0)
        self.assertGreaterEqual(peak, profit_change(-5.5, 0.3, best - 0.02))
        self.assertGreaterEqual(peak, profit_change(-5.5, 0.3, best + 0.02))

    def test_thin_margins_need_very_elastic_products(self):
        self.assertEqual(best_discount(-3.0, 0.3), 0)       # a cut earns less than it gives away
        self.assertGreater(best_discount(-3.0, 0.5), 0)     # the same product with more margin

    def test_best_discount_respects_the_ceiling(self):
        self.assertLessEqual(best_discount(-40, 0.6, max_discount=0.2), 0.2)

    def test_margin_must_be_a_share(self):
        with self.assertRaises(ValueError):
            profit_change(-3, 1.2, 0.1)


class Planning(unittest.TestCase):
    def setUp(self):
        self.fits = [fit for fit in fit_all(SALES)[0] if fit.reliable]

    def test_the_plan_stays_inside_the_budget(self):
        for budget in (500, 5_000, 50_000):
            plan = plan_budget(self.fits, budget)
            self.assertLessEqual(plan.spend, budget + 1e-6)

    def test_money_goes_to_products_that_repay_it(self):
        plan = plan_budget(self.fits, 20_000)
        by_sku = {line.sku: line for line in plan.lines}
        self.assertGreater(by_sku["fridge-family-650"].discount, 0)
        self.assertEqual(by_sku["dryer-heat-pump"].discount, 0)
        self.assertEqual(by_sku["ac-split-1.5t"].discount, 0)
        self.assertGreater(plan.extra_profit, 0)

    def test_targeting_beats_spreading_the_same_budget_evenly(self):
        plan = plan_budget(self.fits, 20_000)
        self.assertGreater(plan.extra_profit, plan.even_split_profit)

    def test_a_bigger_budget_never_earns_less(self):
        small, big = plan_budget(self.fits, 2_000), plan_budget(self.fits, 20_000)
        self.assertGreaterEqual(big.extra_profit, small.extra_profit - 1e-6)

    def test_no_budget_means_no_discounts(self):
        plan = plan_budget(self.fits, 0)
        self.assertTrue(all(line.discount == 0 for line in plan.lines))
        self.assertTrue(math.isclose(plan.extra_profit, 0, abs_tol=1e-9))


class Margins(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir))

    def write(self, name, text):
        path = self.dir / name
        path.write_text(text)
        return path

    def twins(self):
        prices = [100, 95, 90, 85, 80, 75, 70, 65]
        rows = "".join(f"{sku},{w},{p},{50 * (p / 100) ** -4}\n" for sku in ("a", "b") for w, p in enumerate(prices))
        return rows

    def test_same_elasticity_different_margin_gets_a_different_discount(self):
        sales = self.write("s.csv", "sku,week,price,units,margin\n" + "".join(
            line + ("," + ("0.5" if line.startswith("a") else "0.3")) + "\n" for line in self.twins().splitlines()))
        fits, _ = fit_all(sales)
        self.assertAlmostEqual(fits[0].elasticity, fits[1].elasticity, places=6)
        plan = plan_budget(fits, 100_000, 0.3, 0.4, read_margins(sales))
        by_sku = {line.sku: line for line in plan.lines}
        self.assertGreater(by_sku["a"].discount, by_sku["b"].discount)
        self.assertEqual(best_discount(-4, 0.3), by_sku["b"].discount)

    def test_products_without_a_margin_use_the_default(self):
        sales = self.write("s.csv", "sku,week,price,units,margin\na,1,10,5,0.4\nb,1,10,5,\n")
        self.assertEqual(read_margins(sales), {"a": 0.4})

    def test_a_margins_file_overrides_the_sales_column(self):
        sales = self.write("s.csv", "sku,week,price,units,margin\na,1,10,5,0.4\nb,1,10,5,0.2\n")
        other = self.write("m.csv", "sku,margin\na,0.6\n")
        self.assertEqual(read_margins(sales, other), {"a": 0.6, "b": 0.2})

    def test_bad_margins_are_refused(self):
        sales = self.write("s.csv", "sku,week,price,units,margin\na,1,10,5,1.5\n")
        with self.assertRaises(ValueError):
            read_margins(sales)
        conflict = self.write("c.csv", "sku,week,price,units,margin\na,1,10,5,0.3\na,2,9,6,0.4\n")
        with self.assertRaises(ValueError):
            read_margins(conflict)
        with self.assertRaises(ValueError):
            read_margins(None, self.write("n.csv", "sku,cost\na,3\n"))

    def test_the_command_line_uses_margins_from_a_file(self):
        base = self.write("s.csv", "sku,week,price,units\n" + self.twins())
        margins = self.write("m.csv", "sku,margin\na,0.5\n")
        result = subprocess.run([sys.executable, "-m", "promolift.cli", "fit", str(base), "--margins", str(margins), "--format", "json"],
                                capture_output=True, text=True, cwd=ROOT, env={"PYTHONPATH": str(ROOT / "src")})
        self.assertEqual(result.returncode, 0, result.stderr)
        best = {p["sku"]: p["best_discount"] for p in json.loads(result.stdout)["products"]}
        self.assertGreater(best["a"], best["b"])


class StockOuts(unittest.TestCase):
    PRICES = [100, 100, 90, 80, 100, 70, 100, 85, 60, 100, 75, 95, 65, 100, 88, 78, 100, 70, 92, 82]

    def weeks(self, stock_out_at=None):
        units = [50 * (p / 100) ** -2.5 for p in self.PRICES]
        if stock_out_at is not None:
            units[stock_out_at] *= 0.1  # the shelf ran empty: almost nothing sold at the normal price
        return units

    def test_a_clean_history_flags_nothing(self):
        fit = fit_elasticity("x", self.PRICES, self.weeks())
        self.assertEqual(fit.flagged, ())

    def test_one_stock_out_week_is_flagged_and_bends_the_fit(self):
        fit = fit_elasticity("x", self.PRICES, self.weeks(stock_out_at=6))
        self.assertEqual(fit.flagged, (6,))
        self.assertEqual(fit.dropped, 0)
        self.assertLess(fit.elasticity, -3.0)  # pushed well away from the true -2.5

    def test_dropping_the_stock_out_recovers_the_true_elasticity(self):
        fit = fit_elasticity("x", self.PRICES, self.weeks(stock_out_at=6), drop_outliers=True)
        self.assertAlmostEqual(fit.elasticity, -2.5, places=6)
        self.assertEqual(fit.dropped, 1)
        self.assertEqual(fit.observations, len(self.PRICES) - 1)

    def test_dropping_changes_nothing_when_nothing_is_flagged(self):
        plain = fit_elasticity("x", self.PRICES, self.weeks())
        dropped = fit_elasticity("x", self.PRICES, self.weeks(), drop_outliers=True)
        self.assertEqual(plain.elasticity, dropped.elasticity)

    def test_the_sample_fit_survives_dropping(self):
        kept, _ = fit_all(SALES)
        dropped, _ = fit_all(SALES, drop_outliers=True)
        for a, b in zip(sorted(kept, key=lambda f: f.sku), sorted(dropped, key=lambda f: f.sku)):
            self.assertAlmostEqual(a.elasticity, b.elasticity, delta=0.3, msg=a.sku)

    def test_the_command_line_names_the_week_and_drops_it_on_request(self):
        rows = ["sku,week,price,units"]
        rows += [f"a,{i + 1},{p},{u:.4f}" for i, (p, u) in enumerate(zip(self.PRICES, self.weeks(stock_out_at=6)))]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sales.csv"
            path.write_text("\n".join(rows) + "\n")
            run = lambda *extra: subprocess.run([sys.executable, "-m", "promolift.cli", "fit", str(path), "--format", "json", *extra],
                                                capture_output=True, text=True, cwd=ROOT, env={"PYTHONPATH": str(ROOT / "src")})
            kept, dropped = run(), run("--drop-outliers")
        self.assertEqual(kept.returncode, 0, kept.stderr)
        self.assertIn("week 7", kept.stderr)
        self.assertIn("--drop-outliers", kept.stderr)
        self.assertEqual(json.loads(kept.stdout)["products"][0]["flagged_weeks"], 1)
        self.assertIn("left out of the fit", dropped.stderr)
        product = json.loads(dropped.stdout)["products"][0]
        self.assertEqual(product["dropped_weeks"], 1)
        self.assertAlmostEqual(product["elasticity"], -2.5, places=2)


class CommandLine(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-m", "promolift.cli", *args], capture_output=True, text=True, cwd=ROOT, env={"PYTHONPATH": str(ROOT / "src")})

    def test_fit_prints_every_product(self):
        result = self.run_cli("fit", str(SALES))
        self.assertEqual(result.returncode, 0, result.stderr)
        for sku in TRUE:
            self.assertIn(sku, result.stdout)
        self.assertIn("elasticity (95% range)", result.stdout)
        self.assertRegex(result.stdout, r"-\d\.\d\d \(-\d\.\d to -\d\.\d\)")

    def test_plan_prints_the_summary(self):
        result = self.run_cli("plan", str(SALES), "--budget", "20000")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Gain from targeting", result.stdout)

    def test_fit_as_json(self):
        result = self.run_cli("fit", str(SALES), "--format", "json")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual({p["sku"] for p in data["products"]}, set(TRUE))
        first = data["products"][0]
        self.assertLess(first["low"], first["elasticity"])
        self.assertLess(first["elasticity"], first["high"])
        self.assertIsInstance(first["reliable"], bool)

    def test_fit_as_markdown(self):
        lines = self.run_cli("fit", str(SALES), "--format", "markdown").stdout.splitlines()
        self.assertTrue(lines[0].startswith("| product | elasticity (95% range)"))
        self.assertEqual(lines[1], "| " + " | ".join(["---"] * 6) + " |")
        self.assertEqual(len(lines), 2 + len(TRUE))

    def test_plan_as_json(self):
        result = self.run_cli("plan", str(SALES), "--budget", "20000", "--format", "json")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["budget"], 20000)
        self.assertEqual(len(data["lines"]), len(TRUE))
        self.assertAlmostEqual(data["gain_over_even_split"], data["extra_profit"] - data["even_split_profit"])

    def test_plan_as_markdown(self):
        result = self.run_cli("plan", str(SALES), "--budget", "20000", "--format", "markdown")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("| product | discount | spend | extra units | extra profit |", result.stdout)
        self.assertIn("- **Gain from targeting:**", result.stdout)

    def test_an_unknown_format_is_refused(self):
        self.assertEqual(self.run_cli("fit", str(SALES), "--format", "xml").returncode, 2)

    def test_a_missing_file_is_a_clean_error(self):
        result = self.run_cli("fit", "nope.csv")
        self.assertEqual(result.returncode, 2)
        self.assertIn("error:", result.stderr)


if __name__ == "__main__":
    unittest.main()

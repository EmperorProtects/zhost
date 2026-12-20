"""Тесты чистых функций расчёта (T002)."""
import ast
import unittest
from pathlib import Path

from zhost import shares
from zhost.shares import (CHECK_INTERVAL_SECONDS, amount_zat, new_paid_until,
                          select_machines, share_zat, uptime_seconds)

BAD_INTS = [1.0, 1.5, True, False, "1", None]


class AmountTest(unittest.TestCase):
    def test_examples(self):
        self.assertEqual(amount_zat(1000, 1), 17)
        self.assertEqual(amount_zat(1000, 60), 1000)

    def test_rounding_boundaries(self):
        self.assertEqual(amount_zat(60, 1), 1)      # ровно, без округления
        self.assertEqual(amount_zat(59, 1), 1)      # 0.98 -> 1
        self.assertEqual(amount_zat(61, 1), 2)      # 1.02 -> 2
        self.assertEqual(amount_zat(1, 1), 1)
        self.assertEqual(amount_zat(1000, 3), 50)
        self.assertEqual(amount_zat(1000, 7), 117)  # 116.67 -> 117

    def test_big_values_exact(self):
        self.assertEqual(amount_zat(10**12, 60), 10**12)
        self.assertEqual(amount_zat(10**15 + 1, 1), (10**15 + 1 + 59) // 60)

    def test_invalid(self):
        for bad in BAD_INTS:
            with self.assertRaises(TypeError):
                amount_zat(bad, 1)
            with self.assertRaises(TypeError):
                amount_zat(1000, bad)
        for p, m in [(0, 1), (-1, 1), (1000, 0), (1000, -5)]:
            with self.assertRaises(ValueError):
                amount_zat(p, m)


class PaidUntilTest(unittest.TestCase):
    def test_underpaid_by_one_unchanged(self):
        self.assertEqual(new_paid_until(1000, 500, 999, 1000, 1000), 500)
        self.assertEqual(new_paid_until(1000, 0, 999, 1000, 1000), 0)

    def test_exact_payment_expired_paid_until(self):
        # paid_until < now: отсчёт от now; 1000 зат при 1000/час = 3600 с
        self.assertEqual(new_paid_until(10000, 500, 1000, 1000, 1000), 13600)
        self.assertEqual(new_paid_until(10000, 0, 1000, 1000, 1000), 13600)

    def test_exact_payment_future_paid_until(self):
        self.assertEqual(new_paid_until(10000, 20000, 1000, 1000, 1000), 23600)

    def test_paid_until_equal_now(self):
        self.assertEqual(new_paid_until(10000, 10000, 1000, 1000, 1000), 13600)

    def test_overpayment_proportional(self):
        self.assertEqual(new_paid_until(0, 0, 2500, 1000, 1000), 9000)

    def test_floor_rounding(self):
        # 17 зат при 1000/час: 17*3600//1000 = 61 (61.2 вниз)
        self.assertEqual(new_paid_until(0, 0, 17, 17, 1000), 61)
        # 1 зат при 7/час: 3600//7 = 514 (514.28 вниз)
        self.assertEqual(new_paid_until(0, 0, 1, 1, 7), 514)

    def test_invalid(self):
        ok = dict(now=10, paid_until=0, received_zat=1, amount_zat=1, price_zat_hour=1)
        new_paid_until(**ok)
        for key in ok:
            for bad in BAD_INTS:
                with self.assertRaises(TypeError, msg="%s=%r" % (key, bad)):
                    new_paid_until(**dict(ok, **{key: bad}))
            with self.assertRaises(ValueError):
                new_paid_until(**dict(ok, **{key: -1}))
        with self.assertRaises(ValueError):
            new_paid_until(**dict(ok, price_zat_hour=0))


class UptimeShareTest(unittest.TestCase):
    def test_interval_constant(self):
        self.assertEqual(CHECK_INTERVAL_SECONDS, 10)

    def test_uptime(self):
        self.assertEqual(uptime_seconds(0), 0)
        self.assertEqual(uptime_seconds(1), 10)
        self.assertEqual(uptime_seconds(360), 3600)

    def test_share(self):
        self.assertEqual(share_zat(3600, 1000), 1000)
        self.assertEqual(share_zat(0, 1000), 0)
        self.assertEqual(share_zat(3599, 1000), 999)  # 999.72 вниз
        self.assertEqual(share_zat(10, 1000), 2)      # 2.77 вниз
        self.assertEqual(share_zat(1, 3599), 0)

    def test_invalid(self):
        for bad in BAD_INTS:
            with self.assertRaises(TypeError):
                uptime_seconds(bad)
            with self.assertRaises(TypeError):
                share_zat(bad, 1000)
            with self.assertRaises(TypeError):
                share_zat(10, bad)
        with self.assertRaises(ValueError):
            uptime_seconds(-1)
        with self.assertRaises(ValueError):
            share_zat(-1, 1000)
        with self.assertRaises(ValueError):
            share_zat(10, 0)


class SelectTest(unittest.TestCase):
    def test_first_invoice_states(self):
        machines = [("a", "ready", None), ("b", "running", None),
                    ("c", "stopped", None), ("d", "assigned", None),
                    ("e", "building", None), ("f", "failed", None)]
        self.assertEqual(select_machines(machines), ["a", "b", "c"])

    def test_first_invoice_no_uptime_filter(self):
        self.assertEqual(select_machines([("a", "ready", None)]), ["a"])

    def test_renewal_excludes_zero_uptime(self):
        machines = [("a", "running", 10), ("b", "running", 0),
                    ("c", "stopped", 3600), ("d", "failed", 3600)]
        self.assertEqual(select_machines(machines), ["a", "c"])

    def test_empty(self):
        self.assertEqual(select_machines([]), [])

    def test_invalid_uptime(self):
        for bad in (1.5, True, "1"):
            with self.assertRaises(TypeError):
                select_machines([("a", "running", bad)])
        with self.assertRaises(ValueError):
            select_machines([("a", "running", -1)])

    def test_unknown_and_case_sensitive_states(self):
        machines = [("a", "READY", None), ("b", "Running", None), ("c", "", None),
                    ("d", None, None), ("e", "unknown", None), ("f", "ready ", None)]
        self.assertEqual(select_machines(machines), [])

    def test_order_and_duplicates_preserved(self):
        machines = [("z", "ready", None), ("a", "stopped", 5), ("z", "running", None)]
        self.assertEqual(select_machines(machines), ["z", "a", "z"])

    def test_accepts_iterator_and_returns_list(self):
        result = select_machines(iter([("a", "ready", None), ("b", "running", 1)]))
        self.assertIs(type(result), list)
        self.assertEqual(result, ["a", "b"])

    def test_does_not_mutate_input(self):
        machines = [("a", "ready", None), ("b", "failed", None)]
        copy = list(machines)
        select_machines(machines)
        self.assertEqual(machines, copy)

    def test_zero_uptime_in_excluded_state_and_all_zero(self):
        self.assertEqual(select_machines([("a", "failed", 0), ("b", "ready", 0)]), [])

    def test_all_filtered_out(self):
        self.assertEqual(select_machines([("a", "assigned", None), ("b", "building", 0)]), [])

    def test_smallest_positive_uptime_kept(self):
        self.assertEqual(select_machines([("a", "running", 1)]), ["a"])

    def test_bool_prev_uptime_rejected_even_false(self):
        with self.assertRaises(TypeError):
            select_machines([("a", "running", False)])


MAX_ZAT = 21_000_000 * 10**8  # 2.1e15 затоши: весь выпуск ZEC


class BigValuesTest(unittest.TestCase):
    def test_amount_max_supply(self):
        self.assertEqual(amount_zat(MAX_ZAT, 60), MAX_ZAT)
        self.assertEqual(amount_zat(MAX_ZAT, 1), (MAX_ZAT + 59) // 60)
        self.assertEqual(amount_zat(MAX_ZAT, 1) * 60 - MAX_ZAT, 0 if MAX_ZAT % 60 == 0 else 60 - MAX_ZAT % 60)

    def test_amount_beyond_float_precision(self):
        big = 2**53 + 1  # float не отличит от 2**53
        self.assertEqual(amount_zat(big, 1), (big + 59) // 60)
        with self.assertRaises(ValueError):  # сумма больше всего выпуска ZEC не пройдёт в базу
            amount_zat(big, 60)

    def test_paid_until_max_supply(self):
        # 1 зат/час: 2.1e15 зат = 2.1e15 часов; результат точный целый
        self.assertEqual(new_paid_until(0, 0, MAX_ZAT, 1, 1), MAX_ZAT * 3600)
        self.assertEqual(new_paid_until(5, 7, MAX_ZAT, MAX_ZAT, MAX_ZAT), 7 + 3600)
        with self.assertRaises(ValueError):  # получено больше всего выпуска ZEC
            new_paid_until(0, 0, 2**53 + 1, 1, 1)
        with self.assertRaises(ValueError):  # срок не помещается в int64 базы
            new_paid_until(2**62, 2**62, MAX_ZAT, 1, 1)

    def test_share_and_uptime_big(self):
        self.assertEqual(share_zat(3600, MAX_ZAT), MAX_ZAT)
        big = 2**53 + 1
        self.assertEqual(share_zat(big, 3600), big)
        self.assertEqual(uptime_seconds(big), big * 10)
        self.assertEqual(type(uptime_seconds(big)), int)

    def test_results_are_int(self):
        for value in (amount_zat(1000, 1), new_paid_until(1, 1, 5, 5, 1000),
                      uptime_seconds(3), share_zat(7, 9)):
            self.assertIs(type(value), int)


class StrictTypesTest(unittest.TestCase):
    def test_int_subclass_rejected(self):
        class MyInt(int):
            pass
        with self.assertRaises(TypeError):
            amount_zat(MyInt(1000), 1)
        with self.assertRaises(TypeError):
            uptime_seconds(MyInt(1))

    def test_decimal_fraction_rejected(self):
        from decimal import Decimal
        from fractions import Fraction
        for bad in (Decimal(1), Fraction(1, 1), float("nan"), float("inf"), b"1", [1]):
            with self.assertRaises(TypeError):
                amount_zat(bad, 1)
            with self.assertRaises(TypeError):
                share_zat(bad, 1)

    def test_invalid_does_not_return_partial(self):
        # недоплата с невалидным аргументом всё равно ошибка, а не «paid_until»
        with self.assertRaises(TypeError):
            new_paid_until(10, 5, 1, 1000, 1.0)
        with self.assertRaises(ValueError):
            new_paid_until(10, 5, 1, 1000, 0)


class ConsistencyTest(unittest.TestCase):
    PRICES = (1, 2, 7, 59, 60, 61, 1000, 3599, 3600, 3601, 123457, 10**9, MAX_ZAT)
    MINUTES = (1, 2, 3, 7, 59, 60, 61, 1440, 43200, 525600)

    def pairs(self):
        # Счёт дороже всего выпуска ZEC отвергается (test_amount_above_supply_rejected).
        return [(p, m) for p in self.PRICES for m in self.MINUTES if p * m <= MAX_ZAT * 60]

    def test_amount_above_supply_rejected(self):
        self.assertEqual(amount_zat(MAX_ZAT, 60), MAX_ZAT)
        with self.assertRaises(ValueError):
            amount_zat(MAX_ZAT, 61)

    def test_exact_payment_covers_requested_time(self):
        for price, minutes in self.pairs():
            amount = amount_zat(price, minutes)
            got = new_paid_until(0, 0, amount, amount, price)
            self.assertGreaterEqual(got, minutes * 60, (price, minutes))

    def test_one_zat_less_is_underpaid(self):
        for price, minutes in self.pairs():
            amount = amount_zat(price, minutes)
            if amount > 1:
                self.assertEqual(new_paid_until(100, 50, amount - 1, amount, price), 50)

    def test_amount_is_minimal(self):
        # amount - 1 не покрывает minutes ровно по формуле: (amount-1)*60 < price*minutes
        for price, minutes in self.pairs():
            amount = amount_zat(price, minutes)
            self.assertGreaterEqual(amount * 60, price * minutes)
            self.assertLess((amount - 1) * 60, price * minutes)

    def test_amount_monotonic_in_minutes_and_price(self):
        prev = 0
        for minutes in range(1, 200):
            cur = amount_zat(1000, minutes)
            self.assertGreaterEqual(cur, prev)
            prev = cur
        prev = 0
        for price in range(1, 200):
            cur = amount_zat(price, 7)
            self.assertGreaterEqual(cur, prev)
            prev = cur

    def test_paid_until_never_decreases_and_at_least_now(self):
        for now, paid in ((0, 0), (100, 50), (100, 100), (100, 900)):
            for received in (1, 17, 1000, 5000):
                got = new_paid_until(now, paid, received, 1, 1000)
                self.assertGreaterEqual(got, paid)
                self.assertGreaterEqual(got, now)

    def test_two_payments_not_more_than_one_combined(self):
        # потеря на округлении: две оплаты подряд дают не больше, чем одна суммарная
        price = 7
        one = new_paid_until(0, 0, 3, 1, price)
        first = new_paid_until(0, 0, 1, 1, price)
        second = new_paid_until(0, first, 2, 1, price)
        self.assertLessEqual(second, one)

    def test_underpay_ignores_now(self):
        for now in (0, 10, 10**12):
            self.assertEqual(new_paid_until(now, 42, 5, 6, 1000), 42)

    def test_overpay_by_one_gives_more(self):
        self.assertGreaterEqual(new_paid_until(0, 0, 1001, 1000, 1000),
                                new_paid_until(0, 0, 1000, 1000, 1000))


class ShareBoundsTest(unittest.TestCase):
    def test_share_not_above_paid_for_period(self):
        # uptime не больше оплаченного периода -> доля не больше суммы счёта
        for price in (1, 7, 59, 1000, 3599, 123457, 10**9):
            for minutes in (1, 3, 7, 60, 61, 1440):
                amount = amount_zat(price, minutes)
                for up in (0, 1, 10, minutes * 60 - 1, minutes * 60):
                    self.assertLessEqual(share_zat(up, price), amount, (price, minutes, up))

    def test_full_uptime_share_equals_floor_of_price(self):
        for price in (1, 7, 1000, 123457):
            for minutes in (60, 120, 1440):
                self.assertEqual(share_zat(minutes * 60, price), price * minutes // 60)

    def test_split_uptime_never_exceeds_whole(self):
        price = 1000
        for a in range(0, 40):
            for b in range(0, 40):
                self.assertLessEqual(share_zat(a, price) + share_zat(b, price),
                                     share_zat(a + b, price))

    def test_share_monotonic(self):
        prev = 0
        for up in range(0, 3700, 10):
            cur = share_zat(up, 1000)
            self.assertGreaterEqual(cur, prev)
            prev = cur

    def test_uptime_through_checks_bounded_by_period(self):
        # 6 проверок в минуту: за N минут не более N*6 успешных -> доля <= счёта
        price, minutes = 1000, 7
        up = uptime_seconds(minutes * 6)
        self.assertEqual(up, minutes * 60)
        self.assertLessEqual(share_zat(up, price), amount_zat(price, minutes))
        self.assertEqual(share_zat(uptime_seconds(1), price), 2)


class NoFloatTest(unittest.TestCase):
    def test_source_has_no_float_ops(self):
        tree = ast.parse(Path(shares.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            self.assertNotIsInstance(node, ast.Div)
            if isinstance(node, ast.Constant):
                self.assertNotIsInstance(node.value, float)
            if isinstance(node, ast.Name):
                self.assertNotIn(node.id, ("float", "round"))
            if isinstance(node, ast.Attribute):
                self.assertNotEqual(node.attr, "ceil")


class JobCostTest(unittest.TestCase):
    def test_exact_values(self):
        self.assertEqual(shares.job_cost_zat(2, 100, 3600), 200)
        self.assertEqual(shares.job_cost_zat(8, 3600, 1000), 8000)
        self.assertEqual(shares.job_cost_zat(1, 1, 3600), 1)

    def test_rounds_up(self):
        self.assertEqual(shares.job_cost_zat(1, 1, 1), 1)      # 1/3600 -> 1
        self.assertEqual(shares.job_cost_zat(1, 1, 3601), 2)   # 1.0003 -> 2
        self.assertEqual(shares.job_cost_zat(3, 1200, 1), 1)   # ровно 1
        self.assertEqual(shares.job_cost_zat(3, 1201, 1), 2)

    def test_zero_and_negative_rejected(self):
        for args in [(0, 1, 1), (1, 0, 1), (1, 1, 0), (-1, 1, 1), (1, -1, 1), (1, 1, -1)]:
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    shares.job_cost_zat(*args)

    def test_bad_types_rejected(self):
        for bad in BAD_INTS:
            with self.subTest(bad=bad):
                for args in [(bad, 1, 1), (1, bad, 1), (1, 1, bad)]:
                    with self.assertRaises(TypeError):
                        shares.job_cost_zat(*args)

    def test_ceiling(self):
        self.assertEqual(shares.job_cost_zat(1, 3600, shares.MAX_ZAT), shares.MAX_ZAT)
        with self.assertRaises(ValueError):
            shares.job_cost_zat(1, 3600, shares.MAX_ZAT + 1)
        with self.assertRaises(ValueError):
            shares.job_cost_zat(2 ** 62, 2 ** 62, 2 ** 62)


if __name__ == "__main__":
    unittest.main()


class ReviewFixesTest(unittest.TestCase):
    def test_zero_amount_rejected(self):
        with self.assertRaises(ValueError):
            shares.new_paid_until(5000, 0, 0, 0, 1000)

    def test_huge_values_rejected(self):
        with self.assertRaises(ValueError):
            shares.amount_zat(10 ** 6000, 1)
        with self.assertRaises(ValueError):
            shares.amount_zat(1, 2 ** 63)

    def test_bad_uptime_rejected_in_any_state(self):
        with self.assertRaises(ValueError):
            shares.select_machines([("a", "failed", -5)])
        with self.assertRaises(TypeError):
            shares.select_machines([("a", "failed", 1.5)])

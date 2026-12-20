"""Чистые функции расчёта денег и долей (T002). Только целые числа."""

CHECK_INTERVAL_SECONDS = 10
RENEWABLE_STATES = frozenset({"ready", "running", "stopped"})
MAX_ZAT = 2_100_000_000_000_000  # весь выпуск ZEC; тот же потолок сумм стоит в схеме базы
MAX_INT = 2 ** 63 - 1  # int64 SQLite: большее число в базу не запишется


def _int(name, value, minimum=0):
    if type(value) is not int:
        raise TypeError("%s: нужно целое число, получено %s" % (name, type(value).__name__))
    if not minimum <= value <= MAX_INT:
        raise ValueError("%s: должно быть от %d до 2**63-1" % (name, minimum))
    return value


def _fits(name, value, maximum):
    # Отказ здесь, а не OverflowError при записи в базу посреди зачёта платежа.
    if value > maximum:
        raise ValueError("%s: результат больше допустимого" % name)
    return value


def amount_zat(price_zat_hour, minutes):
    """К оплате в затоши: price * minutes / 60, округление вверх."""
    price = _int("price_zat_hour", price_zat_hour, 1)
    mins = _int("minutes", minutes, 1)
    return _fits("amount_zat", (price * mins + 59) // 60, MAX_ZAT)


def new_paid_until(now, paid_until, received_zat, amount_zat, price_zat_hour):
    """Новый срок копии. При недоплате срок не меняется; время округляется вниз."""
    now = _int("now", now)
    paid_until = _int("paid_until", paid_until)
    received = _fits("received_zat", _int("received_zat", received_zat), MAX_ZAT)
    amount = _int("amount_zat", amount_zat, 1)  # нулевой счёт сдвигал бы срок без платежа
    price = _int("price_zat_hour", price_zat_hour, 1)
    if received < amount:
        return paid_until
    return _fits("paid_until", max(now, paid_until) + received * 3600 // price, MAX_INT)


def uptime_seconds(ok_checks):
    """Время доступности: число успешных проверок * интервал проверки."""
    return _int("ok_checks", ok_checks) * CHECK_INTERVAL_SECONDS


def share_zat(uptime_seconds, price_zat_hour):
    """Доля машины в затоши: uptime * price // 3600."""
    up = _int("uptime_seconds", uptime_seconds)
    price = _int("price_zat_hour", price_zat_hour, 1)
    return up * price // 3600


def job_cost_zat(power, seconds, price_zat_hour):
    """Стоимость разовой задачи в затоши: power * seconds * price / 3600, округление вверх."""
    pw = _int("power", power, 1)
    sec = _int("seconds", seconds, 1)
    price = _int("price_zat_hour", price_zat_hour, 1)
    return _fits("cost_zat", (pw * sec * price + 3599) // 3600, MAX_ZAT)


def select_machines(machines):
    """Машины для счёта.

    machines: перечень (machine_id, replica_state, prev_uptime_seconds или None).
    None означает первый счёт; для продления машины с нулевой доступностью исключаются.
    """
    result = []
    for machine_id, state, prev_uptime in machines:
        if prev_uptime is not None:
            _int("prev_uptime_seconds", prev_uptime)
        if state not in RENEWABLE_STATES or prev_uptime == 0:
            continue
        result.append(machine_id)
    return result

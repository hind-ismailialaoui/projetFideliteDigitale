from collections import Counter
from datetime import datetime, timedelta, timezone

import loyalty


SHOP_TIMEZONE = loyalty.SHOP_TIMEZONE
DAY = timedelta(days=1)
DAY_RANGES = (90, 30, 7)


def period_bounds(selected, period):
    if period == "month":
        first = selected.replace(day=1)
        end = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    else:
        first = selected - timedelta(days=selected.weekday())
        end = first + timedelta(days=7)
    return first, end


def day_start_utc(day):
    return datetime.combine(day, datetime.min.time(), SHOP_TIMEZONE).astimezone(timezone.utc).isoformat(timespec="seconds")


def local_time(timestamp):
    return datetime.fromisoformat(timestamp).astimezone(SHOP_TIMEZONE)


def summarize(stamps, records):
    members = {stamp["user_id"] for stamp in stamps}
    returning = {stamp["user_id"] for stamp in stamps if stamp["day"] > stamp["first_day"]}
    return len(members), len(returning), len(stamps), len(records)


def summarize_offers(path, merchant_id, today, stamps, records):
    offers = loyalty.offer_balances(path, merchant_id, today.isoformat())
    totals = Counter(stamp["program_code"] for stamp in stamps)
    customers = Counter(code for code, _user in {(stamp["program_code"], stamp["user_id"]) for stamp in stamps})
    claims = Counter(record["program_code"] for record in records)
    for offer in offers:
        code = offer["code"]
        offer.update(stamps=totals[code], stamped_customers=customers[code], claims=claims[code])
        if offer["shop_members"]:
            offer["share"] = round(100 * offer["holders"] / offer["shop_members"], 1)
        if offer["last_visit"]:
            offer["last_visit_label"] = local_time(offer["last_visit"]).strftime("%d %b %Y, %H:%M")
    return offers


def report(path, merchant_id, selected, period, today, *, days=None):
    if days:
        duration = timedelta(days=days)
        end = min(selected, today) + DAY
        first = end - duration
        previous_first, previous_end = first - duration, first
    else:
        first, end = period_bounds(selected, period)
        previous_first, previous_end = period_bounds(first - DAY, period)
        if first <= today < end:
            end = today + DAY
            previous_end = min(previous_end, previous_first + (end - first))

    start_utc, end_utc = day_start_utc(previous_first), day_start_utc(end)
    stamps = loyalty.stamp_activity(path, merchant_id, start_utc, end_utc)
    for stamp in stamps:
        local = local_time(stamp["stamped_at"])
        stamp.update(day=local.date(), first_day=local_time(stamp["first_stamp"]).date(),
                     display_time=local.strftime("%d %b %Y, %H:%M"))
    records = loyalty.rewards_given(path, merchant_id, start_utc, end_utc)
    for record in records:
        local = local_time(record["recorded_at"])
        record.update(day=local.date(), display_time=local.strftime("%d %b %Y, %H:%M"))
    current_stamps = [stamp for stamp in stamps if first <= stamp["day"] < end]
    current_records = [record for record in records if first <= record["day"] < end]
    previous_stamps = [stamp for stamp in stamps if previous_first <= stamp["day"] < previous_end]
    previous_records = [record for record in records if previous_first <= record["day"] < previous_end]

    labels = ("Active customers", "Returning customers", "Stamps recorded", "Rewards claimed")
    current = summarize(current_stamps, current_records)
    previous = summarize(previous_stamps, previous_records)
    metrics = [{"label": label, "value": count, "difference": count - earlier}
               for label, count, earlier in zip(labels, current, previous)]
    daily = Counter(stamp["day"] for stamp in current_stamps)
    step = {7: 1, 30: 7, 90: 14}[days] if days else (1 if period == "week" else 7)
    activity_label = {1: "Daily totals", 7: "Weekly totals", 14: "14-day totals"}[step]
    bars = []
    for offset in range(0, (end - first).days, step):
        begin = first + timedelta(days=offset)
        last = min(end, begin + timedelta(days=step)) - DAY
        label = begin.strftime("%a" if step == 1 else "%d %b")
        values = sum(daily[begin + timedelta(days=index)] for index in range((last - begin).days + 1))
        date_label = begin.strftime("%d %b") if begin == last else f"{begin:%d %b} – {last:%d %b}"
        bars.append({"label": label, "date": date_label, "count": values})
    counts = Counter(record["reward"] or "Loyalty reward" for record in current_records)
    return dict(
        first=first, last=end - DAY, previous_first=previous_first, previous_last=previous_end - DAY,
        metrics=metrics, has_comparison=bool(previous_stamps or previous_records),
        bars=bars, activity_label=activity_label, chart_max=max(1, max((bar["count"] for bar in bars), default=0)),
        records=current_records, counts=counts.most_common(),
        stamps=current_stamps[:50], stamp_total=len(current_stamps),
        offers=summarize_offers(path, merchant_id, today, current_stamps, current_records),
    )

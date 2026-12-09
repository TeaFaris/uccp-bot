"""Отчёт о проделанной работе за месяц.

Собирает полный отчёт из базы бота: сводка, разрезы по брендам, точкам,
категориям и исполнителям, эффективность мастеров, список просроченных
и незакрытых заявок, обращения в УЦЦП. Результат — текст на экран,
текстовый файл и Excel.

Запуск на сервере:
    cd /opt/uccp-bot
    .venv/bin/python scripts/report_month.py 2026-11

Можно указать чужую базу:
    .venv/bin/python scripts/report_month.py 2026-11 --db /путь/к/uccp.db
"""
from __future__ import annotations

import argparse
import asyncio
import calendar
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Отчёт УЦЦП за месяц")
    parser.add_argument(
        "month", nargs="?", default="",
        help="месяц в виде ГГГГ-ММ, например 2026-11 (по умолчанию — прошлый)",
    )
    parser.add_argument("--db", default="", help="путь к файлу базы uccp.db")
    parser.add_argument("--out", default="", help="папка для файлов отчёта")
    return parser.parse_args()


args = parse_args()
if args.db:
    os.environ["DB_URL"] = "sqlite+aiosqlite:///" + os.path.abspath(args.db)
os.environ.setdefault("BOT_TOKEN", "report:only")

from sqlalchemy import select  # noqa: E402

from uccp_bot.db.base import SessionMaker  # noqa: E402
from uccp_bot.db.models import (  # noqa: E402
    CostStatus, OrgStatus, Request, Status, User,
)
from uccp_bot.services import excel, reports  # noqa: E402
from uccp_bot.utils import MONTHS_RU, fmt_dt, fmt_money, now_local  # noqa: E402

LINE = "─" * 64


def target_month(raw: str) -> tuple[int, int]:
    if raw:
        year, month = raw.split("-")
        return int(year), int(month)
    today = now_local().date().replace(day=1) - dt.timedelta(days=1)
    return today.year, today.month


def block(title: str, store, money: bool = True) -> list[str]:
    if not store:
        return []
    lines = ["", title]
    for name, (count, cost) in sorted(store.items(), key=lambda kv: (-kv[1][0], kv[0])):
        suffix = f" · {fmt_money(cost)}" if money and cost else ""
        lines.append(f"   {name}: {count}{suffix}")
    return lines


async def main() -> None:
    year, month = target_month(args.month)
    label = f"{MONTHS_RU[month - 1]} {year}"
    last_day = calendar.monthrange(year, month)[1]
    filters = reports.ReportFilters(
        date_from=dt.date(year, month, 1),
        date_to=dt.date(year, month, last_day),
        period_title=f"за {label}",
    )

    async with SessionMaker() as session:
        data = await reports.build_report(session, filters)
        org = await reports.build_org_report(session, filters)
        rows = await reports.fetch_requests(session, filters)
        org_rows = await reports.fetch_org_requests(session, filters)
        people = len((await session.scalars(select(User))).all())

    out: list[str] = [
        LINE,
        f"ОТЧЁТ О ПРОДЕЛАННОЙ РАБОТЕ — {label.upper()}",
        f"Hotdogger · Moose Café · общие объекты",
        f"Сформирован: {now_local().strftime('%d.%m.%Y %H:%M')}",
        LINE,
        "",
        "ТЕХНИЧЕСКИЕ И РЕМОНТНЫЕ ЗАЯВКИ",
        f"   Поступило за месяц: {data.total}",
        f"   Выполнено и закрыто: {data.closed}",
        f"   В работе на конец периода: {data.in_work}",
        f"   Ожидают назначения исполнителя: {data.awaiting}",
        f"   Просрочено: {data.overdue}",
        f"   Отменено и отклонено: {data.cancelled}",
        "",
        f"   Расходы за месяц: {fmt_money(data.total_cost)}",
        f"   Средняя стоимость заявки: {fmt_money(data.avg_cost)}",
    ]
    if data.fixed_payment:
        out.append(
            f"   По фиксированной оплате мастера: {data.fixed_payment} "
            "(в сумму расходов не входят)"
        )

    out += block("   ПО БРЕНДАМ", data.by_brand)
    out += block("   ПО ТОРГОВЫМ ТОЧКАМ", data.by_outlet)
    out += block("   ПО КАТЕГОРИЯМ", data.by_category)

    real = {k: v for k, v in data.executors.items() if k != "не назначен"}
    if real:
        out += ["", "   ЭФФЕКТИВНОСТЬ ИСПОЛНИТЕЛЕЙ"]
        for stat in sorted(real.values(), key=lambda s: -s.total):
            parts = [f"заявок {stat.total}", f"закрыто {stat.closed}"]
            if stat.on_time + stat.overdue:
                parts.append(f"в срок {stat.on_time_share}%")
            if stat.overdue:
                parts.append(f"просрочено {stat.overdue}")
            if stat.avg_hours:
                parts.append(f"среднее время {stat.avg_hours:.1f} ч")
            if stat.cost:
                parts.append(fmt_money(stat.cost))
            out.append(f"   {stat.name}: " + ", ".join(parts))

    overdue_rows = [r for r in rows if r.is_overdue and r.status in Status.OPEN]
    if overdue_rows:
        out += ["", f"   ПРОСРОЧЕННЫЕ И НЕЗАКРЫТЫЕ ({len(overdue_rows)})"]
        for r in overdue_rows:
            out.append(
                f"   {r.number} · {r.outlet.name if r.outlet else '—'} · "
                f"{r.category.name if r.category else '—'}\n"
                f"      срок {fmt_dt(r.due_at)} · {Status.title(r.status)} · "
                f"{r.executor.full_name if r.executor else 'без исполнителя'}"
            )

    pending_cost = [r for r in rows if r.cost_status == CostStatus.PENDING]
    if pending_cost:
        out += ["", f"   СТОИМОСТЬ ЖДЁТ СОГЛАСОВАНИЯ ({len(pending_cost)})"]
        for r in pending_cost:
            out.append(f"   {r.number} — {fmt_money(r.total_cost)}")

    out += [
        "",
        LINE,
        "ЗАЯВКИ В УЦЦП (обращения точек)",
        f"   Поступило: {org.total}",
        f"   Закрыто: {org.closed}",
        f"   В работе: {org.in_work}",
        f"   Ожидают уточнения от автора: {org.waiting_clarify}",
        f"   Просрочено: {org.overdue}",
        f"   Отменено и отклонено: {org.cancelled}",
    ]
    if org.total_cost:
        out.append(f"   Затраты: {fmt_money(org.total_cost)}")
    out += block("   ПО ТИПАМ ОБРАЩЕНИЙ", org.by_type, money=False)
    out += block("   ПО ОБЪЕКТАМ", org.by_object, money=False)

    out += [
        "",
        LINE,
        "СПРАВОЧНО",
        f"   Пользователей в системе: {people}",
        f"   Всего обращений обоих типов: {data.total + org.total}",
        f"   Общие расходы: {fmt_money(data.total_cost + org.total_cost)}",
        LINE,
    ]

    text = "\n".join(out)
    print(text)

    folder = args.out or os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "exports")
    os.makedirs(folder, exist_ok=True)
    stamp = f"{year}-{month:02d}"

    txt_path = os.path.join(folder, f"Отчёт_УЦЦП_{stamp}.txt")
    with open(txt_path, "w", encoding="utf-8") as fh:
        fh.write(text + "\n")

    xlsx_path = ""
    if rows or org_rows:
        xlsx_path = excel.export_combined(rows, org_rows)
        target = os.path.join(folder, f"Отчёт_УЦЦП_{stamp}.xlsx")
        os.replace(xlsx_path, target)
        xlsx_path = target

    print(f"\nФайлы отчёта:\n   {txt_path}")
    if xlsx_path:
        print(f"   {xlsx_path}")
    else:
        print("   Excel не создан — за месяц нет ни одной заявки")


if __name__ == "__main__":
    asyncio.run(main())

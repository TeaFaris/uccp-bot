"""Очистка заявок до указанной даты.

Правило (решение заказчика от 12.12.2026):
    все заявки, созданные ДО 1 декабря 2026 года, из бота убираются полностью —
    и закрытые, и открытые, и те, которые никто не брал. Отчётность и работа
    бота начинаются с 1 декабря 2026 года.

Что делает скрипт:
    1. снимает копию файла базы (её можно вернуть, если что-то пойдёт не так);
    2. выгружает удаляемые заявки в CSV — чтобы данные не исчезли совсем;
    3. удаляет заявки мастерам и обращения в УЦЦП вместе со всем, что к ним
       привязано: фото, комментарии, стоимости, история статусов;
    4. сжимает файл базы (VACUUM).

Пользователи, точки, бренды, категории, права и направления исполнителей
не затрагиваются — удаляются только заявки.

Сначала всегда показывает, что будет удалено, и ничего не трогает.
Удаление происходит только с флагом --apply.

Запуск на сервере:
    cd /opt/uccp-bot
    sudo systemctl stop uccp-bot
    .venv/bin/python scripts/cleanup_requests.py              # показать, что удалится
    .venv/bin/python scripts/cleanup_requests.py --apply      # удалить
    sudo systemctl start uccp-bot

Другая дата отсечения или другая база:
    .venv/bin/python scripts/cleanup_requests.py --before 2027-01-01 --db /путь/uccp.db
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import os
import shutil
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

DEFAULT_CUTOFF = "2026-12-01"

# Зависимые таблицы: (таблица, колонка с ссылкой на заявку)
REQUEST_CHILDREN = [
    ("attachments", "request_id"),
    ("comments", "request_id"),
    ("costs", "request_id"),
    ("request_status_history", "request_id"),
]
ORG_CHILDREN = [
    ("org_attachments", "request_id"),
    ("org_request_history", "request_id"),
]


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Удаление заявок, созданных до указанной даты",
    )
    p.add_argument(
        "--before", default=DEFAULT_CUTOFF,
        help=f"дата отсечения ГГГГ-ММ-ДД, удаляется всё строго раньше неё (по умолчанию {DEFAULT_CUTOFF})",
    )
    p.add_argument("--db", default="", help="путь к файлу базы uccp.db")
    p.add_argument("--out", default="", help="папка для архивных CSV и копии базы")
    p.add_argument(
        "--apply", action="store_true",
        help="выполнить удаление (без этого флага только показывает, что удалится)",
    )
    p.add_argument(
        "--reset-numbering", action="store_true",
        help="сбросить счётчики номеров, чтобы нумерация пошла с REQ-...-000001",
    )
    p.add_argument("--no-backup", action="store_true", help="не снимать копию базы")
    return p.parse_args()


def resolve_db(path: str) -> str:
    if path:
        return os.path.abspath(path)
    env = os.environ.get("DB_URL", "")
    if "sqlite" in env:
        raw = env.split("///", 1)[-1]
        return raw if os.path.isabs(raw) else os.path.join(ROOT, raw)
    return os.path.join(ROOT, "uccp.db")


def table_exists(con: sqlite3.Connection, name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def collect(con: sqlite3.Connection, table: str, cutoff: str) -> list[int]:
    if not table_exists(con, table):
        return []
    rows = con.execute(
        f"SELECT id FROM {table} WHERE created_at < ? ORDER BY id", (cutoff,)
    ).fetchall()
    return [r[0] for r in rows]


def dump_csv(con: sqlite3.Connection, table: str, ids: list[int], path: str) -> int:
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    cur = con.execute(f"SELECT * FROM {table} WHERE id IN ({marks}) ORDER BY id", ids)
    cols = [d[0] for d in cur.description]
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh, delimiter=";")
        writer.writerow(cols)
        for row in cur:
            writer.writerow(["" if v is None else v for v in row])
    return len(ids)


def status_breakdown(con: sqlite3.Connection, table: str, ids: list[int]) -> list[tuple]:
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    return con.execute(
        f"SELECT status, COUNT(*) FROM {table} WHERE id IN ({marks})"
        " GROUP BY status ORDER BY COUNT(*) DESC",
        ids,
    ).fetchall()


def delete_by_ids(con: sqlite3.Connection, table: str, column: str, ids: list[int]) -> int:
    if not ids or not table_exists(con, table):
        return 0
    removed = 0
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        marks = ",".join("?" * len(chunk))
        cur = con.execute(f"DELETE FROM {table} WHERE {column} IN ({marks})", chunk)
        removed += cur.rowcount
    return removed


def main() -> int:
    args = parse_args()
    try:
        cutoff_date = dt.date.fromisoformat(args.before)
    except ValueError:
        print(f"Непонятная дата: {args.before}. Нужен вид ГГГГ-ММ-ДД.")
        return 2
    cutoff = cutoff_date.isoformat() + " 00:00:00"

    db_path = resolve_db(args.db)
    if not os.path.exists(db_path):
        print(f"Файл базы не найден: {db_path}")
        return 2

    out_dir = os.path.abspath(args.out) if args.out else os.path.join(ROOT, "exports")
    os.makedirs(out_dir, exist_ok=True)

    con = sqlite3.connect(db_path)
    req_ids = collect(con, "requests", cutoff)
    org_ids = collect(con, "org_requests", cutoff)

    total_req = con.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
    total_org = (
        con.execute("SELECT COUNT(*) FROM org_requests").fetchone()[0]
        if table_exists(con, "org_requests") else 0
    )

    print(f"База:              {db_path}")
    print(f"Дата отсечения:    {cutoff_date.strftime('%d.%m.%Y')} (удаляется всё раньше неё)")
    print(f"Заявки мастерам:   {len(req_ids)} из {total_req} под удаление")
    for status, count in status_breakdown(con, "requests", req_ids):
        print(f"    {status:<22} {count}")
    print(f"Обращения в УЦЦП:  {len(org_ids)} из {total_org} под удаление")
    for status, count in status_breakdown(con, "org_requests", org_ids):
        print(f"    {status:<22} {count}")

    if not req_ids and not org_ids:
        print("\nУдалять нечего — заявок раньше даты отсечения нет.")
        con.close()
        return 0

    if not args.apply:
        print("\nЭто предварительный просмотр, ничего не удалено.")
        print("Чтобы удалить, запустите эту же команду с флагом --apply")
        con.close()
        return 0

    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")

    # 1. Копия базы — на случай, если удаление окажется ошибкой.
    if not args.no_backup:
        backup_path = os.path.join(out_dir, f"uccp_before_cleanup_{stamp}.db")
        con.close()
        shutil.copy2(db_path, backup_path)
        for suffix in ("-wal", "-shm"):
            extra = db_path + suffix
            if os.path.exists(extra):
                shutil.copy2(extra, backup_path + suffix)
        con = sqlite3.connect(db_path)
        print(f"\nКопия базы:        {backup_path}")

    # 2. Архив удаляемых заявок в CSV.
    if req_ids:
        path = os.path.join(out_dir, f"deleted_requests_{stamp}.csv")
        dump_csv(con, "requests", req_ids, path)
        print(f"Архив заявок:      {path}")
    if org_ids:
        path = os.path.join(out_dir, f"deleted_org_requests_{stamp}.csv")
        dump_csv(con, "org_requests", org_ids, path)
        print(f"Архив обращений:   {path}")

    # 3. Удаление: сначала зависимые записи, потом сами заявки.
    print()
    with con:
        for table, column in REQUEST_CHILDREN:
            n = delete_by_ids(con, table, column, req_ids)
            if n:
                print(f"Удалено из {table}: {n}")
        for table, column in ORG_CHILDREN:
            n = delete_by_ids(con, table, column, org_ids)
            if n:
                print(f"Удалено из {table}: {n}")
        n = delete_by_ids(con, "requests", "id", req_ids)
        print(f"Удалено заявок мастерам: {n}")
        if org_ids:
            n = delete_by_ids(con, "org_requests", "id", org_ids)
            print(f"Удалено обращений в УЦЦП: {n}")

        if args.reset_numbering and table_exists(con, "counters"):
            con.execute("UPDATE counters SET value = 0")
            print("Счётчики номеров сброшены: нумерация пойдёт с 000001")

    # 4. Сжатие файла.
    con.execute("VACUUM")
    left_req = con.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
    left_org = (
        con.execute("SELECT COUNT(*) FROM org_requests").fetchone()[0]
        if table_exists(con, "org_requests") else 0
    )
    con.close()

    print(f"\nОсталось в базе:   {left_req} заявок мастерам, {left_org} обращений в УЦЦП")
    print("Готово. Бот можно запускать.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

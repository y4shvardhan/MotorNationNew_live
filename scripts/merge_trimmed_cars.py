"""Merge motornation_cars_trimmed.json into data/cars.json and database/motornation.db.

- Deduplicates by normalized (Brand, Model).
- Preserves the exact existing data/cars.json schema.
- Backs up database/motornation.db before writing any changes.
- Inspects the SQLite `vehicles` table schema dynamically via PRAGMA table_info.
- Never prints JSON contents or database rows to stdout.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
TRIMMED_PATH = BASE_DIR / "motornation_cars_trimmed.json"
CARS_JSON_PATH = BASE_DIR / "data" / "cars.json"
DB_PATH = BASE_DIR / "database" / "motornation.db"
BACKUP_DIR = BASE_DIR / "database"


def slugify(value: str) -> str:
    text = (value or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-")


def normalize_key(brand: Any, model: Any) -> tuple[str, str]:
    b = re.sub(r"\s+", " ", str(brand or "").strip().lower())
    m = re.sub(r"\s+", " ", str(model or "").strip().lower())
    return (b, m)


def parse_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    cleaned = re.sub(r"[^0-9.\-]", "", text)
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_int(value: Any) -> int | None:
    num = parse_number(value)
    if num is None:
        return None
    return int(round(num))


def split_points(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    text = str(value or "").strip()
    if not text:
        return []
    # Split on newlines/semicolons if present; otherwise split sentences cleanly.
    if "\n" in text:
        parts = [p.strip(" •-\t") for p in text.splitlines()]
    elif ";" in text:
        parts = [p.strip() for p in text.split(";")]
    elif ", " in text and len(text) > 80:
        parts = [p.strip().rstrip(".") for p in text.split(", ")]
    else:
        parts = [text]
    return [p for p in parts if p]


def format_fuel_type(value: Any) -> str:
    raw = str(value or "").strip()
    low = raw.lower()
    mapping = {
        "gas": "Gasoline",
        "gasoline": "Gasoline",
        "ev": "Electric",
        "electric": "Electric",
        "hybrid": "Hybrid",
        "phev": "Plug-in Hybrid",
        "plug-in hybrid": "Plug-in Hybrid",
        "diesel": "Diesel",
        "hydrogen": "Hydrogen",
    }
    return mapping.get(low, raw.title() if raw else "")


def format_body_type(category: Any) -> str:
    raw = str(category or "").strip()
    mapping = {
        "car": "Car",
        "suv": "SUV",
        "truck": "Truck",
        "van": "Van",
    }
    return mapping.get(raw.lower(), raw)


def build_cars_json_record(trimmed: dict[str, Any], existing: dict[str, Any] | None) -> dict[str, Any]:
    brand = str(trimmed.get("Brand") or (existing or {}).get("make") or "").strip()
    model = str(trimmed.get("Model") or (existing or {}).get("model") or "").strip()
    car_id = str(trimmed.get("id") or "").strip() or (existing or {}).get("id") or slugify(f"{brand} {model}")

    year = parse_int(trimmed.get("Latest Year") or trimmed.get("Latest New Year"))
    if year is None and existing:
        year = parse_int(existing.get("year"))

    price = parse_int(trimmed.get("Starting MSRP ($)"))
    if price is None and existing:
        price = parse_int(existing.get("price"))

    mpg_combined = str(trimmed.get("EPA MPG Combined") or "").strip()
    mpge_combined = str(trimmed.get("EPA MPGe Combined") or "").strip()
    ev_range_val = str(trimmed.get("EV Range (Miles)") or "").strip()

    mpg = (existing or {}).get("mpg")
    if mpg_combined:
        mpg = f"{mpg_combined} MPG"
    elif mpge_combined:
        mpg = f"{mpge_combined} MPGe"

    range_str = (existing or {}).get("range")
    if ev_range_val:
        range_str = f"{ev_range_val} miles"

    pros = split_points(trimmed.get("Highs")) or (existing or {}).get("pros") or []
    cons = split_points(trimmed.get("Lows")) or (existing or {}).get("cons") or []

    description = str(trimmed.get("Summary") or "").strip() or (existing or {}).get("description") or ""
    final_word = str(trimmed.get("Verdict") or "").strip() or (existing or {}).get("finalWord") or ""

    base = dict(existing) if existing else {}
    return {
        "id": car_id,
        "make": brand,
        "model": model,
        "year": year,
        "bodyType": format_body_type(trimmed.get("Category")) or base.get("bodyType") or "",
        "fuelType": format_fuel_type(trimmed.get("Fuel Type")) or base.get("fuelType") or "",
        "price": price,
        "horsepower": base.get("horsepower"),
        "mpg": mpg or "",
        "image": base.get("image") or "",
        "description": description,
        "pros": pros,
        "cons": cons,
        "finalWord": final_word,
        "engine": base.get("engine") or "",
        "transmission": base.get("transmission") or "",
        "drivetrain": base.get("drivetrain") or "",
        "seating": base.get("seating"),
        "cargo": base.get("cargo") or "",
        "range": range_str or "",
    }


def first_matching_col(cols: set[str], candidates: list[str]) -> str | None:
    for col in candidates:
        if col in cols:
            return col
    lower_map = {c.lower(): c for c in cols}
    for col in candidates:
        if col.lower() in lower_map:
            return lower_map[col.lower()]
    return None


def sync_sqlite(trimmed_records: list[dict[str, Any]], dry_run: bool, skip_backup: bool) -> dict[str, Any]:
    if not DB_PATH.exists():
        raise FileNotFoundError(f"Database file not found: {DB_PATH}")

    backup_path: Path | None = None
    if not dry_run and not skip_backup:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = BACKUP_DIR / f"motornation_backup_{stamp}.db"
        shutil.copy2(DB_PATH, backup_path)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        cur.execute("PRAGMA table_info('vehicles')")
        col_rows = cur.fetchall()
        if not col_rows:
            raise RuntimeError("Table 'vehicles' was not found in database.")

        columns = [r["name"] for r in col_rows]
        col_set = set(columns)

        c_make = first_matching_col(col_set, ["Make", "make", "Brand"])
        c_model = first_matching_col(col_set, ["Model / Model Group", "Model", "model"])
        c_year = first_matching_col(col_set, ["Year", "year"])
        c_body = first_matching_col(col_set, ["Body Type", "BodyType", "body_type"])
        c_fuel = first_matching_col(col_set, ["Fuel Type", "FuelType", "fuel_type"])
        c_msrp = first_matching_col(col_set, ["MSRP", "Price", "price_msrp", "msrp"])
        c_mpg = first_matching_col(col_set, ["MPG", "mpg"])
        c_mpg_city = first_matching_col(col_set, ["MPG City", "mpg_city"])
        c_mpg_hwy = first_matching_col(col_set, ["MPG Highway", "mpg_highway"])
        c_ev_range = first_matching_col(col_set, ["EV range", "EV Range", "ev_range"])
        c_rating = first_matching_col(col_set, ["C&D Rating", "Rating", "rating"])
        c_pros = first_matching_col(col_set, ["Pros (Highs)", "Pros", "pros"])
        c_cons = first_matching_col(col_set, ["Cons (Lows)", "Cons", "cons"])
        c_desc = first_matching_col(col_set, ["Description", "description"])
        c_final = first_matching_col(col_set, ["Final Word", "final_word"])
        c_verdict = first_matching_col(col_set, ["Review Summary / Verdict", "Verdict", "verdict"])
        c_review_url = first_matching_col(col_set, ["Review URL", "review_url"])
        c_source = first_matching_col(col_set, ["C&D source", "C&D Source", "source_url"])
        c_id = first_matching_col(col_set, ["vehicle_id", "id"])

        if not c_make or not c_model:
            raise RuntimeError("Could not find Make/Model columns in 'vehicles' table.")

        cur.execute(f'SELECT rowid, * FROM "vehicles"')
        existing_rows = cur.fetchall()
        existing_by_key: dict[tuple[str, str], list[int]] = {}
        for row in existing_rows:
            key = normalize_key(row[c_make], row[c_model])
            if any(key):
                existing_by_key.setdefault(key, []).append(row["rowid"])

        updated = 0
        inserted = 0

        for rec in trimmed_records:
            brand = str(rec.get("Brand") or "").strip()
            model = str(rec.get("Model") or "").strip()
            key = normalize_key(brand, model)
            if not any(key):
                continue

            updates: dict[str, Any] = {}
            if c_make:
                updates[c_make] = brand
            if c_model:
                updates[c_model] = model
            if c_year and parse_int(rec.get("Latest Year") or rec.get("Latest New Year")) is not None:
                updates[c_year] = parse_int(rec.get("Latest Year") or rec.get("Latest New Year"))
            if c_body and rec.get("Category"):
                updates[c_body] = format_body_type(rec.get("Category"))
            if c_fuel and rec.get("Fuel Type"):
                updates[c_fuel] = format_fuel_type(rec.get("Fuel Type"))
            if c_msrp and parse_int(rec.get("Starting MSRP ($)")) is not None:
                updates[c_msrp] = parse_int(rec.get("Starting MSRP ($)"))
            if c_mpg:
                mpg_val = str(rec.get("EPA MPG Combined") or rec.get("EPA MPGe Combined") or "").strip()
                if mpg_val:
                    updates[c_mpg] = mpg_val
            if c_mpg_city and str(rec.get("EPA MPG City") or "").strip():
                updates[c_mpg_city] = str(rec.get("EPA MPG City")).strip()
            if c_mpg_hwy and str(rec.get("EPA MPG Highway") or "").strip():
                updates[c_mpg_hwy] = str(rec.get("EPA MPG Highway")).strip()
            if c_ev_range and str(rec.get("EV Range (Miles)") or "").strip():
                updates[c_ev_range] = str(rec.get("EV Range (Miles)")).strip()
            if c_rating and parse_number(rec.get("C/D Rating (/10)")) is not None:
                updates[c_rating] = parse_number(rec.get("C/D Rating (/10)"))
            if c_pros and str(rec.get("Highs") or "").strip():
                updates[c_pros] = str(rec.get("Highs")).strip()
            if c_cons and str(rec.get("Lows") or "").strip():
                updates[c_cons] = str(rec.get("Lows")).strip()
            if c_desc and str(rec.get("Summary") or "").strip():
                updates[c_desc] = str(rec.get("Summary")).strip()
            if c_final and str(rec.get("Verdict") or "").strip():
                updates[c_final] = str(rec.get("Verdict")).strip()
            if c_verdict and str(rec.get("Verdict") or "").strip():
                updates[c_verdict] = str(rec.get("Verdict")).strip()
            if c_review_url and str(rec.get("Review URL") or "").strip():
                updates[c_review_url] = str(rec.get("Review URL")).strip()
            if c_source and str(rec.get("Car and Driver URL") or "").strip():
                updates[c_source] = str(rec.get("Car and Driver URL")).strip()

            if key in existing_by_key:
                for rid in existing_by_key[key]:
                    if not dry_run and updates:
                        set_clause = ", ".join(f'"{col}" = ?' for col in updates.keys())
                        cur.execute(
                            f'UPDATE "vehicles" SET {set_clause} WHERE rowid = ?',
                            [*updates.values(), rid],
                        )
                    updated += 1
            else:
                if c_id and rec.get("id"):
                    # Keep numeric IDs intact if column appears integer-typed.
                    col_type = next((r["type"].upper() for r in col_rows if r["name"] == c_id), "")
                    if "INT" not in col_type:
                        updates[c_id] = str(rec.get("id")).strip()
                if not dry_run and updates:
                    col_list = ", ".join(f'"{col}"' for col in updates.keys())
                    placeholders = ", ".join("?" for _ in updates)
                    cur.execute(
                        f'INSERT INTO "vehicles" ({col_list}) VALUES ({placeholders})',
                        list(updates.values()),
                    )
                inserted += 1

        if not dry_run:
            conn.commit()

        cur.execute('SELECT COUNT(*) FROM "vehicles"')
        total_after = cur.fetchone()[0]

        return {
            "existing_rows": len(existing_rows),
            "updated_rows": updated,
            "inserted_rows": inserted,
            "total_rows_after": total_after,
            "backup_path": str(backup_path) if backup_path else None,
        }
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Merge trimmed car data into cars.json and SQLite DB.")
    parser.add_argument("--dry-run", action="store_true", help="Compute counts without modifying files.")
    parser.add_argument("--skip-backup", action="store_true", help="Skip creating a new timestamped DB backup.")
    args = parser.parse_args()

    if not TRIMMED_PATH.exists():
        raise FileNotFoundError(f"Source file not found: {TRIMMED_PATH}")

    trimmed_raw = json.loads(TRIMMED_PATH.read_text(encoding="utf-8"))
    if not isinstance(trimmed_raw, list):
        raise ValueError("Expected motornation_cars_trimmed.json to contain a JSON array.")

    # Deduplicate source records by normalized (Brand, Model), keeping first occurrence.
    deduped_trimmed: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    duplicates_dropped = 0
    for item in trimmed_raw:
        if not isinstance(item, dict):
            continue
        key = normalize_key(item.get("Brand"), item.get("Model"))
        if not any(key):
            continue
        if key in seen_keys:
            duplicates_dropped += 1
            continue
        seen_keys.add(key)
        deduped_trimmed.append(item)

    existing_cars: list[dict[str, Any]] = []
    if CARS_JSON_PATH.exists():
        loaded = json.loads(CARS_JSON_PATH.read_text(encoding="utf-8"))
        if isinstance(loaded, list):
            existing_cars = loaded

    existing_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for car in existing_cars:
        if not isinstance(car, dict):
            continue
        key = normalize_key(car.get("make") or car.get("Brand"), car.get("model") or car.get("Model"))
        if any(key):
            existing_by_key[key] = car

    merged_cars: list[dict[str, Any]] = []
    merged_keys: set[tuple[str, str]] = set()
    for rec in deduped_trimmed:
        key = normalize_key(rec.get("Brand"), rec.get("Model"))
        merged_cars.append(build_cars_json_record(rec, existing_by_key.get(key)))
        merged_keys.add(key)

    # Retain any existing cars not present in the trimmed file so nothing is lost silently.
    retained_existing = 0
    for key, car in existing_by_key.items():
        if key not in merged_keys:
            merged_cars.append(car)
            retained_existing += 1

    if not args.dry_run:
        CARS_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
        CARS_JSON_PATH.write_text(
            json.dumps(merged_cars, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    db_stats = sync_sqlite(deduped_trimmed, dry_run=args.dry_run, skip_backup=args.skip_backup)

    print("=== MotorNation Merge Summary ===")
    print(f"Dry run:              {args.dry_run}")
    print(f"Source records:       {len(trimmed_raw)}")
    print(f"Duplicates skipped:   {duplicates_dropped}")
    print(f"Unique trimmed cars:  {len(deduped_trimmed)}")
    print(f"Existing cars.json:   {len(existing_cars)}")
    print(f"Retained unmatched:   {retained_existing}")
    print(f"Final cars.json:      {len(merged_cars)}")
    print(f"DB existing rows:     {db_stats['existing_rows']}")
    print(f"DB updated rows:      {db_stats['updated_rows']}")
    print(f"DB inserted rows:     {db_stats['inserted_rows']}")
    print(f"DB total rows after:  {db_stats['total_rows_after']}")
    if db_stats["backup_path"]:
        print(f"DB backup created:    {db_stats['backup_path']}")


if __name__ == "__main__":
    main()

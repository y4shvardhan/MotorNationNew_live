"""Replace car data in data/cars.json and database/motornation.db using exact existing schemas,
sync full review fields from data/motornation_reviews_details.json into SQLite, and emit
per-car lazy-load JSON files into static/data/details/<id>.json.

- Never prints JSON contents or database rows to stdout.
- Preserves admin_users and password_reset_tokens tables untouched.
- Creates a timestamped SQLite backup before modifying database/motornation.db.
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
DETAILS_PATH = BASE_DIR / "data" / "motornation_reviews_details.json"
CARS_JSON_PATH = BASE_DIR / "data" / "cars.json"
STATIC_DETAILS_DIR = BASE_DIR / "static" / "data" / "details"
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


def stringify_news(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        chunks: list[str] = []
        for item in value:
            if isinstance(item, dict):
                title = str(item.get("title") or item.get("headline") or "").strip()
                url = str(item.get("url") or item.get("link") or "").strip()
                summary = str(item.get("summary") or item.get("snippet") or item.get("date") or "").strip()
                line = " — ".join(part for part in [title, summary] if part)
                if url:
                    line = f"{line} ({url})" if line else url
                if line:
                    chunks.append(line)
            else:
                text = str(item).strip()
                if text:
                    chunks.append(text)
        return "\n".join(chunks)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value).strip()


def first_news_headline(value: Any) -> str:
    if isinstance(value, list) and value:
        first = value[0]
        if isinstance(first, dict):
            return str(first.get("title") or first.get("headline") or "").strip()
        return str(first).strip()[:200]
    if isinstance(value, str) and value.strip():
        return value.strip().splitlines()[0][:200]
    return ""


def extract_spec_value(specs: Any, candidates: list[str]) -> str:
    if not isinstance(specs, dict):
        return ""
    lower_map = {str(k).strip().lower(): v for k, v in specs.items()}
    for cand in candidates:
        low = cand.lower()
        if low in lower_map and lower_map[low] not in (None, ""):
            return str(lower_map[low]).strip()
    for k_low, v in lower_map.items():
        if v in (None, ""):
            continue
        for cand in candidates:
            if cand.lower() in k_low:
                return str(v).strip()
    return ""


def load_details_index(details_raw: Any) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]:
    by_id: dict[str, dict[str, Any]] = {}
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    items: list[tuple[str, Any]] = []
    if isinstance(details_raw, dict):
        items = list(details_raw.items())
    elif isinstance(details_raw, list):
        for entry in details_raw:
            if isinstance(entry, dict):
                items.append((str(entry.get("id") or ""), entry))

    for raw_k, entry in items:
        if not isinstance(entry, dict):
            continue
        cid = str(entry.get("id") or raw_k or "").strip()
        if cid:
            by_id[cid.lower()] = entry
        key = normalize_key(entry.get("Brand"), entry.get("Model"))
        if any(key):
            by_key[key] = entry
    return by_id, by_key


def build_cars_json_record(
    trimmed: dict[str, Any],
    existing: dict[str, Any] | None,
    detail: dict[str, Any] | None,
) -> dict[str, Any]:
    base = dict(existing) if existing else {}
    specs = detail.get("Specifications") if isinstance(detail, dict) else None

    brand = str(trimmed.get("Brand") or base.get("make") or "").strip()
    model = str(trimmed.get("Model") or base.get("model") or "").strip()
    car_id = str(trimmed.get("id") or "").strip() or base.get("id") or slugify(f"{brand} {model}")

    year = parse_int(trimmed.get("Latest Year") or trimmed.get("Latest New Year"))
    if year is None:
        year = parse_int(base.get("year"))

    price = parse_int(trimmed.get("Starting MSRP ($)"))
    if price is None:
        price = parse_int(base.get("price"))

    mpg_combined = str(trimmed.get("EPA MPG Combined") or "").strip()
    mpge_combined = str(trimmed.get("EPA MPGe Combined") or "").strip()
    ev_range_val = str(trimmed.get("EV Range (Miles)") or "").strip()

    mpg = base.get("mpg") or ""
    if mpg_combined:
        mpg = f"{mpg_combined} MPG"
    elif mpge_combined:
        mpg = f"{mpge_combined} MPGe"

    range_str = base.get("range") or ""
    if ev_range_val:
        range_str = f"{ev_range_val} miles"

    hp = base.get("horsepower")
    spec_hp = extract_spec_value(specs, ["Horsepower", "Power", "hp"])
    if hp is None and spec_hp:
        hp = parse_int(spec_hp)

    seating = base.get("seating")
    spec_seat = extract_spec_value(specs, ["Seating", "Seats", "Passenger Capacity"])
    if seating is None and spec_seat:
        seating = parse_int(spec_seat)

    return {
        "id": car_id,
        "make": brand,
        "model": model,
        "year": year,
        "bodyType": format_body_type(trimmed.get("Category")) or base.get("bodyType") or "",
        "fuelType": format_fuel_type(trimmed.get("Fuel Type")) or base.get("fuelType") or "",
        "price": price,
        "horsepower": hp,
        "mpg": mpg,
        "image": base.get("image") or "",
        "description": str(trimmed.get("Summary") or "").strip() or base.get("description") or "",
        "pros": split_points(trimmed.get("Highs")) or base.get("pros") or [],
        "cons": split_points(trimmed.get("Lows")) or base.get("cons") or [],
        "finalWord": str(trimmed.get("Verdict") or "").strip() or base.get("finalWord") or "",
        "engine": base.get("engine") or extract_spec_value(specs, ["Engine", "Powertrain"]),
        "transmission": base.get("transmission") or extract_spec_value(specs, ["Transmission"]),
        "drivetrain": base.get("drivetrain") or extract_spec_value(specs, ["Drivetrain", "Drive Type"]),
        "seating": seating,
        "cargo": base.get("cargo") or extract_spec_value(specs, ["Cargo", "Cargo Volume"]),
        "range": range_str,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Replace car catalog and sync full review details.")
    parser.add_argument("--dry-run", action="store_true", help="Compute counts without modifying files.")
    parser.add_argument("--skip-backup", action="store_true", help="Skip creating an extra timestamped backup.")
    args = parser.parse_args()

    if not TRIMMED_PATH.exists():
        raise FileNotFoundError(f"Missing {TRIMMED_PATH}")
    if not DETAILS_PATH.exists():
        raise FileNotFoundError(f"Missing {DETAILS_PATH}")
    if not DB_PATH.exists():
        raise FileNotFoundError(f"Missing {DB_PATH}")

    trimmed_raw = json.loads(TRIMMED_PATH.read_text(encoding="utf-8"))
    if not isinstance(trimmed_raw, list):
        raise ValueError("Expected motornation_cars_trimmed.json to be a JSON array.")

    details_raw = json.loads(DETAILS_PATH.read_text(encoding="utf-8"))
    details_by_id, details_by_key = load_details_index(details_raw)

    # Deduplicate trimmed source by id / (Brand, Model)
    deduped: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_keys: set[tuple[str, str]] = set()
    duplicates_skipped = 0
    for rec in trimmed_raw:
        if not isinstance(rec, dict):
            continue
        cid = str(rec.get("id") or "").strip().lower()
        key = normalize_key(rec.get("Brand"), rec.get("Model"))
        if not cid and not any(key):
            continue
        if (cid and cid in seen_ids) or (any(key) and key in seen_keys):
            duplicates_skipped += 1
            continue
        if cid:
            seen_ids.add(cid)
        if any(key):
            seen_keys.add(key)
        deduped.append(rec)

    # Read existing data/cars.json to preserve images/specs where matched
    existing_cars_by_id: dict[str, dict[str, Any]] = {}
    existing_cars_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    existing_cars_count = 0
    if CARS_JSON_PATH.exists():
        loaded = json.loads(CARS_JSON_PATH.read_text(encoding="utf-8"))
        if isinstance(loaded, list):
            existing_cars_count = len(loaded)
            for car in loaded:
                if not isinstance(car, dict):
                    continue
                ecid = str(car.get("id") or "").strip().lower()
                if ecid:
                    existing_cars_by_id[ecid] = car
                ekey = normalize_key(car.get("make") or car.get("Brand"), car.get("model") or car.get("Model"))
                if any(ekey):
                    existing_cars_by_key[ekey] = car

    # Back up current DB before reading/replacing
    backup_path: Path | None = None
    if not args.dry_run and not args.skip_backup:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = BACKUP_DIR / f"motornation_backup_{stamp}.db"
        shutil.copy2(DB_PATH, backup_path)

    # Open DB and snapshot existing vehicle media/spec columns so matched cars keep them
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        cur.execute('PRAGMA table_info("vehicles")')
        col_rows = cur.fetchall()
        columns = [r["name"] for r in col_rows]
        if not columns:
            raise RuntimeError("Table 'vehicles' has no columns or does not exist.")
        col_set = set(columns)

        cur.execute('SELECT * FROM "vehicles"')
        existing_db_rows = cur.fetchall()
        existing_db_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for row in existing_db_rows:
            rd = dict(row)
            key = normalize_key(rd.get("Make"), rd.get("Model / Model Group"))
            if any(key):
                prev = existing_db_by_key.get(key)
                # Prefer a row that already has an image URL or video if duplicates exist.
                if prev is None or (not prev.get("Image URL") and rd.get("Image URL")):
                    existing_db_by_key[key] = rd

        new_cars_json: list[dict[str, Any]] = []
        new_db_rows: list[dict[str, Any]] = []
        matched_details_count = 0
        details_files_written = 0
        preserved_db_media = 0

        if not args.dry_run:
            STATIC_DETAILS_DIR.mkdir(parents=True, exist_ok=True)

        for idx, rec in enumerate(deduped, start=1):
            brand = str(rec.get("Brand") or "").strip()
            model = str(rec.get("Model") or "").strip()
            car_id = str(rec.get("id") or "").strip() or slugify(f"{brand} {model}")
            key = normalize_key(brand, model)

            detail = details_by_id.get(car_id.lower()) or details_by_key.get(key)
            if detail:
                matched_details_count += 1

            existing_json = existing_cars_by_id.get(car_id.lower()) or existing_cars_by_key.get(key)
            new_cars_json.append(build_cars_json_record(rec, existing_json, detail))

            # Build DB row matching exact existing `vehicles` table columns
            existing_db = existing_db_by_key.get(key) or {}
            if existing_db:
                preserved_db_media += 1

            specs = detail.get("Specifications") if isinstance(detail, dict) else None
            full_review = str(detail.get("Full Review Text") or "").strip() if isinstance(detail, dict) else ""
            linked_news = detail.get("Linked News") if isinstance(detail, dict) else None
            brand_news = detail.get("Brand News") if isinstance(detail, dict) else None
            detail_review_url = str(detail.get("Review URL") or "").strip() if isinstance(detail, dict) else ""

            news_text = stringify_news(linked_news) or stringify_news(brand_news)
            news_head = first_news_headline(linked_news) or first_news_headline(brand_news)

            mpg_val = str(rec.get("EPA MPG Combined") or rec.get("EPA MPGe Combined") or "").strip()
            ev_range_val = str(rec.get("EV Range (Miles)") or "").strip()
            review_url = detail_review_url or str(rec.get("Review URL") or "").strip()
            cd_source = str(rec.get("Car and Driver URL") or "").strip()
            summary = str(rec.get("Summary") or "").strip()
            verdict = str(rec.get("Verdict") or "").strip()

            row_out: dict[str, Any] = {col: existing_db.get(col) for col in columns}
            updates: dict[str, Any] = {
                "vehicle_id": idx,
                "Year": parse_int(rec.get("Latest Year") or rec.get("Latest New Year")) or existing_db.get("Year"),
                "Make": brand,
                "Model / Model Group": model,
                "Body Type": format_body_type(rec.get("Category")) or existing_db.get("Body Type"),
                "Fuel Type": format_fuel_type(rec.get("Fuel Type")) or existing_db.get("Fuel Type"),
                "MSRP": parse_int(rec.get("Starting MSRP ($)")) or existing_db.get("MSRP"),
                "MPG": mpg_val or existing_db.get("MPG"),
                "EV range": ev_range_val or existing_db.get("EV range"),
                "C&D Rating": parse_number(rec.get("C/D Rating (/10)")) or existing_db.get("C&D Rating"),
                "Pros (Highs)": str(rec.get("Highs") or "").strip() or existing_db.get("Pros (Highs)"),
                "Cons (Lows)": str(rec.get("Lows") or "").strip() or existing_db.get("Cons (Lows)"),
                "Review Summary / Verdict": verdict or existing_db.get("Review Summary / Verdict"),
                "Description": summary or existing_db.get("Description"),
                "Review URL": review_url or existing_db.get("Review URL"),
                "C&D source": cd_source or existing_db.get("C&D source"),
                "road_test_review": full_review or existing_db.get("road_test_review"),
                "news_article": news_text or existing_db.get("news_article"),
                "news_headline": news_head or existing_db.get("news_headline"),
            }

            if specs:
                spec_hp = extract_spec_value(specs, ["Horsepower", "Power", "hp"])
                spec_tq = extract_spec_value(specs, ["Torque"])
                spec_eng = extract_spec_value(specs, ["Engine", "Powertrain"])
                spec_trans = extract_spec_value(specs, ["Transmission"])
                spec_drive = extract_spec_value(specs, ["Drivetrain", "Drive Type"])
                spec_seat = extract_spec_value(specs, ["Seating", "Seats", "Passenger Capacity"])
                spec_cargo = extract_spec_value(specs, ["Cargo", "Cargo Volume"])
                spec_tow = extract_spec_value(specs, ["Towing", "Tow Capacity"])
                if spec_hp and not row_out.get("Horsepower"):
                    updates["Horsepower"] = parse_int(spec_hp) or spec_hp
                if spec_tq and not row_out.get("Torque"):
                    updates["Torque"] = spec_tq
                if spec_eng and not row_out.get("Engine"):
                    updates["Engine"] = spec_eng
                if spec_trans and not row_out.get("Transmission"):
                    updates["Transmission"] = spec_trans
                if spec_drive and not row_out.get("Drivetrain"):
                    updates["Drivetrain"] = spec_drive
                if spec_seat and not row_out.get("Seating"):
                    updates["Seating"] = parse_int(spec_seat) or spec_seat
                if spec_cargo and not row_out.get("Cargo"):
                    updates["Cargo"] = spec_cargo
                if spec_tow and not row_out.get("Towing"):
                    updates["Towing"] = spec_tow

            for k, v in updates.items():
                if k in col_set:
                    row_out[k] = v
            new_db_rows.append(row_out)

            # Write lazy-loadable per-car detail file
            if detail and not args.dry_run:
                detail_file = STATIC_DETAILS_DIR / f"{car_id}.json"
                detail_file.write_text(
                    json.dumps(detail, ensure_ascii=False, separators=(",", ":")),
                    encoding="utf-8",
                )
                details_files_written += 1

        if not args.dry_run:
            # Replace data/cars.json
            CARS_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
            CARS_JSON_PATH.write_text(
                json.dumps(new_cars_json, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )

            # Replace SQLite `vehicles` rows atomically while keeping exact table schema
            quoted_cols = ", ".join(f'"{c}"' for c in columns)
            placeholders = ", ".join("?" for _ in columns)
            cur.execute('DELETE FROM "vehicles"')
            cur.executemany(
                f'INSERT INTO "vehicles" ({quoted_cols}) VALUES ({placeholders})',
                [[r[c] for c in columns] for r in new_db_rows],
            )
            conn.commit()

        cur.execute('SELECT COUNT(*) FROM "vehicles"')
        final_db_count = cur.fetchone()[0]
    finally:
        conn.close()

    print("=== MotorNation Full Replace & Details Sync Summary ===")
    print(f"Dry run:                   {args.dry_run}")
    print(f"Trimmed source records:    {len(trimmed_raw)}")
    print(f"Duplicates skipped:        {duplicates_skipped}")
    print(f"Details entries loaded:    {len(details_by_id)}")
    print(f"Matched details records:   {matched_details_count}")
    print(f"Existing cars.json count:  {existing_cars_count}")
    print(f"Final cars.json count:     {len(new_cars_json)}")
    print(f"Existing DB vehicle rows:  {len(existing_db_rows)}")
    print(f"Matched DB media/specs:    {preserved_db_media}")
    print(f"Final DB vehicle rows:     {final_db_count}")
    print(f"Static detail files built: {details_files_written}")
    if backup_path:
        print(f"DB backup created:         {backup_path}")


if __name__ == "__main__":
    main()

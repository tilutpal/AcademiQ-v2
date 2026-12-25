from pathlib import Path
import argparse
import copy
import hashlib
import json
import re
import os
import tempfile

DATA = Path(__file__).resolve().parents[2] / "data"
PROCESSED = DATA / "processed"

# Visually reviewed course codes and credits in physical column order.
CE4 = "CE206:4 CE207:4 CE208:4 CE209:4 CE210:4 CE214:2 CE215:2 CE216:2 CE217:2"
ME4 = "ME206:4 ME207:4 ME208:4 ME209:3 ME210:3 ME214:2 ME215:2 ME216:2 ME217:3"
CE6 = "CE306:3 CE307:4 CE308:4 CE309:4 CE315:2 CE316:2 CE317:2 CE331:4 CE332:4 CE334:4 CE381:3 CE382:3 CS382:3 EC382:3 EC389:3 EI381:3"
EE6 = "CE382:3 CS382:3 EC327:3 EC382:3 EC389:3 EE306:4 EE307:4 EE308:4 EE315:2 EE316:2 EE317:2 EE331:3 EE334:3 EE381:3 EE385:3 EI381:3 EI382:3"
EC6 = "CS382:3 EC307:4 EC308:4 EC309:4 EC310:4 EC314:2 EC315:2 EC316:2 EC333:3 EC337:3 EC382:3 EC389:3 EE385:3 EI381:3"
ME6 = "CS382:3 EC389:3 ME307:4 ME308:4 ME309:4 ME310:4 ME314:2 ME315:2 ME316:2 ME332:3 ME338:3 ME339:3 ME381:3 ME383:3 ME385:3 ME5138:3"

# These hashes identify the original PDF bytes, not their filenames.
REFERENCES = {
    "4th sem (9.17) (2312176)": (
        "f5a039f89517a1f626655ce89f4dccf2b519566ac688b97489ab3d36b8d7ea2b",
        {1: (49, CE4), 2: (57, CE4), 3: (42, CE4),
         17: (49, ME4), 18: (57, ME4), 19: (41, ME4)},
    ),
    "ALL BRANCH 6TH SEM": (
        "faf62548db93226795508db60184b19deb6d89103779ad1a58b0bb36dda86547",
        {1: (49, CE6), 3: (41, CE6), 4: (49, EE6),
         5: (57, EE6), 6: (52, EE6), 9: (57, EC6),
         13: (49, ME6), 15: (41, ME6)},
    ),
}

def require(condition, message):
    if not condition:
        raise ValueError(message)

def sha256(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()

def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))

def indexed_pages(document):
    pages = document["pages"]
    result = {page["page_number"]: page for page in pages}
    require(len(result) == len(pages), "Duplicate page numbers")
    return result

def build_mapping(layout, spaced):
    subjects = []
    for i, token in enumerate(layout.split()):
        code, credits = token.split(":")
        if spaced:
            code = code[:2] + " " + code[2:]
        subjects.append({
            "course_code": code,
            "credits": int(credits),
            "points_column": 2 + 2 * i,
            "grade_column": 3 + 2 * i,
        })
    end = 2 + 2 * len(subjects)
    return {
        "serial_column": 0,
        "registration_column": 1,
        "subjects": subjects,
        "gp_column": end,
        "sgpa_column": end + 1,
        "cgpa_column": end + 2,
    }

def prepare(stem, expected_hash, layouts):
    header_path = PROCESSED / "scan_headers" / stem / "headers.json"
    class_path = PROCESSED / "scan_classified" / stem / "classified_cells.json"
    headers = read_json(header_path)
    classified = read_json(class_path)

    pdfs = [p for p in DATA.rglob("*.pdf") if p.stem == stem]
    require(len(pdfs) == 1, f"{stem}: expected exactly one matching PDF")
    require(sha256(pdfs[0]) == expected_hash, f"{stem}: PDF hash mismatch")
    require(headers["source_sha256"] == classified["source_sha256"] == expected_hash,
            f"{stem}: source provenance mismatch")
    class_hash = sha256(class_path)
    require(headers["source_classification_sha256"] == class_hash,
            f"{stem}: stale header/classification relationship")
    require(headers["dpi"] == classified["dpi"], f"{stem}: DPI mismatch")
    hp, cp = indexed_pages(headers), indexed_pages(classified)
    require(set(hp) == set(cp) == set(layouts), f"{stem}: unexpected page coverage")

    # Match the existing pipeline's space convention for subject codes.
    samples = [
        s["course_code"]
        for page in hp.values()
        if page["status"] == "HEADER_LAYOUT_CANDIDATE"
        for s in page["column_mapping"]["subjects"]
    ]
    require(samples, f"{stem}: no accepted header mapping to inspect")
    require(all(re.fullmatch(r"[A-Z]{2} ?[0-9]{3,4}", x) for x in samples),
            f"{stem}: unexpected course-code format")
    spaced = " " in samples[0]
    require(all((" " in x) == spaced for x in samples),
            f"{stem}: inconsistent course-code spacing")
    sample_mapping = build_mapping(next(iter(layouts.values()))[1], spaced)
    for page in hp.values():
        if page["status"] == "HEADER_LAYOUT_CANDIDATE":
            old = page["column_mapping"]
            require(set(old) == set(sample_mapping), f"{stem}: mapping schema differs")
            require(all(set(s) == set(sample_mapping["subjects"][0]) for s in old["subjects"]),
                    f"{stem}: subject mapping schema differs")

    print(f"\n{stem}")
    for number, (rows, layout) in layouts.items():
        page, classification = hp[number], cp[number]
        mapping = build_mapping(layout, spaced)
        columns = mapping["cgpa_column"] + 1
        require(classification["status"] == "CLASSIFIED",
                f"Page {number}: classification not accepted")
        cells = classification["cells"]
        coords = {(c["row_index"], c["column_index"]) for c in cells}
        expected = {(r, c) for r in range(rows) for c in range(columns)}
        require(len(cells) == len(expected) and coords == expected,
                f"Page {number}: cell grid mismatch")
        require(page.get("column_count", columns) == columns,
                f"Page {number}: header column count mismatch")

        old_status = page["status"]
        old_mapping = page.get("column_mapping")
        if old_status == "HEADER_LAYOUT_CANDIDATE" and old_mapping == mapping:
            action = "UNCHANGED"
        else:
            require(old_status in {"HEADER_LAYOUT_CANDIDATE", "HEADER_REVIEW_REQUIRED"},
                    f"Page {number}: unexpected header status")
            page.setdefault("header_review", {
                "method": "VISUALLY_REVIEWED_PDF_REFERENCE",
                "source_sha256": expected_hash,
                "previous_status": old_status,
                "previous_column_mapping": copy.deepcopy(old_mapping),
            })
            page["column_mapping"] = mapping
            page["status"] = "HEADER_LAYOUT_CANDIDATE"
            action = "RECOVERED" if old_status == "HEADER_REVIEW_REQUIRED" else "CORRECTED"
        print(f"Page {number:2}: {action:10} | columns={columns:2} | "
              f"subjects={len(mapping['subjects']):2} | body rows={rows-1}")

    return header_path, headers

def write_review(path, document):
    original = read_json(path)
    if original == document:
        return
    backup = path.with_name("headers.before_review.json")
    if not backup.exists():
        with backup.open("xb") as f:
            f.write(path.read_bytes())
    fd, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(document, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    jobs = []
    try:
        for stem, (digest, layouts) in REFERENCES.items():
            jobs.append(prepare(stem, digest, layouts))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"\nSTOPPED: {exc}\nNo header files changed.\n")
    if args.apply:
        for path, document in jobs:
            write_review(path, document)
        print("\nHeader references applied. Existing OCR outputs must be regenerated.")
    else:
        print("\nDRY RUN complete. No files changed.")
    print("Reviewed header layouts: 14/14")

if __name__ == "__main__":
    main()

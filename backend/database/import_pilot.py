"""Step 97: exercise incremental ingestion against disposable synthetic data.

This module has no production-import command, no external input-file argument,
and no connection to academiq_v2. The only MySQL database it creates has a
random pilot-only name; all DDL uses the saved v1 schema table definitions.
"""
from __future__ import annotations

import argparse
import copy
from contextlib import redirect_stdout, redirect_stderr
from decimal import Decimal
from getpass import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from uuid import uuid4

from backend.database.import_pilot_schema import DDL

POLICY = "synthetic-import-pilot-v1"
SCOPE = "SYNTHETIC_IMPORT_PILOT"
NAME = re.compile(r"academiq_import_test_[a-f0-9]{24}\Z")
TABLES = ("source_documents", "ingestion_runs", "source_records", "students",
          "subjects", "semester_results", "subject_results", "review_queue", "review_history")
CANDIDATE = "FULLY_CONSISTENT_CANDIDATE"
# An independent, manually specified SYNTHETIC enrollment and publication
# fixture, not inferred from extracted cells. Never applies to real records.
FIXTURE_SUBJECTS = (("ZZ101", 3, Decimal("10"), "AA"),
                    ("ZZ102", 2, Decimal("9"), "AB"))
FIXTURE_METRICS = (Decimal("48"), Decimal("9.60"), Decimal("9.20"))


class PilotError(Exception):
    pass


class InjectedFailure(Exception):
    pass


def need(ok, message):
    if not ok:
        raise PilotError(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def fixture(folder, *, variant):
    """Generate only our known synthetic PDF; no user's uploads are opened."""
    from backend.api.upload_extract import make_synthetic_pdf, build_artifact
    from backend.api.upload_preflight import PreflightRequest, validate_artifact
    import pymupdf
    folder.mkdir()
    p = make_synthetic_pdf("digital")
    try:
        # Force distinct content hashes with identical extracted table rows.
        with pymupdf.open(p) as doc:
            meta = doc.metadata
            meta["title"] = "AcademiQ synthetic transaction fixture " + variant
            doc.set_metadata(meta)
            tmp = folder / "fixture.pdf"
            doc.save(tmp)
        sha = hashlib.sha256(tmp.read_bytes()).hexdigest()
        source = folder / (sha + ".pdf")
        tmp.rename(source)
    finally:
        p.unlink(missing_ok=True)
    run_id = uuid4().hex
    with open(os.devnull, "w") as silent, redirect_stdout(silent), redirect_stderr(silent):
        artifact = build_artifact(source, sha, run_id, 3)
    runs = folder / "extraction-runs"
    runs.mkdir()
    path = runs / (run_id + ".json")
    path.write_text(canonical(artifact), encoding="utf-8")
    summary, candidates, _, blocked, records = validate_artifact(
        folder, sha, PreflightRequest(run_kind="DIGITAL", run_id=run_id), include_records=True)
    entries = artifact["entries"]
    need(not blocked and summary.extracted_rows == 4 and len(candidates) == 1,
         "Unexpected synthetic extraction or incomplete coverage.")
    need([e["record"] for e in entries] == records and
         {r["registration_no"] for r in records} == {f"990000{i}" for i in range(1,5)},
         "Synthetic fixture mismatch.")
    need(hashlib.sha256(source.read_bytes()).hexdigest() == sha, "Fixture source changed.")
    # Stable logical run identity excludes a randomly assigned extraction ID.
    manifest = digest({"source": sha, "semester": 3, "policy": POLICY, "entries": entries})
    key = digest({"source": sha, "semester": 3, "policy": POLICY})
    return {"sha": sha, "semester": 3, "entries": entries, "manifest": manifest, "key": key}


def verified_candidate(entry, proof=True):
    """Return complete, independently fixture-verified values or None."""
    if not proof or entry["disposition"] != CANDIDATE:
        return None
    r = entry["record"]
    try:
        if r["registration_no"] != "9900001" or r["semester"] != 3:
            return None
        fields = tuple(r["summary"][x] for x in ("gp", "sgpa", "cgpa"))
        if any(x["status"] != "EXTRACTED" for x in fields):
            return None
        metrics = tuple(Decimal(str(x["value"])) for x in fields)
        if any(s["status"] != "EXTRACTED" or type(s["credits"]) is not int for s in r["subjects"]):
            return None
        subjects = tuple(sorted(
            (re.sub(r"\s+", "", s["subject_code"].upper()), s["credits"],
             Decimal(str(s["grade_point"])), s["grade"]) for s in r["subjects"]))
        if metrics == FIXTURE_METRICS and subjects == FIXTURE_SUBJECTS:
            return metrics, subjects
    except (KeyError, TypeError, ValueError, ArithmeticError):
        pass
    return None


class DB:
    """Minimal SQL interface; SQLite is solely a portable test substitute."""
    def __init__(self, conn, schema, mysql):
        self.conn, self.schema, self.mysql = conn, schema, mysql
        need(bool(NAME.fullmatch(schema)), "Not an isolated test schema.")
        self.cur = conn.cursor()

    def execute(self, sql, params=()):
        if not self.mysql:
            sql = sql.replace("%s", "?").replace(" FOR UPDATE", "")
            params = tuple(str(p) if isinstance(p, Decimal) else p for p in params)
        self.cur.execute(sql, params)
        return self.cur

    def query(self, sql, params=()):
        return self.execute(sql, params).fetchall()

    def one(self, sql, params=()):
        rows = self.query(sql, params)
        need(len(rows) == 1, "Expected exactly one row.")
        return rows[0]

    def insert(self, sql, params):
        cur = self.execute(sql, params)
        need(cur.rowcount == 1 and cur.lastrowid, "Expected exactly one inserted row.")
        return cur.lastrowid

    def begin(self):
        if self.mysql:
            self.conn.start_transaction(isolation_level="READ COMMITTED")
            need(self.one("SELECT DATABASE()")[0] == self.schema, "Wrong database.")
        else:
            self.conn.execute("BEGIN IMMEDIATE")
        # Serializes imports within the synthetic institution.
        return self.one("SELECT institution_id FROM institutions WHERE institution_code=%s FOR UPDATE", (SCOPE,))[0]

    def counts(self):
        return tuple(self.one(f"SELECT COUNT(*) FROM {t}")[0] for t in TABLES)


def json_value(v):
    return json.loads(v) if isinstance(v, (str, bytes, bytearray)) else v


def get_or_insert(db, table, id_col, col, inst, value):
    # Identifiers only from the fixed tuples below, never record input.
    need((table,id_col,col) in {
        ("students","student_id","registration_no"),
        ("subjects","subject_id","subject_code")}, "Unexpected table.")
    rows = db.query(f"SELECT {id_col} FROM {table} WHERE institution_id=%s AND {col}=%s", (inst,value))
    if rows:
        need(len(rows) == 1, "Duplicate lookup.")
        return rows[0][0]
    return db.insert(f"INSERT INTO {table}(institution_id,{col}) VALUES(%s,%s)", (inst,value))


def canonical_matches(db,inst,result,reg,sem,verified,method=None):
    if verified is None or not result:return False
    sid,sreg,ssem,gp,sgpa,cgpa,actual_method=result
    metrics,subject_values=verified
    if (sreg,ssem)!=(reg,sem) or (method is not None and actual_method!=method):
        return False
    if tuple(Decimal(str(x)) for x in (gp,sgpa,cgpa))!=metrics:return False
    items=db.query("""SELECT su.subject_code,s.credits,s.grade_point,s.letter_grade
                       FROM subject_results s JOIN subjects su ON su.subject_id=s.subject_id
                       WHERE s.institution_id=%s AND s.semester_result_id=%s""",(inst,sid))
    actual=tuple(sorted((a,b,Decimal(str(c)),d) for a,b,c,d in items))
    return actual==subject_values


def canonical_identity(db,inst,reg,sem):
    return db.query("""SELECT s.semester_result_id,st.registration_no,s.semester_no,s.gp,s.sgpa,s.cgpa,s.approval_method
                       FROM semester_results s JOIN students st ON st.institution_id=s.institution_id AND st.student_id=s.student_id
                       WHERE s.institution_id=%s AND st.registration_no=%s AND s.semester_no=%s""",(inst,reg,sem))


def audit_run(db, inst, run, plan, proof_checker=verified_candidate):
    """Reconcile all evidence paths and review audit events before commit/replay."""
    data = db.query("""SELECT sr.source_record_id,sr.source_page,sr.source_row,sr.source_kind,
                          sr.registration_candidate,sr.semester_candidate,sr.disposition,
                          sr.integration_review_reasons,sr.record_json
                   FROM source_records sr JOIN source_documents d
                     ON d.institution_id=sr.institution_id AND d.source_document_id=sr.source_document_id
                   WHERE sr.institution_id=%s AND sr.ingestion_run_id=%s AND d.sha256=%s""",
                   (inst, run, plan["sha"]))
    expected = {(e["record"]["source"]["page"],e["record"]["source"]["row"]):e for e in plan["entries"]}
    need(len(data) == len(expected) == len(plan["entries"]), "Evidence inventory mismatch.")
    accepted = reviews = subjects = 0
    seen = set()
    for evidence,page,row,kind,reg,sem,disp,reasons,stored in data:
        key = (page,row)
        need(key in expected and key not in seen, "Unexpected evidence row.")
        seen.add(key)
        entry = expected[key]
        r = entry["record"]
        need((kind,reg,sem) == (entry["source_kind"],r["registration_no"],r["semester"]), "Evidence identity mismatch.")
        # MySQL binary JSON may round a floating bbox coordinate by one ULP.
        # Compare exact academic fields, identities, source digest and disposition;
        # bbox is preserved in DB but not used as academic proof.
        record = json_value(stored)
        need(record["registration_no"] == reg and record["semester"] == sem and
             record["source"]["sha256"] == plan["sha"] and
             record["source"]["page"] == page and record["source"]["row"] == row and
             record["summary"] == r["summary"] and
             [{k:v for k,v in s.items() if k!="bbox"} for s in record["subjects"]] ==
             [{k:v for k,v in s.items() if k!="bbox"} for s in r["subjects"]] and
             record.get("validation") == r.get("validation"), "Stored academic evidence differs.")
        need(disp == entry["disposition"] or (entry["disposition"] == CANDIDATE and disp == "REVIEW_REQUIRED"), "Unexpected disposition change.")
        why = json_value(reasons)
        need(all(x in why for x in entry["integration_review_reasons"]), "Original reasons lost.")
        sems = db.query("""SELECT s.semester_result_id,st.registration_no,s.semester_no,s.gp,s.sgpa,s.cgpa,s.approval_method
                            FROM semester_results s JOIN students st ON st.student_id=s.student_id
                            WHERE s.institution_id=%s AND s.source_record_id=%s""", (inst,evidence))
        queue = db.query("SELECT review_id,review_status,assigned_to,resolution_note FROM review_queue WHERE institution_id=%s AND source_record_id=%s", (inst,evidence))
        verified=proof_checker(entry)
        if disp == CANDIDATE:
            need(len(sems)==1 and not queue and canonical_matches(db,inst,sems[0],reg,sem,verified,"AUTO_VALIDATED"),
                 "Automatically accepted evidence differs.")
            subjects += len(verified[1])
            accepted += 1
        else:
            need(len(queue)==1,"Review evidence must have one queue item.")
            rid,status,assigned,note=queue[0]
            history = db.query("""SELECT actor_identifier,event_type,previous_status,new_status,change_details
                                  FROM review_history WHERE institution_id=%s AND review_id=%s
                                  ORDER BY review_event_id""",(inst,rid))
            need(history and history[0][:4]==("system:synthetic-pilot","OPENED",None,"OPEN") and
                 json_value(history[0][4])=={"disposition":disp,"reasons":why},"Original review history mismatch.")
            if status=="OPEN":
                need(not sems and len(history)==1,"Open review contains unexpected resolution.")
            else:
                need(status in ("APPROVED","REJECTED") and len(history)==2 and
                     history[1][:4]==(assigned,status,"OPEN",status) and isinstance(assigned,str) and
                     assigned.startswith("demo-admin:") and isinstance(note,str),"Review resolution history mismatch.")
                change=json_value(history[1][4])
                need(change.get("note")==note and change.get("manifest_sha256")==plan["manifest"] and
                     re.fullmatch(r"[a-f0-9]{64}",change.get("state_sha256","")) is not None,"Review resolution evidence mismatch.")
                if status=="APPROVED":
                    need(change.get("decision")=="APPROVE" and "MANUAL_REVIEW_REQUESTED" in why and
                         len(sems)==1 and change.get("semester_result_id")==sems[0][0] and
                         canonical_matches(db,inst,sems[0],reg,sem,verified,"MANUAL_REVIEW"),"Manual approval differs.")
                else:
                    current=canonical_identity(db,inst,reg,sem)
                    need(change.get("decision")=="CLOSE_DUPLICATE" and not sems and len(current)==1 and
                         change.get("semester_result_id")==current[0][0] and
                         canonical_matches(db,inst,current[0],reg,sem,verified),"Duplicate resolution differs.")
            # Preserve ORIGINAL ingestion routing totals, even after review.
            reviews += 1
    status,total,ncandidate,nreview = db.one("""SELECT run_status,total_records,candidate_count,review_count
                                               FROM ingestion_runs WHERE institution_id=%s AND ingestion_run_id=%s""",(inst,run))
    need(status=="COMPLETED" and (total,ncandidate,nreview)==(len(plan["entries"]),accepted,reviews) and accepted+reviews==len(plan["entries"]),
         "Run totals failed reconciliation.")
    return accepted,reviews,subjects


def import_fixture(db, plan, *, proof=True, fail_at=None):
    """One atomic import of the synthetic fixture; never invoked on live schema."""
    need(plan["semester"]==3 and plan["manifest"]==digest({
        "source":plan["sha"],"semester":3,"policy":POLICY,"entries":plan["entries"]}) and
        plan["key"]==digest({"source":plan["sha"],"semester":3,"policy":POLICY}), "Invalid plan.")
    need(len(plan["entries"])==4 and {e["record"]["registration_no"] for e in plan["entries"]}==
         {f"990000{i}" for i in range(1,5)}, "Not the synthetic fixture.")
    return import_synthetic_plan(db,plan,lambda entry: verified_candidate(entry,proof),
                                 policy=POLICY,fail_at=fail_at)


def import_synthetic_plan(db,plan,proof_checker,*,policy,fail_at=None):
    """Shared transaction for a locally verified synthetic plan only.

    The database guard in DB remains mandatory; the plan's proof checker is
    supplied by a trusted server-side fixture/reference verifier, not a client.
    """
    need(bool(NAME.fullmatch(db.schema)), "Not an isolated test schema.")
    n=len(plan["entries"])
    semester=plan["semester"]
    need(type(semester) is int and 1<=semester<=8 and 1<=n<=1000, "Unsupported synthetic plan.")
    need(policy in (POLICY,"synthetic-enrollment-v2"), "Unsupported synthetic policy.")
    need(len({(e["record"]["source"]["page"],e["record"]["source"]["row"]) for e in plan["entries"]})==n, "Repeated physical evidence row.")
    def checkpoint(name):
        if fail_at==name:
            raise InjectedFailure()
    try:
        inst = db.begin()
        existing = db.query("SELECT ingestion_run_id,manifest_sha256,run_status FROM ingestion_runs WHERE institution_id=%s AND run_key=%s", (inst,plan["key"]))
        if existing:
            need(len(existing)==1 and existing[0][1:]==(plan["manifest"],"COMPLETED"), "Changed or incomplete same-source run.")
            result = audit_run(db,inst,existing[0][0],plan,proof_checker)
            db.conn.rollback()
            return ("REPLAY",*result)
        need(not db.query("SELECT source_document_id FROM source_documents WHERE institution_id=%s AND sha256=%s",
                          (inst,plan["sha"])), "Same document already registered under another run.")
        routes = []
        for entry in plan["entries"]:
            r = entry["record"]
            reg,sem = r["registration_no"],r["semester"]
            accepted = db.query("""SELECT s.semester_result_id FROM semester_results s JOIN students st
                                   ON st.institution_id=s.institution_id AND st.student_id=s.student_id
                                   WHERE s.institution_id=%s AND st.registration_no=%s AND s.semester_no=%s""",(inst,reg,sem))
            pending = db.query("""SELECT q.review_id FROM review_queue q JOIN source_records sr
                                  ON q.institution_id=sr.institution_id AND q.source_record_id=sr.source_record_id
                                  WHERE sr.institution_id=%s AND sr.registration_candidate=%s AND sr.semester_candidate=%s
                                  AND q.review_status IN ('OPEN','IN_PROGRESS')""",(inst,reg,sem))
            reasons = list(entry["integration_review_reasons"])
            candidate = proof_checker(entry)
            disposition = entry["disposition"]
            if accepted: reasons.append("POSSIBLE_ACCEPTED_RESULT_COLLISION")
            if pending: reasons.append("POSSIBLE_PENDING_REVIEW_COLLISION")
            if disposition==CANDIDATE and candidate is None:
                reasons.append(plan.get("proof_reasons",{}).get(reg,"INDEPENDENT_FIXTURE_PROOF_REQUIRED"))
            if disposition==CANDIDATE and candidate is not None and reg in plan.get("manual_review_ids",[]):
                reasons.append("MANUAL_REVIEW_REQUESTED")
            if disposition==CANDIDATE and (candidate is None or accepted or pending or reg in plan.get("manual_review_ids",[])):
                disposition="REVIEW_REQUIRED"
                candidate=None
            routes.append((entry,disposition,sorted(set(reasons)),candidate))
        nc = sum(c is not None for _,_,_,c in routes)
        document = db.insert("""INSERT INTO source_documents(institution_id,sha256,original_filename)
                                VALUES(%s,%s,%s)""",(inst,plan["sha"],"SYNTHETIC_FIXTURE.pdf"))
        run = db.insert("""INSERT INTO ingestion_runs(institution_id,run_key,manifest_sha256,policy_version,
                           run_status,total_records,candidate_count,review_count)
                           VALUES(%s,%s,%s,%s,'IMPORTING',%s,%s,%s)""",
                        (inst,plan["key"],plan["manifest"],policy,n,nc,n-nc))
        for e,disp,why,candidate in routes:
            r=e["record"]
            s=r["source"]
            need(s["sha256"]==plan["sha"] and r["semester"]==semester, "Source provenance mismatch.")
            eid=db.insert("""INSERT INTO source_records(institution_id,ingestion_run_id,source_document_id,
                            source_page,source_row,source_kind,disposition,registration_candidate,semester_candidate,
                            validation_status,integration_review_reasons,record_json)
                            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                          (inst,run,document,s["page"],s["row"],e["source_kind"],disp,r["registration_no"],semester,
                           (r.get("validation") or {}).get("status"),canonical(why),canonical(r)))
            checkpoint("evidence")
            if candidate is not None:
                metrics,subject_values=candidate
                student=get_or_insert(db,"students","student_id","registration_no",inst,r["registration_no"])
                result=db.insert("""INSERT INTO semester_results(institution_id,student_id,semester_no,
                                    source_record_id,gp,sgpa,cgpa,approval_method)
                                    VALUES(%s,%s,%s,%s,%s,%s,%s,'AUTO_VALIDATED')""",
                                 (inst,student,semester,eid,*metrics))
                for code,credits,point,grade in subject_values:
                    subject=get_or_insert(db,"subjects","subject_id","subject_code",inst,code)
                    db.insert("""INSERT INTO subject_results(institution_id,semester_result_id,subject_id,
                                 credits,grade_point,letter_grade) VALUES(%s,%s,%s,%s,%s,%s)""",
                              (inst,result,subject,credits,point,grade))
                checkpoint("subjects")
            else:
                review=db.insert("INSERT INTO review_queue(institution_id,source_record_id,review_status) VALUES(%s,%s,'OPEN')",(inst,eid))
                db.insert("""INSERT INTO review_history(institution_id,review_id,actor_identifier,event_type,
                             previous_status,new_status,change_details) VALUES(%s,%s,%s,'OPENED',NULL,'OPEN',%s)""",
                          (inst,review,"system:synthetic-pilot",canonical({"disposition":disp,"reasons":why})))
                checkpoint("history")
        db.execute("UPDATE ingestion_runs SET run_status='COMPLETED',completed_at=CURRENT_TIMESTAMP WHERE institution_id=%s AND ingestion_run_id=%s",(inst,run))
        need(db.cur.rowcount==1, "Run completion failed.")
        result=audit_run(db,inst,run,plan,proof_checker)
        checkpoint("before_commit")
        db.conn.commit()
        return ("COMMITTED",*result)
    except BaseException:
        db.conn.rollback()
        raise


# Portable smoke fixture; actual MySQL testing uses the original DDL above,
# not this equivalent subset. SQLite does not test MySQL-specific semantics.
SQLITE_DDL = """
CREATE TABLE institutions(institution_id INTEGER PRIMARY KEY,institution_code TEXT UNIQUE,institution_name TEXT);
CREATE TABLE source_documents(source_document_id INTEGER PRIMARY KEY,institution_id INTEGER REFERENCES institutions,sha256 TEXT,original_filename TEXT,UNIQUE(institution_id,sha256));
CREATE TABLE ingestion_runs(ingestion_run_id INTEGER PRIMARY KEY,institution_id INTEGER REFERENCES institutions,run_key TEXT,manifest_sha256 TEXT,policy_version TEXT,run_status TEXT,total_records INTEGER,candidate_count INTEGER,review_count INTEGER,completed_at TEXT,UNIQUE(institution_id,run_key),CHECK(total_records=candidate_count+review_count));
CREATE TABLE source_records(source_record_id INTEGER PRIMARY KEY,institution_id INTEGER REFERENCES institutions,ingestion_run_id INTEGER REFERENCES ingestion_runs,source_document_id INTEGER REFERENCES source_documents,source_page INTEGER,source_row INTEGER,source_kind TEXT,disposition TEXT,registration_candidate TEXT,semester_candidate INTEGER,validation_status TEXT,integration_review_reasons TEXT,record_json TEXT,UNIQUE(ingestion_run_id,source_document_id,source_page,source_row));
CREATE TABLE students(student_id INTEGER PRIMARY KEY,institution_id INTEGER REFERENCES institutions,registration_no TEXT,UNIQUE(institution_id,registration_no));
CREATE TABLE subjects(subject_id INTEGER PRIMARY KEY,institution_id INTEGER REFERENCES institutions,subject_code TEXT,UNIQUE(institution_id,subject_code));
CREATE TABLE semester_results(semester_result_id INTEGER PRIMARY KEY,institution_id INTEGER REFERENCES institutions,student_id INTEGER REFERENCES students,semester_no INTEGER,source_record_id INTEGER UNIQUE REFERENCES source_records,gp NUMERIC,sgpa NUMERIC,cgpa NUMERIC,approval_method TEXT,UNIQUE(institution_id,student_id,semester_no));
CREATE TABLE subject_results(subject_result_id INTEGER PRIMARY KEY,institution_id INTEGER REFERENCES institutions,semester_result_id INTEGER REFERENCES semester_results,subject_id INTEGER REFERENCES subjects,credits INTEGER,grade_point NUMERIC,letter_grade TEXT,UNIQUE(semester_result_id,subject_id));
CREATE TABLE review_queue(review_id INTEGER PRIMARY KEY,institution_id INTEGER REFERENCES institutions,source_record_id INTEGER UNIQUE REFERENCES source_records,review_status TEXT,assigned_to TEXT,resolution_note TEXT,resolved_at TEXT);
CREATE TABLE review_history(review_event_id INTEGER PRIMARY KEY,institution_id INTEGER REFERENCES institutions,review_id INTEGER REFERENCES review_queue,actor_identifier TEXT,event_type TEXT,previous_status TEXT,new_status TEXT,change_details TEXT);
"""


def checks(db, a, b):
    db.execute("INSERT INTO institutions(institution_code,institution_name) VALUES(%s,%s)",(SCOPE,"Fictional test institution"))
    db.conn.commit()
    empty=(0,)*len(TABLES)
    need(db.counts()==empty,"Fixture did not start empty.")
    db.conn.rollback()
    candidate=next(e for e in a["entries"] if e["disposition"]==CANDIDATE)
    need(verified_candidate(candidate) is not None and verified_candidate(candidate,False) is None,"Fixture enrollment proof gate failed.")
    modified=copy.deepcopy(candidate); modified["record"]["summary"]["cgpa"]["value"]=8.7
    need(verified_candidate(modified) is None,"Unverified CGPA passed.")
    print("Independent synthetic enrollment, subjects and reported CGPA gate: PASSED")
    for point in ("evidence","subjects","history","before_commit"):
        try:
            import_fixture(db,a,fail_at=point)
        except InjectedFailure:
            pass
        else:
            raise PilotError("Fault injection was not triggered.")
        need(db.counts()==empty,f"Rollback failed after {point}.")
        db.conn.rollback()
        print(f"Rollback after {point}: PASSED")
    first=import_fixture(db,a)
    need(first==("COMMITTED",1,3,2),"Unexpected initial import.")
    before=db.counts()
    db.conn.rollback()
    need(before==(1,1,4,1,2,1,2,3,3),"Unexpected committed counts.")
    print("First import: 4 evidence rows, 1 accepted semester, 2 subjects, 3 reviews, 3 audit events")
    need(import_fixture(db,a)==("REPLAY",1,3,2),"Run replay failed.")
    need(db.counts()==before,"Replay inserted duplicate rows.")
    db.conn.rollback()
    print("Same-source replay / idempotency: PASSED")
    changed=copy.deepcopy(a)
    changed["entries"][0]["record"]["summary"]["cgpa"]["value"]=8.1
    changed["manifest"]=digest({"source":changed["sha"],"semester":3,"policy":POLICY,"entries":changed["entries"]})
    try:
        import_fixture(db,changed)
    except PilotError:
        pass
    else:
        raise PilotError("Changed same-source manifest unexpectedly accepted.")
    need(db.counts()==before,"Changed same-source attempted write.")
    db.conn.rollback()
    print("Changed same-source manifest blocked: PASSED")
    need(a["sha"]!=b["sha"],"Distinct source fixture hashes unexpectedly equal.")
    need(import_fixture(db,b)==("COMMITTED",0,4,0),"Collision run incorrectly accepted grades.")
    total=db.counts()
    need(total==(2,2,8,1,2,1,2,7,7),"Collision preservation failed.")
    why=[json_value(x[0]) for x in db.query("SELECT integration_review_reasons FROM source_records")]
    need(sum("POSSIBLE_ACCEPTED_RESULT_COLLISION" in r for r in why)==1 and
         sum("POSSIBLE_PENDING_REVIEW_COLLISION" in r for r in why)==3,"Collision reason mismatch.")
    db.conn.rollback()
    print("Different PDF / same identities: 4 routed to review, no canonical overwrite")
    need(import_fixture(db,b)==("REPLAY",0,4,0),"Collision replay failed.")
    need(db.counts()==total,"Collision replay changed data.")
    db.conn.rollback()
    print("Collision-run replay: PASSED")
    print("Final synthetic totals: 2 documents, 8 source rows, 1 semester, 2 subjects, 7 reviews, 7 audit events")


def mysql_test(name, a, b):
    import mysql.connector
    password=getpass("Existing local MySQL ROOT password (not saved): ")
    admin=None
    created=False
    try:
        # Local server only, no production database selected.
        admin=mysql.connector.connect(host="127.0.0.1",port=3306,user="root",
                                      password=password,autocommit=True,connection_timeout=10)
        password=None
        c=admin.cursor()
        need(NAME.fullmatch(name),"Unsafe fixture name.")
        c.execute(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci")
        created=True
        c.execute(f"USE `{name}`")
        for stmt in DDL:
            c.execute(stmt)
        c.execute("SELECT TABLE_NAME,ENGINE FROM information_schema.tables WHERE table_schema=%s",(name,))
        engines=dict(c.fetchall())
        need(all(engines.get(t)=="InnoDB" for t in (*TABLES,"institutions","schema_metadata")),"Nontransactional table.")
        c.close()
        # Switch autocommit off only after isolated DDL is complete.
        admin.autocommit=False
        db=DB(admin,name,True)
        try:
            checks(db,a,b)
        finally:
            db.cur.close()
        print("MYSQL TRANSACTION PILOT: PASSED")
    finally:
        password=None
        if admin is not None:
            try:
                admin.rollback()
                admin.autocommit=True
                if created:
                    c=admin.cursor()
                    try:
                        c.execute(f"DROP DATABASE `{name}`")
                    except Exception:
                        print("Temporary schema cleanup failed. Isolated schema:",name)
                        raise
                    finally:
                        c.close()
                    print("Temporary MySQL schema cleanup: COMPLETE")
            finally:
                admin.close()


def main():
    p=argparse.ArgumentParser(description=__doc__)
    g=p.add_mutually_exclusive_group(required=True)
    g.add_argument("--self-test",action="store_true",help="SQLite in-memory synthetic smoke test")
    g.add_argument("--mysql-test",action="store_true",help="Disposable MySQL schema using synthetic PDF fixtures")
    args=p.parse_args()
    name="academiq_import_test_"+uuid4().hex[:24]
    try:
        with tempfile.TemporaryDirectory(prefix="AcademiQ_SYNTHETIC_IMPORT_") as d:
            a=fixture(Path(d)/"a",variant="A")
            b=fixture(Path(d)/"b",variant="B")
            print("Synthetic digital PDF extraction and artifact revalidation: PASSED")
            if args.mysql_test:
                mysql_test(name,a,b)
            else:
                conn=sqlite3.connect(":memory:",isolation_level=None)
                try:
                    conn.execute("PRAGMA foreign_keys=ON")
                    conn.executescript(SQLITE_DDL)
                    checks(DB(conn,name,False),a,b)
                finally:
                    conn.close()
                print("PORTABLE SQLITE SMOKE TEST: PASSED (not a MySQL integration test)")
        print("No live AcademiQ database accessed. Production import remains disabled.")
        return 0
    except Exception as exc:
        # Do not report database exception payloads, paths or passwords.
        if isinstance(exc,PilotError):
            print("PILOT STOPPED:",str(exc))
        else:
            print("PILOT STOPPED:",type(exc).__name__,getattr(exc,"errno",""))
        return 1


if __name__=="__main__":
    raise SystemExit(main())

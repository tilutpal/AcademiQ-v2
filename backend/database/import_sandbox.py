"""Persistent, synthetic-only import sandbox. Never selects the academic DB."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from getpass import getpass, GetPassWarning
import hashlib
import json
import os
import warnings

from backend.database.import_pilot import (
    DB, DDL, SCOPE, POLICY, TABLES, PilotError, digest, need,
    import_fixture, import_synthetic_plan, verified_candidate, CANDIDATE, json_value,
)

SCHEMA = "academiq_import_test_980000000000000000000000"
ACCOUNT = "academiq_import_demo"
HOST = "127.0.0.1"
DB_ACCOUNT = ACCOUNT + "@" + HOST


@dataclass(frozen=True, repr=False)
class SandboxConfig:
    password: str


def secret(prompt):
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        value = getpass(prompt)
    need(bool(value), "Password is required.")
    return value


def sandbox_config(prompt=False):
    password=os.environ.get("ACADEMIQ_IMPORT_DEMO_PASSWORD")
    if not password and prompt:
        password=secret("AcademiQ IMPORT DEMO database password: ")
    need(bool(password), "An import demo database password is required.")
    return SandboxConfig(password)


@contextmanager
def sandbox_db(config):
    import mysql.connector
    conn=mysql.connector.connect(host=HOST,port=3306,user=ACCOUNT,password=config.password,
                                 database=SCHEMA,autocommit=False,connection_timeout=10)
    db=DB(conn,SCHEMA,True)
    try:
        need(db.one("SELECT DATABASE(),CURRENT_USER()")== (SCHEMA,DB_ACCOUNT), "Unexpected sandbox database/account.")
        need(db.one("SELECT institution_code FROM institutions")== (SCOPE,), "Unexpected sandbox institution.")
        conn.rollback()
        yield db
    finally:
        try:
            conn.rollback()
        finally:
            db.cur.close()
            conn.close()


def verify_sandbox(config):
    with sandbox_db(config) as db:
        totals=db.counts()
        return dict(zip(TABLES,totals))


def setup():
    """Provision only a dedicated new schema and account, never reset either."""
    import mysql.connector
    root=secret("Existing local MySQL ROOT password: ")
    password=secret("Choose a NEW import demo database password: ")
    need(len(password)>=16, "Use a new password of at least 16 characters.")
    need(password==secret("Confirm NEW import demo database password: "), "Passwords do not match.")
    admin=mysql.connector.connect(host=HOST,port=3306,user="root",password=root,
                                  autocommit=True,connection_timeout=10)
    root=None
    created_schema=False
    created_user=False
    success=False
    cur=admin.cursor()
    try:
        cur.execute("SELECT SCHEMA_NAME FROM information_schema.schemata WHERE schema_name=%s",(SCHEMA,))
        need(not cur.fetchall(), "Demo schema already exists. Use --check instead; no reset performed.")
        cur.execute("SELECT User,Host FROM mysql.user WHERE User=%s",(ACCOUNT,))
        need(not cur.fetchall(), "Demo account already exists. Use --check or inspect the account; no reset performed.")
        cur.execute(f"CREATE DATABASE `{SCHEMA}` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci")
        created_schema=True
        cur.execute(f"USE `{SCHEMA}`")
        for stmt in DDL:
            cur.execute(stmt)
        cur.execute("INSERT INTO institutions(institution_code,institution_name) VALUES(%s,%s)",(SCOPE,"AcademiQ fictional import demo"))
        cur.execute("INSERT INTO schema_metadata(version_no,description) VALUES(1,%s)",("Synthetic demo schema v1",))
        cur.execute("CREATE USER 'academiq_import_demo'@'127.0.0.1' IDENTIFIED BY %s",(password,))
        created_user=True
        # This account receives no rights on the live academic schema.
        account="'academiq_import_demo'@'127.0.0.1'"
        cur.execute(f"GRANT SELECT ON `{SCHEMA}`.* TO {account}")
        for table in TABLES:
            cur.execute(f"GRANT INSERT ON `{SCHEMA}`.`{table}` TO {account}")
        # Ingestion status only; institution row UPDATE privilege permits
        # SELECT ... FOR UPDATE, serializing writers in this isolated schema.
        cur.execute(f"GRANT UPDATE (run_status,completed_at) ON `{SCHEMA}`.ingestion_runs TO {account}")
        cur.execute(f"GRANT UPDATE ON `{SCHEMA}`.institutions TO {account}")
        totals=verify_sandbox(SandboxConfig(password))
        need(not any(totals.values()),"New sandbox not empty.")
        success=True
        print("ACADEMIQ IMPORT DEMO READY")
        print("Isolated schema:",SCHEMA)
        print("Separate account:",ACCOUNT)
        print("Sandbox rows: 0")
        print("No privileges granted on academiq_v2. No academic records accessed.")
    finally:
        password=None
        try:
            if not success:
                cleanup_failed=False
                if created_user:
                    try: cur.execute("DROP USER 'academiq_import_demo'@'127.0.0.1'")
                    except Exception: cleanup_failed=True
                if created_schema:
                    try: cur.execute(f"DROP DATABASE `{SCHEMA}`")
                    except Exception: cleanup_failed=True
                if cleanup_failed:
                    print("Sandbox provisioning cleanup incomplete; inspect only the demo schema/account.")
                elif created_user or created_schema:
                    print("Incomplete sandbox provisioning cleaned up.")
        finally:
            cur.close()
            admin.close()


def verify_fixture_source(path,kind):
    """Require exact rendered page and text of our own known fictional fixture."""
    import pymupdf
    from backend.api.upload_extract import make_synthetic_pdf
    from backend.api.upload_scan import make_test_pdf
    ref=make_synthetic_pdf("digital") if kind=="DIGITAL" else make_test_pdf()
    try:
        with pymupdf.open(path) as actual, pymupdf.open(ref) as expected:
            need(len(actual)==len(expected)==1,"Not the supported one-page synthetic fixture.")
            a,b=actual[0],expected[0]
            need(a.rect==b.rect and a.rotation==b.rotation and a.get_text()==b.get_text(),"Not the supported synthetic fixture.")
            pa,pb=a.get_pixmap(alpha=False),b.get_pixmap(alpha=False)
            need((pa.width,pa.height,pa.n,hashlib.sha256(pa.samples).digest())==
                 (pb.width,pb.height,pb.n,hashlib.sha256(pb.samples).digest()),"Not the supported synthetic fixture.")
    finally:
        ref.unlink(missing_ok=True)
        if kind=="SCANNED":
            ref.parent.rmdir()


def plan_staged(root,stage_id,request):
    """Revalidate a retained artifact and bind it to our fictional source."""
    from backend.api.upload_preflight import validate_artifact
    from backend.api.upload_extract import MAX_RUN_BYTES
    from backend.api.upload_stage import file_digest
    from backend.api.upload_preflight import read_private
    summary,candidates,artifact_hash,blocked,records=validate_artifact(root,stage_id,request,include_records=True)
    need(not blocked and summary.semester==3 and summary.extracted_rows==4 and len(candidates)==1,
         "Only the complete semester-3 synthetic fixture is supported.")
    path=root/(stage_id+".pdf")
    verify_fixture_source(path,request.run_kind)
    folder=root/("extraction-runs" if request.run_kind=="DIGITAL" else "scan-body-runs")
    blob,sha=read_private(folder/(request.run_id+".json"),MAX_RUN_BYTES)
    need(sha==artifact_hash and file_digest(path)==stage_id,"Staged evidence changed.")
    artifact=json.loads(blob)
    entries=artifact["entries"]
    need([e["record"] for e in entries]==records and
         {r["registration_no"] for r in records}=={f"990000{i}" for i in range(1,5)},
         "Synthetic record identity mismatch.")
    candidate=next(e for e in entries if e["disposition"]==CANDIDATE)
    need(verified_candidate(candidate) is not None,"Synthetic candidate failed independent fixture proof.")
    manifest=digest({"source":stage_id,"semester":3,"policy":POLICY,"entries":entries})
    key=digest({"source":stage_id,"semester":3,"policy":POLICY})
    return {"sha":stage_id,"semester":3,"entries":entries,"manifest":manifest,"key":key}


def review_details(db, plan):
    return [{"registration_no":reg,"semester":sem,"disposition":disp,
             "reasons":json_value(reasons),"review_id":rid,"review_status":status,"resolution_note":note}
            for reg,sem,disp,reasons,rid,status,note in db.query("""SELECT sr.registration_candidate,sr.semester_candidate,
                sr.disposition,sr.integration_review_reasons,q.review_id,q.review_status,q.resolution_note
                FROM ingestion_runs ir JOIN source_records sr
                  ON ir.institution_id=sr.institution_id AND ir.ingestion_run_id=sr.ingestion_run_id
                JOIN review_queue q ON q.institution_id=sr.institution_id AND q.source_record_id=sr.source_record_id
                WHERE ir.run_key=%s ORDER BY sr.source_page,sr.source_row""",(plan["key"],))]


def perform_import(config,root,stage_id,request):
    from backend.database import import_reference as ref
    reference_dir=ref.reference_root()
    if (reference_dir/(stage_id+".json")).exists():
        plan,proof=ref.staged_plan(root,stage_id,request,reference_dir)
        mode="reference_enrollment"
    else:
        plan=plan_staged(root,stage_id,request)
        proof=None
        mode="original_fixture"
    with sandbox_db(config) as db:
        if proof is None:
            state,accepted,reviews,subjects=import_fixture(db,plan)
        else:
            state,accepted,reviews,subjects=import_synthetic_plan(db,plan,proof,policy=ref.POLICY)
        totals=dict(zip(TABLES,db.counts()))
        details=review_details(db,plan)
        status_counts=dict(db.query("SELECT review_status,COUNT(*) FROM review_queue GROUP BY review_status"))
        need(len(details)==reviews,"Synthetic review detail inventory mismatch.")
        db.conn.rollback()
    return {"stage_id":stage_id,"run_id":request.run_id,"run_kind":request.run_kind,
            "status":state,"accepted":accepted,"reviews":reviews,"subjects":subjects,
            "evidence_rows":accepted+reviews,"totals":totals,"review_rows":details,"review_status_counts":status_counts,
            "reference_mode":mode,"scope":"synthetic_sandbox_only","academic_records_modified":False,
            "production_import_enabled":False}

def enable_demo_review():
    """Grant only status/note/actor/timestamp update on the designated sandbox."""
    import mysql.connector
    password=secret("Existing local MySQL ROOT password: ")
    conn=mysql.connector.connect(host=HOST,port=3306,user="root",password=password,autocommit=True,connection_timeout=10)
    password=None
    cur=conn.cursor()
    try:
        cur.execute("SELECT SCHEMA_NAME FROM information_schema.schemata WHERE schema_name=%s",(SCHEMA,))
        need(cur.fetchall()==[(SCHEMA,)],"Set up the Step 98 demo schema first.")
        cur.execute(f"USE `{SCHEMA}`")
        cur.execute("SELECT institution_code FROM institutions")
        need(cur.fetchall()==[(SCOPE,)],"Unexpected demo institution.")
        cur.execute("SELECT User,Host FROM mysql.user WHERE User=%s AND Host=%s",(ACCOUNT,HOST))
        need(cur.fetchall()==[(ACCOUNT,HOST)],"Existing restricted demo account is missing.")
        cur.execute(f"GRANT UPDATE (review_status,assigned_to,resolution_note,resolved_at) ON `{SCHEMA}`.review_queue TO 'academiq_import_demo'@'127.0.0.1'")
        print("SYNTHETIC REVIEW PERMISSION READY")
        print("Scope: isolated demo review_queue only")
        print("No academic database accessed or privileges changed.")
    finally:
        cur.close()
        conn.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--setup",action="store_true")
    group.add_argument("--check",action="store_true")
    group.add_argument("--enable-demo-review",action="store_true")
    args=parser.parse_args()
    try:
        if args.setup:
            setup()
        elif args.enable_demo_review:
            enable_demo_review()
        else:
            totals=verify_sandbox(sandbox_config(prompt=True))
            print("ACADEMIQ IMPORT DEMO VERIFIED")
            for table,n in totals.items(): print(table+":",n)
            print("No academic database accessed.")
        return 0
    except Exception as exc:
        print("SANDBOX STOPPED:",str(exc) if isinstance(exc,PilotError) else
              type(exc).__name__+" "+str(getattr(exc,"errno","")))
        return 1


if __name__=="__main__":
    raise SystemExit(main())

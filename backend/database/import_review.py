"""Controlled manual decisions on the isolated synthetic import database."""
from __future__ import annotations

from backend.database.import_pilot import (
    need, audit_run, canonical_identity, canonical_matches, get_or_insert,
    canonical, digest, json_value, TABLES, InjectedFailure,
)
from backend.database.import_sandbox import SCHEMA, sandbox_db, review_details, plan_staged
from backend.database import import_reference as ref
from backend.database.import_pilot import verified_candidate


def review_plan(root,stage_id,request):
    reference_dir=ref.reference_root()
    if (reference_dir/(stage_id+".json")).exists():
        return ref.staged_plan(root,stage_id,request,reference_dir)
    return plan_staged(root,stage_id,request),verified_candidate


def inspect_locked(db,inst,plan,checker,rid):
    need(db.schema==SCHEMA,"Review requires the designated synthetic sandbox.")
    run,manifest,status=db.one("SELECT ingestion_run_id,manifest_sha256,run_status FROM ingestion_runs WHERE institution_id=%s AND run_key=%s",(inst,plan["key"]))
    need(manifest==plan["manifest"] and status=="COMPLETED","Run changed or not committed.")
    audit_run(db,inst,run,plan,checker)
    row=db.one("""SELECT q.review_id,q.review_status,sr.source_record_id,sr.source_page,sr.source_row,
                        sr.registration_candidate,sr.semester_candidate,sr.disposition,
                        sr.integration_review_reasons,q.resolution_note
                 FROM review_queue q JOIN source_records sr
                 ON q.institution_id=sr.institution_id AND q.source_record_id=sr.source_record_id
                 WHERE q.institution_id=%s AND sr.ingestion_run_id=%s AND q.review_id=%s""",(inst,run,rid))
    review_id,review_status,eid,page,rownum,reg,sem,disp,reasons,note=row
    matches=[e for e in plan["entries"] if (e["record"]["source"]["page"],e["record"]["source"]["row"])==(page,rownum)]
    need(len(matches)==1,"Review evidence does not identify one retained source row.")
    entry=matches[0]
    record=entry["record"]
    verified=checker(entry)
    accepted=canonical_identity(db,inst,reg,sem)
    pending=db.query("""SELECT q.review_id FROM review_queue q JOIN source_records sr
                         ON q.institution_id=sr.institution_id AND q.source_record_id=sr.source_record_id
                         WHERE q.institution_id=%s AND sr.registration_candidate=%s AND sr.semester_candidate=%s
                         AND q.review_id<>%s AND q.review_status IN ('OPEN','IN_PROGRESS')""",(inst,reg,sem,rid))
    why=json_value(reasons)
    exact=len(accepted)==1 and canonical_matches(db,inst,accepted[0],reg,sem,verified)
    action="NONE"
    blockers=[]
    if review_status!="OPEN":blockers.append("REVIEW_ALREADY_RESOLVED")
    elif verified is None:blockers.append("INDEPENDENT_SYNTHETIC_PROOF_REQUIRED")
    elif exact:action="CLOSE_DUPLICATE"
    elif accepted:blockers.append("ACCEPTED_RESULT_CONFLICT")
    elif pending:blockers.append("OTHER_PENDING_IDENTITY_COLLISION")
    elif "MANUAL_REVIEW_REQUESTED" not in why or reg not in plan.get("manual_review_ids",[]):
        blockers.append("NOT_A_MANUAL_REVIEW_CANDIDATE")
    else:action="APPROVE"
    state=digest({"manifest":manifest,"review_id":rid,"status":review_status,"action":action,
                  "accepted_ids":[r[0] for r in accepted],"pending_ids":sorted(r[0] for r in pending),
                  "evidence_id":eid,"reasons":why,"proof":verified is not None})
    preview={"review_id":rid,"registration_no":reg,"semester":sem,"review_status":review_status,
             "source_page":page,"source_row":rownum,"disposition":disp,"reasons":why,
             "proof_verified":verified is not None,"accepted_matches":len(accepted),
             "other_pending_matches":len(pending),"exact_accepted_match":bool(exact),
             "allowed_action":action,"blockers":blockers,"state_sha256":state,"resolution_note":note,
             "summary":{k:{"value":record["summary"][k].get("value"),"status":record["summary"][k].get("status")} for k in ("gp","sgpa","cgpa")},
             "subjects":[{"subject_code":s.get("subject_code"),"credits":s.get("credits"),
                          "grade_point":s.get("grade_point"),"letter_grade":s.get("grade"),
                          "status":s.get("status")} for s in record["subjects"]],
             "scope":"synthetic_sandbox_only","academic_records_modified":False}
    return preview,run,eid,verified,accepted


def inspect_review(db,plan,checker,rid):
    try:
        inst=db.begin()
        preview,*_=inspect_locked(db,inst,plan,checker,rid)
        return preview
    finally:
        db.conn.rollback()


def decide_review(db,plan,checker,rid,action,expected_state,note,actor,*,fail_at=None):
    """Revalidate, lock, append audit, resolve atomically, never overwrite grades."""
    need(action in ("APPROVE","CLOSE_DUPLICATE"),"Unsupported decision.")
    need(isinstance(note,str) and 5<=len(note.strip())<=500 and not any(ord(c)<32 for c in note.strip()),"Resolution note must contain 5–500 printable characters.")
    note=note.strip()
    need(isinstance(actor,str) and actor.startswith("demo-admin:") and 11<len(actor)<=128,"Invalid authenticated demo reviewer.")
    def checkpoint(name):
        if fail_at==name:raise InjectedFailure()
    try:
        inst=db.begin()
        preview,run,eid,verified,accepted=inspect_locked(db,inst,plan,checker,rid)
        need(preview["state_sha256"]==expected_state and preview["review_status"]=="OPEN" and
             preview["allowed_action"]==action and verified is not None,"Review changed or decision is blocked.")
        reg,sem=preview["registration_no"],preview["semester"]
        if action=="APPROVE":
            metrics,subject_values=verified
            student=get_or_insert(db,"students","student_id","registration_no",inst,reg)
            result=db.insert("""INSERT INTO semester_results(institution_id,student_id,semester_no,source_record_id,
                                 gp,sgpa,cgpa,approval_method) VALUES(%s,%s,%s,%s,%s,%s,%s,'MANUAL_REVIEW')""",
                             (inst,student,sem,eid,*metrics))
            for code,credits,point,grade in subject_values:
                subject=get_or_insert(db,"subjects","subject_id","subject_code",inst,code)
                db.insert("""INSERT INTO subject_results(institution_id,semester_result_id,subject_id,credits,grade_point,letter_grade)
                              VALUES(%s,%s,%s,%s,%s,%s)""",(inst,result,subject,credits,point,grade))
            status="APPROVED"
        else:
            need(len(accepted)==1,"Expected one exact accepted duplicate.")
            result=accepted[0][0]
            status="REJECTED"
        checkpoint("canonical")
        db.execute("""UPDATE review_queue SET review_status=%s,assigned_to=%s,resolution_note=%s,resolved_at=CURRENT_TIMESTAMP
                      WHERE institution_id=%s AND review_id=%s AND review_status='OPEN'""",(status,actor,note,inst,rid))
        need(db.cur.rowcount==1,"Review state changed.")
        checkpoint("queue")
        change={"decision":action,"note":note,"semester_result_id":result,
                "manifest_sha256":plan["manifest"],"state_sha256":expected_state}
        db.insert("""INSERT INTO review_history(institution_id,review_id,actor_identifier,event_type,previous_status,new_status,change_details)
                      VALUES(%s,%s,%s,%s,'OPEN',%s,%s)""",(inst,rid,actor,status,status,canonical(change)))
        checkpoint("history")
        audit_run(db,inst,run,plan,checker)
        details=review_details(db,plan)
        totals=dict(zip(TABLES,db.counts()))
        counts=dict(db.query("SELECT review_status,COUNT(*) FROM review_queue WHERE institution_id=%s GROUP BY review_status",(inst,)))
        checkpoint("before_commit")
        db.conn.commit()
        return {"review_id":rid,"review_status":status,"decision":action,"review_rows":details,
                "totals":totals,"review_status_counts":counts,
                "scope":"synthetic_sandbox_only","academic_records_modified":False,
                "production_import_enabled":False}
    except BaseException:
        db.conn.rollback()
        raise


def preview_service(config,root,stage_id,request,rid):
    plan,checker=review_plan(root,stage_id,request)
    with sandbox_db(config) as db:
        return inspect_review(db,plan,checker,rid)


def decision_service(config,root,stage_id,request,rid,action,expected_state,note,actor):
    plan,checker=review_plan(root,stage_id,request)
    with sandbox_db(config) as db:
        return decide_review(db,plan,checker,rid,action,expected_state,note,actor)

"""Generate and verify variable synthetic result batches and separate truth data.

No institution-issued documents, actual enrollment lists or credentials are
read. Synthetic reference is deterministic from test parameters, not OCR.
"""
from __future__ import annotations

import argparse
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import os
from pathlib import Path
import tempfile
from uuid import uuid4

from backend.database.import_pilot import CANDIDATE, canonical, digest, need

POLICY="synthetic-enrollment-v2"
REFERENCE_VERSION=1
GRADE_MAP={"AA":10,"AB":9,"BB":8,"BC":7,"CC":6}
POINT_GRADE={v:k for k,v in GRADE_MAP.items()}


def reference_root():
    base=Path(os.environ["LOCALAPPDATA"]) if os.name=="nt" and os.environ.get("LOCALAPPDATA") else Path.home()
    return base/".academiq-v2"/"synthetic-reference"


def validate_spec(spec):
    need(set(spec) in ({"batch","semester","rows","subjects","variant","kind"},{"batch","semester","rows","subjects","variant","kind","manual_review"}),"Invalid synthetic batch specification.")
    need("manual_review" not in spec or spec["manual_review"] is True,"Invalid manual-review setting.")
    for key,lo,hi in (("batch",1,99),("semester",1,8),("rows",2,12),("subjects",2,3),("variant",1,99)):
        need(type(spec[key]) is int and lo<=spec[key]<=hi,"Unsupported synthetic batch parameters.")
    need(spec["kind"] in ("DIGITAL","SCANNED"),"Unsupported synthetic PDF kind.")
    return spec


def reference(spec):
    """Author fixture truth independently of the PDF and extractor.

    The roster omits every third row in a six-row cycle. The publication
    proof describes the intended full values; intentionally flawed visible
    cells are generated separately below, never repaired from this truth.
    """
    validate_spec(spec)
    sem=spec["semester"]
    courses=[{"subject_code":f"ZZ{sem*100+i+1}","credits":(3,2,3)[i]} for i in range(spec["subjects"])]
    roster=[]
    publication=[]
    for i in range(1,spec["rows"]+1):
        reg=f"99{spec['batch']:02d}{i:03d}"
        mode=(i-1)%6
        marks=[]
        for j,course in enumerate(courses):
            point=10-((i+j-1)%4)
            marks.append({**course,"grade_point":point,"letter_grade":POINT_GRADE[point]})
        gp=sum(x["credits"]*x["grade_point"] for x in marks)
        sgpa=(Decimal(gp)/sum(x["credits"] for x in marks)).quantize(Decimal("0.01"),rounding=ROUND_HALF_UP)
        # Fictional independently reported CGPA, not recomputed from history.
        cgpa=Decimal("8.10")+Decimal(i%9)/10
        publication.append({"registration_no":reg,"semester":sem,"subjects":marks,
                            "gp":gp,"sgpa":str(sgpa),"cgpa":str(cgpa)})
        if mode!=2:
            roster.append({"registration_no":reg,"semester":sem,"subjects":courses})
    return {"courses":courses,"enrollment":roster,"publication":publication}


def render(spec,path):
    import pymupdf
    ref=reference(spec)
    scanned=spec["kind"]=="SCANNED"
    # The two layouts match the established table conventions. Row/subject
    # counts and semester are variable. No hidden text under masked cells.
    if scanned:
        x=[36,100,216]
        for _ in range(spec["subjects"]):
            x.extend([x[-1]+84,x[-1]+146])
        x.extend([x[-1]+87,x[-1]+178,x[-1]+288])
        top,height=68,58
        y=[top+i*height for i in range(spec["rows"]+2)]
        w,h=x[-1]+46,y[-1]+76
        font,fs="hebo",15
    else:
        x=[42,136]
        for _ in range(spec["subjects"]):
            x.extend([x[-1]+84,x[-1]+146])
        x.extend([x[-1]+78,x[-1]+156,x[-1]+234])
        top,height=86,35
        y=[top+i*height for i in range(spec["rows"]+2)]
        w,h=max(842,x[-1]+40),max(595,y[-1]+40)
        font,fs="helv",10
    with pymupdf.open() as doc:
        p=doc.new_page(width=w,height=h)
        title=f"ACADEMIQ FICTIONAL BATCH {spec['batch']} / SEMESTER {spec['semester']} / VERSION {spec['variant']}"
        if spec.get("manual_review"): title+=" / MANUAL REVIEW"
        p.insert_text((36,29),title,fontsize=13)
        p.insert_text((36,48),"Synthetic data only. Not an institution-issued result.",fontsize=10)
        header=["SL NO","REGN NO"] if scanned else ["Regn No"]
        for c in ref["courses"]:
            header.extend([c["subject_code"] if scanned else c["subject_code"][:2]+" "+c["subject_code"][2:],"("+str(c["credits"])+")"])
        header.extend(["GP","SGPA","CGPA"])
        rows=[header]
        masks=[]
        for i,r in enumerate(ref["publication"],1):
            mode=(i-1)%6
            cells=[str(i),r["registration_no"]] if scanned else [r["registration_no"]]
            for j,m in enumerate(r["subjects"]):
                cell_start=len(cells)
                if j==len(r["subjects"])-1 and mode in (4,5):
                    cells.extend(["",""])
                    if mode==5: masks.append((i,cell_start))
                else: cells.extend([str(m["grade_point"]),m["letter_grade"]])
            gp=r["gp"]-1 if mode==3 else r["gp"]
            cells.extend([str(gp),r["sgpa"],r["cgpa"]])
            rows.append(cells)
        for xx in x:p.draw_line((xx,y[0]),(xx,y[-1]),width=1.2 if scanned else .65)
        for yy in y:p.draw_line((x[0],yy),(x[-1],yy),width=1.2 if scanned else .65)
        for i,row in enumerate(rows):
            need(len(row)==len(x)-1,"Synthetic table width mismatch.")
            for j,value in enumerate(row):
                if not value: continue
                dx=(x[j]+x[j+1]-pymupdf.get_text_length(value,fontname=font,fontsize=fs))/2 if scanned else x[j]+8
                dy=(y[i]+y[i+1])/2+5 if scanned else y[i]+20
                p.insert_text((dx,dy),value,fontname=font,fontsize=fs)
        for i,j in masks:
            p.draw_rect(pymupdf.Rect(x[j]+1,y[i]+1,x[j+2]-1,y[i+1]-1),color=(0,0,0),fill=(0,0,0),width=0)
        if scanned:
            pix=p.get_pixmap(matrix=pymupdf.Matrix(3,3))
            with pymupdf.open() as scan:
                page=scan.new_page(width=w,height=h)
                page.insert_image(page.rect,stream=pix.tobytes("png"))
                scan.save(path,deflate=True)
        else:
            doc.save(path)


def generate(root,spec):
    """Create private source PDF and independent reference before extraction."""
    root.mkdir(parents=True,exist_ok=True)
    need(not root.is_symlink(),"Reference directory must not be a symlink.")
    target=root/"documents";target.mkdir(exist_ok=True)
    need(not target.is_symlink(),"Reference documents directory must not be a symlink.")
    temp=target/("new-"+uuid4().hex+".pdf")
    try:
        truth=reference(spec)
        render(spec,temp)
        sha=hashlib.sha256(temp.read_bytes()).hexdigest()
        dest=target/(sha+".pdf")
        manifest={"reference_version":REFERENCE_VERSION,"source_sha256":sha,"spec":spec,"truth":truth}
        mp=root/(sha+".json")
        need(not dest.exists() and not mp.exists(),"Unexpected repeated generated source.")
        temp.rename(dest)
        fresh=root/(uuid4().hex+".tmp")
        try:
            fresh.write_text(canonical(manifest),encoding="utf-8")
            fresh.rename(mp)
        finally:fresh.unlink(missing_ok=True)
        return dest,mp
    finally:temp.unlink(missing_ok=True)


def load_reference(root,sha,kind,source):
    """Require generated source digest and exact deterministic fixture truth."""
    from backend.api.upload_stage import file_digest
    from backend.api.upload_preflight import read_private
    p=root/(sha+".json")
    need(not root.is_symlink() and not p.is_symlink(),"Unsafe reference path.")
    blob,_=read_private(p,1024*1024)
    manifest=json.loads(blob)
    need(set(manifest)=={"reference_version","source_sha256","spec","truth"} and
         manifest["reference_version"]==REFERENCE_VERSION and manifest["source_sha256"]==sha,
         "Synthetic reference identity mismatch.")
    spec=validate_spec(manifest["spec"])
    need(kind==spec["kind"] and manifest["truth"]==reference(spec) and file_digest(source)==sha,
         "Synthetic reference did not reconcile.")
    # Compare the actual staged PDF with the known rendered synthetic source.
    # Unlike a mere confirmation checkbox, unknown arbitrary PDFs are blocked.
    import pymupdf
    with tempfile.TemporaryDirectory(prefix="AcademiQ_reference_") as d:
        expected=Path(d)/"expected.pdf"
        render(spec,expected)
        with pymupdf.open(source) as a,pymupdf.open(expected) as b:
            need(len(a)==len(b)==1,"Synthetic source coverage mismatch.")
            ap,bp=a[0],b[0]
            need(ap.rect==bp.rect and ap.rotation==bp.rotation and ap.get_text()==bp.get_text(),
                 "Synthetic source content mismatch.")
            pa,pb=ap.get_pixmap(alpha=False),bp.get_pixmap(alpha=False)
            need((pa.width,pa.height,pa.n,hashlib.sha256(pa.samples).digest())==
                 (pb.width,pb.height,pb.n,hashlib.sha256(pb.samples).digest()),"Synthetic source pixels differ.")
    return manifest


def checker(manifest):
    roster={r["registration_no"]:r for r in manifest["truth"]["enrollment"]}
    publication={r["registration_no"]:r for r in manifest["truth"]["publication"]}
    def verify(entry):
        if entry["disposition"]!=CANDIDATE:return None
        rec=entry["record"]
        reg=rec.get("registration_no")
        if reg not in roster or reg not in publication:return None
        r=roster[reg];p=publication[reg]
        if rec.get("semester")!=r["semester"] or p["semester"]!=r["semester"]:return None
        try:
            from backend.api.upload_preflight import staged_signature
            metrics,subjects=staged_signature(rec)
            expected_metrics=(Decimal(str(p["gp"])),Decimal(p["sgpa"]),Decimal(p["cgpa"]))
            expected_subjects={s["subject_code"]:(s["credits"],Decimal(s["grade_point"]),s["letter_grade"]) for s in p["subjects"]}
            enrolled={s["subject_code"]:s["credits"] for s in r["subjects"]}
            if metrics!=expected_metrics or subjects!=expected_subjects or {k:v[0] for k,v in subjects.items()}!=enrolled:
                return None
            if any(GRADE_MAP.get(v[2])!=v[1] for v in subjects.values()):return None
            return metrics,tuple(sorted((k,*v) for k,v in subjects.items()))
        except (ValueError,KeyError,TypeError,ArithmeticError):
            return None
    return verify


def staged_plan(root,stage_id,request,reference_dir=None):
    from backend.api.upload_preflight import validate_artifact,read_private
    from backend.api.upload_extract import MAX_RUN_BYTES
    from backend.api.upload_stage import file_digest
    summary,_,artifact_hash,blocked,records=validate_artifact(root,stage_id,request,include_records=True)
    manifest=load_reference(reference_dir if reference_dir is not None else reference_root(),stage_id,request.run_kind,root/(stage_id+".pdf"))
    spec=manifest["spec"]
    need(not blocked and summary.semester==spec["semester"] and summary.extracted_rows==spec["rows"],
         "Synthetic source has incomplete or mismatched row coverage.")
    folder=root/("extraction-runs" if request.run_kind=="DIGITAL" else "scan-body-runs")
    blob,sha=read_private(folder/(request.run_id+".json"),MAX_RUN_BYTES)
    need(sha==artifact_hash and file_digest(root/(stage_id+".pdf"))==stage_id,"Staged evidence changed.")
    entries=json.loads(blob)["entries"]
    allowed={r["registration_no"] for r in manifest["truth"]["publication"]}
    need([e["record"] for e in entries]==records and all(r.get("registration_no") in allowed for r in records),
         "Synthetic identities did not reconcile; review source layout before import.")
    need(len({r["registration_no"] for r in records})==len(records)==len(allowed),"Synthetic identity inventory incomplete.")
    proof_sha=digest(manifest)
    enrolled={r["registration_no"] for r in manifest["truth"]["enrollment"]}
    plan={"sha":stage_id,"semester":spec["semester"],"entries":entries,
          "proof_reasons":{r["registration_no"]:"SYNTHETIC_ENROLLMENT_UNAVAILABLE" for r in records if r["registration_no"] not in enrolled}}
    if spec.get("manual_review"):
        plan["manual_review_ids"]=[manifest["truth"]["publication"][0]["registration_no"]]
    plan["manifest"]=digest({"source":stage_id,"semester":plan["semester"],"policy":POLICY,"entries":entries,"reference_sha256":proof_sha})
    plan["key"]=digest({"source":stage_id,"semester":plan["semester"],"policy":POLICY})
    return plan,checker(manifest)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--generate",action="store_true",required=True)
    p.add_argument("--batch",type=int,default=1)
    p.add_argument("--semester",type=int,default=4)
    p.add_argument("--rows",type=int,default=6)
    p.add_argument("--subjects",type=int,default=3)
    p.add_argument("--variant",type=int,default=1)
    p.add_argument("--kind",choices=["digital","scanned"],default="digital")
    p.add_argument("--manual-review",action="store_true",help="Hold first fully verified fictional row for explicit administrator review.")
    a=p.parse_args()
    spec={"batch":a.batch,"semester":a.semester,"rows":a.rows,"subjects":a.subjects,"variant":a.variant,"kind":a.kind.upper()}
    if a.manual_review:spec["manual_review"]=True
    try:
        pdf,manifest=generate(reference_root(),spec)
        print("SYNTHETIC RESULT PDF GENERATED")
        print("Semester:",a.semester,"Rows:",a.rows,"Subjects:",a.subjects)
        print("PDF:",pdf)
        print("Independent fictional enrollment and publication reference retained locally.")
        print("No academic database accessed.")
        return 0
    except Exception as e:
        print("SYNTHETIC GENERATION STOPPED:",type(e).__name__)
        return 1


if __name__=="__main__":
    raise SystemExit(main())

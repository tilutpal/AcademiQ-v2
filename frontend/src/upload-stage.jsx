import React, {useEffect, useRef, useState} from "react";
import "./upload-stage.css";

const base = "/api/v1/admin/uploads";
const MiB = 1024 * 1024;
const mb = n => (n / MiB).toFixed(n % MiB === 0 ? 0 : 1);

const pretty = key => key.replaceAll("_"," ").toLowerCase();

function ProcessingResult({result}) {
  const kinds = ["DIGITAL", "SCANNED", "MIXED", "UNKNOWN"];
  const dispositions = [
    ["FULLY_CONSISTENT_CANDIDATE","Fully consistent candidates"],
    ["VISIBLE_GRADES_ONLY_REVIEW","Visible grades only — review"],
    ["REVIEW_REQUIRED","Review required"],
    ["HELD_BEFORE_VALIDATION","Held before validation"],
  ];
  const held = result.status !== "DIGITAL_STAGED";
  const title = result.status === "HELD_NON_DIGITAL" ? "Held for separate OCR / layout review" :
                result.status === "HELD_NO_ROWS" ? "No supported result rows extracted" : "Digital extraction staged";
  function Issues({name, counts}) {
    const items = Object.entries(counts || {});
    return <div><h3>{name}</h3>{items.length ? <dl className="extract-issues">{items.map(([k,v]) =>
      <div key={k}><dt>{pretty(k)}</dt><dd>{v}</dd></div>)}</dl> : <p className="muted">None reported</p>}</div>;
  }
  return <section className="panel" aria-live="polite">
    <div className="panel-heading"><div><h2>{title}</h2><p>Semester {result.semester} · independent staged run</p></div>
      <span className={"badge "+(held?"warn":"good")}>{held?"Held":"Staged — not approved"}</span></div>
    <div className="upload-stats"><div><small>Source pages</small><strong>{result.pages}</strong></div>
      <div><small>Extracted rows</small><strong>{result.extracted_rows}</strong></div>
      <div><small>Academic records modified</small><strong>No</strong></div></div>
    <h3>Page classification</h3><div className="extract-grid">{kinds.map(k=><div key={k}><small>{pretty(k)}</small><strong>{result.page_types[k] ?? 0}</strong></div>)}</div>
    {result.status === "HELD_NON_DIGITAL" ? <div className="notice warning">The whole document was held during classification. No OCR or grade extraction ran in this processing pass. Mixed, scanned, rotated or unclassified pages must be handled separately.</div> :
      <><h3>Extracted row dispositions</h3><div className="extract-grid">{dispositions.map(([k,label])=><div key={k}><small>{label}</small><strong>{result.dispositions[k] ?? 0}</strong></div>)}</div></>}
    <div className="extract-issue-grid"><Issues name="Extraction issues" counts={result.extraction_issue_counts}/><Issues name="Validation issues" counts={result.validation_issue_counts}/></div>
    <div className="upload-hash"><small>Processing run ID</small><code>{result.run_id}</code></div>
    <div className="notice warning">All runs require further review. These counts cover this upload only, not existing database duplicates, independent enrollment, cohort or CGPA verification. No import or approval is enabled.</div>
  </section>;
}

function CollisionPanel({request, source, kind, busy}) {
  const [checking,setChecking]=useState(false);
  const [report,setReport]=useState(null);
  const [error,setError]=useState("");
  const active=useRef(null);
  useEffect(()=>()=>active.current?.abort(),[]);
  async function audit() {
    if(checking || busy) return;
    const controller=new AbortController();
    active.current=controller;setChecking(true);setReport(null);setError("");
    try {
      const result=await request(base+"/"+source.stage_id+"/collisions",{
        method:"POST",body:{run_kind:kind,run_id:source.run_id},signal:controller.signal
      });
      if(controller.signal.aborted) return;
      if(result.stage_id!==source.stage_id || result.run_id!==source.run_id || result.run_kind!==kind ||
          result.semester!==source.semester || result.extracted_rows!==source.extracted_rows ||
          result.retained_artifact_scope!=="retained_extraction_runs_only" ||
          result.import_enabled!==false || result.academic_records_modified!==false || result.eligible_for_import!==0) {
        setError("Unexpected collision report. Do not proceed.");
      } else setReport(result);
    } catch(err) {
      if(!controller.signal.aborted) setError(err.message);
    } finally {
      if(!controller.signal.aborted) setChecking(false);
      if(active.current===controller) active.current=null;
    }
  }
  const stats=(items)=><div className="extract-grid">{items.map(([label,n])=><div key={label}><small>{label}</small><strong>{n}</strong></div>)}</div>;
  return <div className="scan-page-report">
    <div className="panel-heading"><div><h2>Review and staged-upload collisions</h2><p>Look for possible registration and semester overlaps across all assembled rows, including held rows.</p></div></div>
    <div className="actions"><button type="button" className="primary" disabled={checking || busy} onClick={audit}>{checking?"Checking pending reviews and retained runs…":"Check review and staged collisions"}</button></div>
    {error && <div className="notice error" role="alert">{error}</div>}
    {report && <div aria-live="polite">
      <div className="notice">Read-only collision audit completed; import remains disabled.</div>
      <div className="upload-stats"><div><small>Identifiable staged rows</small><strong>{report.identifiable_rows}</strong></div>
        <div><small>Identity unavailable</small><strong>{report.identity_unavailable_rows}</strong></div>
        <div><small>Eligible for import</small><strong>0</strong></div></div>
      <h3>Pending review evidence</h3>{stats([["Possible pending match rows",report.possible_pending_match_rows],["No pending identity match",report.no_pending_identity_match_rows],
        ["Distinct pending review items matched",report.matched_pending_review_items],["Pending items with incomplete identity or semester",report.pending_items_with_incomplete_identity_or_semester]])}
      <h3>Retained extraction runs</h3>{stats([["Possible other-upload match rows",report.possible_other_upload_match_rows],["No other-upload identity match",report.no_other_upload_identity_match_rows],
        ["Other matching PDF sources",report.other_matching_source_documents],["Other PDF sources checked",report.other_source_documents_checked],
        ["Other extracted runs checked",report.other_extracted_runs_checked],["Repeated same-source runs",report.repeated_same_source_runs],
        ["Same-source runs with different semester",report.same_source_other_semester_runs],["Unprocessed or empty runs",report.unprocessed_or_empty_runs],
        ["Runs with coverage review required",report.coverage_review_runs]])}
      <div className="notice warning">Possible matches are not confirmed duplicates. Only currently retained runs and identifiable pending-review evidence were checked. Unread or unstaged documents and incomplete identities can contain undetected collisions. Enrollment, cohort policy and official source verification remain outstanding.</div>
      <p className="muted">Academic records modified: No.</p>
    </div>}
  </div>;
}

function SandboxPanel({request,source,kind,busy}) {
  const [confirmed,setConfirmed]=useState(false);
  const [running,setRunning]=useState(false);
  const [result,setResult]=useState(null);
  const [error,setError]=useState("");
  const [preview,setPreview]=useState(null);
  const [reviewBusy,setReviewBusy]=useState(false);
  const [reviewError,setReviewError]=useState("");
  const [reviewMessage,setReviewMessage]=useState("");
  const [note,setNote]=useState("");
  const [inspected,setInspected]=useState(false);
  const active=useRef(null);
  useEffect(()=>()=>active.current?.abort(),[]);
  async function submit(){
    if(!confirmed || running || busy || reviewBusy)return;
    const controller=new AbortController();
    active.current=controller;setRunning(true);setResult(null);setError("");setPreview(null);setReviewMessage("");setReviewError("");
    try{
      const data=await request(base+"/"+source.stage_id+"/sandbox-import",{
        method:"POST",body:{run_id:source.run_id,run_kind:kind,confirmed_synthetic:true},signal:controller.signal
      });
      if(controller.signal.aborted)return;
      if(data.stage_id!==source.stage_id || data.run_id!==source.run_id || data.run_kind!==kind ||
         data.scope!=="synthetic_sandbox_only" || data.academic_records_modified!==false ||
         data.production_import_enabled!==false || !["COMMITTED","REPLAY"].includes(data.status) ||
         data.evidence_rows!==source.extracted_rows || data.accepted+data.reviews!==source.extracted_rows ||
         !["accepted","reviews","subjects","evidence_rows"].every(k=>Number.isInteger(data[k]) && data[k]>=0) ||
         !data.review_status_counts || !Array.isArray(data.review_rows) || data.review_rows.length!==data.reviews ||
         !data.review_rows.every(r=>Number.isInteger(r.review_id) && typeof r.registration_no==="string" && Number.isInteger(r.semester) && typeof r.disposition==="string" && ["OPEN","APPROVED","REJECTED"].includes(r.review_status) && Array.isArray(r.reasons) && r.reasons.every(v=>typeof v==="string")) ||
         !["reference_enrollment","original_fixture"].includes(data.reference_mode) ||
         !data.totals || !["source_documents","source_records","semester_results","subject_results","review_queue","review_history"].every(k=>Number.isInteger(data.totals[k]) && data.totals[k]>=0)){
        setError("Unexpected demo import response. Do not proceed.");
      }else setResult(data);
    }catch(err){
      if(!controller.signal.aborted)setError(err.message);
    }finally{
      if(!controller.signal.aborted)setRunning(false);
      if(active.current===controller)active.current=null;
    }
  }
  async function inspectRow(row){
    if(reviewBusy || running || busy)return;
    const controller=new AbortController();active.current=controller;
    setReviewBusy(true);setReviewError("");setReviewMessage("");setPreview(null);setNote("");setInspected(false);
    try{
      const data=await request(base+"/"+source.stage_id+"/sandbox-review/preview",{
        method:"POST",body:{run_id:source.run_id,run_kind:kind,confirmed_synthetic:true,review_id:row.review_id},signal:controller.signal
      });
      if(controller.signal.aborted)return;
      if(data.review_id!==row.review_id || data.scope!=="synthetic_sandbox_only" ||
         data.academic_records_modified!==false || !["APPROVE","CLOSE_DUPLICATE","NONE"].includes(data.allowed_action) ||
         !Array.isArray(data.subjects) || !Array.isArray(data.blockers) || !data.summary ||
         !/^[a-f0-9]{64}$/.test(data.state_sha256)){
        setReviewError("Unexpected review preview. No decision submitted.");
      }else setPreview(data);
    }catch(err){if(!controller.signal.aborted)setReviewError(err.message);}
    finally{if(!controller.signal.aborted)setReviewBusy(false);if(active.current===controller)active.current=null;}
  }
  async function resolveReview(){
    if(!preview || preview.allowed_action==="NONE" || !inspected || note.trim().length<5 || reviewBusy || running || busy)return;
    const controller=new AbortController();active.current=controller;
    setReviewBusy(true);setReviewError("");setReviewMessage("");
    try{
      const data=await request(base+"/"+source.stage_id+"/sandbox-review/decision",{
        method:"POST",body:{run_id:source.run_id,run_kind:kind,confirmed_synthetic:true,review_id:preview.review_id,
          decision:preview.allowed_action,expected_state:preview.state_sha256,note:note.trim(),inspected_original:true},signal:controller.signal
      });
      if(controller.signal.aborted)return;
      if(data.review_id!==preview.review_id || data.decision!==preview.allowed_action ||
         data.review_status!==(data.decision==="APPROVE"?"APPROVED":"REJECTED") ||
         data.scope!=="synthetic_sandbox_only" || data.academic_records_modified!==false ||
         data.production_import_enabled!==false || !data.totals || !data.review_status_counts ||
         !Array.isArray(data.review_rows) || data.review_rows.length!==result.reviews){
         setReviewError("Unexpected decision response. Re-run the import to refresh stored state.");
      }else{
        setResult(previous=>({...previous,totals:data.totals,review_rows:data.review_rows,review_status_counts:data.review_status_counts}));
        setReviewMessage(data.decision==="APPROVE"?"Manual approval committed to the synthetic database.":"Exact duplicate closed. Accepted result unchanged.");
        setPreview(null);setNote("");setInspected(false);
      }
    }catch(err){if(!controller.signal.aborted)setReviewError(err.message+" Refresh the review before retrying.");}
    finally{if(!controller.signal.aborted)setReviewBusy(false);if(active.current===controller)active.current=null;}
  }
  return <div className="scan-page-report">
    <div className="panel-heading"><div><h2>Synthetic import demo</h2><p>Import generated fictional PDFs into a separate MySQL database using independent synthetic enrollment and published-result references. Official academic records are never written.</p></div></div>
    <div className="notice warning">Only generated fictional test documents with matching reference data are supported. Each candidate needs proof of enrollment and matching published values. Missing or uncertain evidence goes to review.</div>
    <label className="checkbox"><input type="checkbox" checked={confirmed} disabled={running || busy || reviewBusy} onChange={e=>setConfirmed(e.target.checked)}/> I am using the fictional test PDF, not an institution-issued result.</label>
    <div className="actions"><button type="button" className="primary" disabled={!confirmed || running || busy || reviewBusy} onClick={submit}>{running?"Importing synthetic data…":"Import into demo database"}</button></div>
    {error && <div className="notice error" role="alert">{error}</div>}
    {result && <div aria-live="polite">
      <div className="notice">{result.status==="REPLAY"?"Already imported — no new rows created.":"Synthetic import committed."}</div>
      <h3>Initial import routing for this run</h3>
      <div className="upload-stats">{[["Evidence rows",result.evidence_rows],["Accepted demo semesters",result.accepted],["Demo review items",result.reviews]].map(([label,n])=><div key={label}><small>{label}</small><strong>{n}</strong></div>)}</div>
      <h3>Persistent demo database totals</h3>
      <div className="extract-grid">{[["Documents",result.totals.source_documents],["Evidence rows",result.totals.source_records],["Accepted semester results",result.totals.semester_results],["Subject results",result.totals.subject_results],["Review items (all statuses)",result.totals.review_queue],["Audit events",result.totals.review_history]].map(([label,n])=><div key={label}><small>{label}</small><strong>{n}</strong></div>)}</div>
      {result.review_rows.length>0 && <div className="scan-page-report">
        <h3>Demo review queue for this run</h3>
        <p className="muted">Inspect source evidence before approving a fully verified synthetic row or closing an exact duplicate. Missing, masked or conflicting grades cannot be approved.</p>
        <div className="extract-grid">{[["Open",result.review_status_counts.OPEN||0],["Manually approved",result.review_status_counts.APPROVED||0],["Duplicates closed",result.review_status_counts.REJECTED||0]].map(([label,n])=><div key={label}><small>{label}</small><strong>{n}</strong></div>)}</div>
        {reviewMessage && <div className="notice" role="status">{reviewMessage}</div>}
        {reviewError && <div className="notice error" role="alert">{reviewError}</div>}
        <div className="table-wrap"><table><thead><tr><th>Registration</th><th>Semester</th><th>Disposition</th><th>Review reasons</th><th>Status</th><th>Action</th></tr></thead><tbody>
          {result.review_rows.map(r=><tr key={r.review_id}><td>{r.registration_no}</td><td>{r.semester}</td><td>{pretty(r.disposition)}</td><td>{r.reasons.map(pretty).join("; ")}</td><td>{r.review_status}</td><td><button className="secondary" type="button" disabled={reviewBusy || running || busy} onClick={()=>inspectRow(r)}>Inspect {r.registration_no}</button></td></tr>)}
        </tbody></table></div>
        {preview && <div className="scan-page-report">
          <div className="panel-heading"><div><h2>Review {preview.registration_no}</h2><p>Semester {preview.semester} · Source page {preview.source_page}, row {preview.source_row} · {preview.review_status}</p></div></div>
          <div className="upload-stats">{["gp","sgpa","cgpa"].map(k=><div key={k}><small>{k.toUpperCase()} · {preview.summary[k]?.status||"Unavailable"}</small><strong>{preview.summary[k]?.value??"—"}</strong></div>)}</div>
          <div className="table-wrap"><table><thead><tr><th>Subject</th><th>Credits</th><th>Grade point</th><th>Grade</th><th>Source status</th></tr></thead><tbody>{preview.subjects.map((s,i)=><tr key={i}><td>{s.subject_code??"—"}</td><td>{s.credits??"—"}</td><td>{s.grade_point??"—"}</td><td>{s.letter_grade??"—"}</td><td>{s.status??"Unavailable"}</td></tr>)}</tbody></table></div>
          <div className="extract-grid">{[["Independent proof",preview.proof_verified?"Verified":"Not verified"],["Accepted identity matches",preview.accepted_matches],["Other pending identity matches",preview.other_pending_matches]].map(([label,n])=><div key={label}><small>{label}</small><strong>{n}</strong></div>)}</div>
          {preview.allowed_action==="NONE"?<div className="notice warning">Decision blocked: {preview.blockers.map(pretty).join("; ")||"No safe action"}. {preview.resolution_note||""}</div>:<>
            <div className="notice">{preview.allowed_action==="APPROVE"?"All independent proof and collision checks passed. You may approve the complete fictional result.":"An identical accepted result already exists. Close only the duplicate evidence; the accepted grades will not change."}</div>
            <label className="checkbox"><input type="checkbox" checked={inspected} disabled={reviewBusy} onChange={e=>setInspected(e.target.checked)}/> I compared the complete fictional row with the original PDF.</label>
            <label>Resolution note <input type="text" value={note} maxLength={500} disabled={reviewBusy} onChange={e=>setNote(e.target.value)} placeholder="Reason for this decision"/></label>
            <div className="actions"><button type="button" className="primary" disabled={!inspected || note.trim().length<5 || reviewBusy || busy} onClick={resolveReview}>{preview.allowed_action==="APPROVE"?"Approve verified result":"Close exact duplicate"}</button><button type="button" className="secondary" disabled={reviewBusy} onClick={()=>setPreview(null)}>Cancel</button></div>
          </>}
        </div>}
      </div>}
      <p className="muted">Academic records modified: No. Production import: Disabled.</p>
    </div>}
  </div>;
}

function PreflightPanel({request, source, kind, busy, collisionsEnabled, sandboxEnabled}) {
  const [checking,setChecking]=useState(false);
  const [report,setReport]=useState(null);
  const [error,setError]=useState("");
  const active=useRef(null);
  useEffect(()=>()=>active.current?.abort(),[]);
  async function compare() {
    if(checking || busy) return;
    const controller=new AbortController();
    active.current=controller;setChecking(true);setReport(null);setError("");
    try {
      const result=await request(base+"/"+source.stage_id+"/preflight",{
        method:"POST",body:{run_kind:kind,run_id:source.run_id},signal:controller.signal
      });
      if(controller.signal.aborted) return;
      if(result.stage_id!==source.stage_id || result.run_id!==source.run_id ||
          result.run_kind!==kind || result.semester!==source.semester ||
          result.comparison_scope!=="accepted_records_only" || result.import_enabled!==false ||
          result.academic_records_modified!==false || result.eligible_for_import!==0 ||
          result.extracted_rows!==source.extracted_rows) {
        setError("Unexpected preflight response. Do not proceed.");
      } else setReport(result);
    } catch(err) {
      if(!controller.signal.aborted) setError(err.message);
    } finally {
      if(!controller.signal.aborted) setChecking(false);
      if(active.current===controller) active.current=null;
    }
  }
  const outcomes=[
    ["NO_ACCEPTED_DIRECTORY_MATCH","No accepted directory match"],
    ["DIRECTORY_MATCH_NO_ACCEPTED_SEMESTER","Directory match; semester absent"],
    ["EXACT_ACCEPTED_RESULT_MATCH","Exact accepted result match"],
    ["ACCEPTED_RESULT_CONFLICT","Accepted result conflict"],
    ["SOURCE_COVERAGE_REVIEW_REQUIRED","Source coverage review required"]
  ];
  return <section className="panel">
    <div className="panel-heading"><div><h2>Import readiness — read-only preflight</h2><p>Compare fully consistent candidates with existing accepted results. All other staged rows remain held for review.</p></div></div>
    <div className="actions"><button type="button" className="primary" disabled={checking || busy} onClick={compare}>{checking?"Comparing accepted records…":"Run import preflight"}</button></div>
    {error && <div className="notice error" role="alert">{error}</div>}
    {report && <div aria-live="polite">
      <div className="notice">Accepted-record comparison completed. Production import and approval remain disabled.</div>
      <div className="upload-stats"><div><small>Fully consistent candidates</small><strong>{report.candidates}</strong></div>
        <div><small>Noncandidate rows retained for review</small><strong>{report.noncandidate_rows}</strong></div>
        <div><small>Eligible for import</small><strong>0</strong></div></div>
      <h3>Accepted-record comparison</h3><div className="extract-grid">{outcomes.map(([key,label])=><div key={key}><small>{label}</small><strong>{report.comparison_counts[key]}</strong></div>)}</div>
      <div className="notice warning">No accepted directory match does not prove a new student or enrollment. Pending-review collisions, cross-upload duplicates, cohort rules and independent enrollment have not been verified. Exact matches and conflicts must not be overwritten automatically.</div>
      <div className="upload-hash"><small>Checked run ID</small><code>{report.run_id}</code></div>
      <p className="muted">Academic records modified: No. This is a point-in-time comparison, not authorization or a stored approval.</p>
      {collisionsEnabled && <CollisionPanel request={request} source={source} kind={kind} busy={busy || checking}/>}
      {sandboxEnabled && <SandboxPanel request={request} source={source} kind={kind} busy={busy || checking}/>}
    </div>}
  </section>;
}

export default function UploadStage({request}) {
  const [status, setStatus] = useState(null);
  const [file, setFile] = useState(null);
  const [confirmed, setConfirmed] = useState(false);
  const [receipt, setReceipt] = useState(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [revision, setRevision] = useState(0);
  const [semester, setSemester] = useState("");
  const [semesterConfirmed, setSemesterConfirmed] = useState(false);
  const [processing, setProcessing] = useState(false);
  const [analysisResult, setAnalysisResult] = useState(null);
  const [processingError, setProcessingError] = useState("");
  const [scanReport, setScanReport] = useState(null);
  const [scanError, setScanError] = useState("");
  const [headersConfirmed, setHeadersConfirmed] = useState(false);
  const [bodyResult, setBodyResult] = useState(null);
  const [bodyError, setBodyError] = useState("");
  const [bodyProcessing, setBodyProcessing] = useState(false);
  const uploading = useRef(null);
  const extracting = useRef(null);
  const picker = useRef(null);

  useEffect(() => {
    const controller = new AbortController();
    setStatus(null);
    setError("");
    request(base + "/status", {signal: controller.signal})
      .then(data => { if (!controller.signal.aborted) setStatus(data); })
      .catch(err => { if (!controller.signal.aborted) setError(err.message); });
    return () => {
      controller.abort();
      uploading.current?.abort();
      extracting.current?.abort();
    };
  }, [request, revision]);

  const enabled = status?.staging_enabled === true;
  const max = status?.max_file_bytes;
  const valid = file && max && file.size > 0 && file.size <= max && /\.pdf$/i.test(file.name);
  const ready = enabled && valid && confirmed && !busy && !processing;

  function choose(next) {
    setFile(next);
    setConfirmed(false);
    setReceipt(null);
    setError("");
    setAnalysisResult(null); setScanReport(null); setScanError(""); setHeadersConfirmed(false); setBodyResult(null); setBodyError("");
    setProcessingError("");
    setSemester("");
    setSemesterConfirmed(false);
  }

  async function stage(e) {
    e.preventDefault();
    if (!ready) return;
    const controller = new AbortController();
    uploading.current = controller;
    setBusy(true);
    setReceipt(null);
    setError("");
    setAnalysisResult(null); setScanReport(null); setScanError(""); setHeadersConfirmed(false); setBodyResult(null); setBodyError("");
    setProcessingError("");
    try {
      const data = await request(base + "/stage", {
        method: "POST", rawPdf: file, signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      if (data.status !== "STAGED" || data.academic_records_modified !== false || data.extraction_started !== false) {
        setError("Unexpected staging response. Check the API before proceeding.");
        return;
      }
      setReceipt(data);
      setFile(null);
      setConfirmed(false);
      if (picker.current) picker.current.value = "";
    } catch (err) {
      if (!controller.signal.aborted) setError(err.message);
    } finally {
      if (!controller.signal.aborted) setBusy(false);
      if (uploading.current === controller) uploading.current = null;
    }
  }

  async function extract(e) {
    e.preventDefault();
    if (!status?.extraction_enabled || !receipt || !semesterConfirmed || !/^[1-8]$/.test(semester) || processing || busy) return;
    const controller = new AbortController();
    extracting.current = controller;
    setProcessing(true);
    setProcessingError("");
    setAnalysisResult(null); setScanReport(null); setScanError(""); setHeadersConfirmed(false); setBodyResult(null); setBodyError("");
    try {
      const result = await request(base + "/" + receipt.stage_id + "/extract", {
        method: "POST", body: {semester:Number(semester),confirmed_semester:true}, signal:controller.signal,
      });
      if (controller.signal.aborted) return;
      if (result.stage_id !== receipt.stage_id || result.semester !== Number(semester) ||
          result.import_enabled !== false || result.academic_records_modified !== false ||
          result.document_review_required !== true) {
        setProcessingError("Unexpected processing response. Do not proceed.");
      } else {
        setAnalysisResult(result);
      }
    } catch (err) {
      if (!controller.signal.aborted) setProcessingError(err.message);
    } finally {
      if (!controller.signal.aborted) setProcessing(false);
      if (extracting.current === controller) extracting.current = null;
    }
  }

  const scanEligible = status?.scan_headers_enabled && receipt && analysisResult?.status === "HELD_NON_DIGITAL" &&
        analysisResult.page_types?.SCANNED === analysisResult.pages && analysisResult.pages <= 5;
  async function analyzeHeaders() {
    if (!scanEligible || processing || busy) return;
    const controller = new AbortController();
    extracting.current = controller;
    setProcessing(true); setScanReport(null); setScanError(""); setHeadersConfirmed(false); setBodyResult(null); setBodyError("");
    try {
      const result = await request(base + "/" + receipt.stage_id + "/scan-headers", {
        method:"POST",body:{semester:Number(semester),confirmed_semester:true},signal:controller.signal,
      });
      if (controller.signal.aborted) return;
      if (result.stage_id !== receipt.stage_id || result.semester !== Number(semester) ||
          result.grade_ocr_started !== false || result.import_enabled !== false ||
          result.academic_records_modified !== false || result.human_review_required !== true ||
          result.pages !== receipt.pages || !Array.isArray(result.page_reports)) {
        setScanError("Unexpected header report. Do not proceed.");
      } else setScanReport(result);
    } catch (err) {
      if (!controller.signal.aborted) setScanError(err.message);
    } finally {
      if (!controller.signal.aborted) setProcessing(false);
      if (extracting.current === controller) extracting.current = null;
    }
  }
  const bodyEligible = scanEligible && status?.scan_body_enabled === true &&
        scanReport?.status === "SCAN_HEADERS_READY_FOR_REVIEW" &&
        scanReport.page_reports.every(p => p.status === "HEADER_MAPPING_CANDIDATE");
  async function processScanBody() {
    if (!bodyEligible || !headersConfirmed || processing || busy) return;
    const controller = new AbortController();
    extracting.current = controller;
    setProcessing(true); setBodyProcessing(true); setBodyResult(null); setBodyError("");
    try {
      const result = await request(base + "/" + receipt.stage_id + "/scan-body", {
        method:"POST",body:{semester:Number(semester),header_run_id:scanReport.run_id,confirmed_source_headers:true},signal:controller.signal,
      });
      if (controller.signal.aborted) return;
      if (result.stage_id !== receipt.stage_id || result.semester !== Number(semester) ||
          result.header_run_id !== scanReport.run_id || result.status !== "SCANNED_OCR_STAGED" ||
          result.import_enabled !== false || result.academic_records_modified !== false ||
          result.document_review_required !== true || result.pages !== receipt.pages) {
        setBodyError("Unexpected OCR report. Do not proceed.");
      } else setBodyResult(result);
    } catch (err) {
      if (!controller.signal.aborted) setBodyError(err.message);
    } finally {
      if (!controller.signal.aborted) {setProcessing(false);setBodyProcessing(false);}
      if (extracting.current === controller) extracting.current = null;
    }
  }
  return <>
    <div className="page-title">
      <div><h1>PDF uploads</h1><p>Stage a source document before academic extraction.</p></div>
      {status && <span className={"badge " + (enabled ? "good" : "warn")}>{enabled ? "Staging enabled" : "Staging disabled"}</span>}
    </div>
    <div className="upload-process" aria-label="Processing stages">
      <div className="current"><b>1. Stage PDF</b><small>Available</small></div>
      <div className={status?.extraction_enabled?"current":""}><b>2. Classify &amp; extract</b><small>{status?.extraction_enabled?"Digital PDFs; scans held":"Disabled"}</small></div>
      <div><b>3. Review &amp; import</b><small>Not connected</small></div>
    </div>
    <div className="panel">
      <div className="panel-heading"><div><h2>Upload source PDF</h2><p>Stage a PDF first; processing is a separate action. No academic writes occur.</p></div></div>
      {error && <div className="notice error" role="alert">{error}</div>}
      {!status && !error && <div className="loading" role="status">Checking upload service…</div>}
      {!status && error && <button className="secondary" onClick={() => setRevision(v => v + 1)}>Retry connection</button>}
      {status && !enabled && <div className="notice warning">The server has not enabled PDF staging. Ask the local administrator to enable it.</div>}
      {status && <form onSubmit={stage}>
        <div className="upload-drop">
          <label htmlFor="source-pdf">Select a PDF document</label>
          <p>Maximum {mb(max)} MB · {status.max_pages} pages · Unencrypted PDFs only</p>
          <input ref={picker} type="file" id="source-pdf" accept=".pdf,application/pdf"
                 disabled={!enabled || busy || processing} onChange={e => choose(e.target.files?.[0] ?? null)}/>
          {file && <div className="upload-selected"><strong>{file.name}</strong><span>{(file.size / 1024).toFixed(1)} KB</span></div>}
          {file && !valid && <p className="upload-invalid" role="alert">Choose a non-empty PDF within the file-size limit.</p>}
        </div>
        <label className="checkbox">
          <input type="checkbox" checked={confirmed} disabled={!enabled || busy || processing || !valid} onChange={e => setConfirmed(e.target.checked)}/>
          <span>I am authorized to process this document. I understand this will retain a local staged copy, not publish or import results.</span>
        </label>
        <div className="actions">
          <button className="primary" type="submit" disabled={!ready}>{busy ? "Inspecting and staging…" : "Stage PDF"}</button>
          <button className="secondary" type="button" disabled={busy || processing || !file} onClick={() => {choose(null); if (picker.current) picker.current.value = "";}}>Clear</button>
        </div>
        {busy && <p className="muted upload-progress" role="status">Please keep this page open until the receipt appears.</p>}
      </form>}
    </div>
    {receipt && <section className="panel upload-receipt" aria-live="polite">
      <div className="panel-heading"><div><h2>PDF staged successfully</h2><p>{receipt.duplicate ? "Identical content already staged — no second copy created." : "A local copy has been retained for future processing."}</p></div><span className="badge good">Staged</span></div>
      <div className="upload-stats"><div><small>Pages</small><strong>{receipt.pages}</strong></div><div><small>Size</small><strong>{(receipt.size_bytes / 1024).toFixed(1)} KB</strong></div><div><small>Academic records modified</small><strong>No</strong></div></div>
      <div className="upload-hash"><small>Content SHA-256 / stage ID</small><code>{receipt.stage_id}</code></div>
      <div className="notice">PDF staging is separate from extraction. Acceptance and academic totals remain unchanged.</div>
    </section>}
    {receipt && <section className="panel">
      <div className="panel-heading"><div><h2>Classify and extract staged PDF</h2><p>The existing digital parser and validation engine run against the staged copy only. Scans are held for separate header analysis.</p></div></div>
      {!status?.extraction_enabled ? <div className="notice warning">Staged extraction is disabled on the server.</div> :
       <form onSubmit={extract}>
         <div className="field extract-semester"><label htmlFor="extract-semester">Semester printed on the document</label>
          <select id="extract-semester" value={semester} disabled={processing} onChange={e=>{setSemester(e.target.value);setSemesterConfirmed(false);setAnalysisResult(null); setScanReport(null); setScanError(""); setHeadersConfirmed(false); setBodyResult(null); setBodyError("");setProcessingError("");}}><option value="">Choose semester</option>
           {Array.from({length:8},(_,i)=><option key={i+1} value={i+1}>Semester {i+1}</option>)}</select></div>
         <label className="checkbox"><input type="checkbox" checked={semesterConfirmed} disabled={!semester || processing}
              onChange={e=>{setSemesterConfirmed(e.target.checked);setAnalysisResult(null); setScanReport(null); setScanError(""); setHeadersConfirmed(false); setBodyResult(null); setBodyError("");}}/>
           <span>I verified the semester on the original PDF. I understand that extracted values are provisional and will not be imported.</span></label>
         {processingError && <div className="notice error" role="alert">{processingError}</div>}
         <div className="actions"><button type="submit" className="primary" disabled={!semester || !semesterConfirmed || processing || busy}>{processing?"Classifying and processing…":"Process staged PDF"}</button></div>
         {processing && <p className="muted upload-progress" role="status">Processing can take up to 3 minutes. Keep this page open. No academic writes occur.</p>}
       </form>}
    </section>}
    {analysisResult && <ProcessingResult result={analysisResult}/>}
    {scanEligible && <section className="panel">
      <div className="panel-heading"><div><h2>Scanned header analysis</h2><p>Detect the grid, classify cells and read header candidates only. Compare the mapping with the original PDF before any further processing.</p></div></div>
      <div className="actions"><button type="button" className="primary" disabled={processing || busy} onClick={analyzeHeaders}>Analyze scanned headers</button></div>
      {processing && !bodyProcessing && <p className="muted" role="status">Analysis may take up to 3 minutes. No grade OCR or academic writes occur in header analysis.</p>}
      {scanError && <div className="notice error" role="alert">{scanError}</div>}
      {scanReport && <div aria-live="polite">
        <div className={"notice "+(scanReport.status === "SCAN_HEADERS_READY_FOR_REVIEW" ? "" : "warning")}>
          {scanReport.status === "SCAN_HEADERS_READY_FOR_REVIEW" ? "Header mapping candidates ready for human review — not approved." : "Scanned headers held. Further layout or header review required."}
        </div>
        <div className="upload-stats"><div><small>Source pages</small><strong>{scanReport.pages}</strong></div>
          <div><small>Grade OCR in header pass</small><strong>No</strong></div><div><small>Academic records modified</small><strong>No</strong></div></div>
        {scanReport.page_reports.map(p => <div key={p.page} className="scan-page-report">
          <div className="panel-heading"><h3>Page {p.page}</h3><span className={"badge "+(p.status === "HEADER_MAPPING_CANDIDATE" ? "good" : "warn")}>{pretty(p.status)}</span></div>
          <div className="extract-grid">
            <div><small>Table rows (incl. header)</small><strong>{p.rows}</strong></div><div><small>Columns</small><strong>{p.columns}</strong></div>
            <div><small>Header candidates</small><strong>{p.header_candidate_count} / {p.columns}</strong></div><div><small>Detected cells</small><strong>{p.cells}</strong></div>
            <div><small>Masked cells</small><strong>{p.masked_cells}</strong></div><div><small>Blank candidates</small><strong>{p.blank_candidate_cells}</strong></div>
          </div>
          {p.subjects.length > 0 && <><h3>Proposed subject mapping</h3><p className="muted">Column 1: serial · 2: registration · {p.columns-2}: GP · {p.columns-1}: SGPA · {p.columns}: CGPA</p><div className="extract-grid">{p.subjects.map(subject => <div key={subject.points_column}><small>Columns {subject.points_column+1}–{subject.grade_column+1}</small><strong>{subject.course_code}</strong><small>{subject.credits} credits · points / grade</small></div>)}</div></>}
          {p.unresolved_columns.length>0 && <p className="muted">Unresolved header columns: {p.unresolved_columns.map(c=>c+1).join(", ")}</p>}
        </div>)}
        <div className="upload-hash"><small>Header analysis run ID</small><code>{scanReport.run_id}</code></div>
        <div className="notice warning">These are unverified header candidates, not enrollment or grade evidence. The header pass does not extract grades. Body OCR requires separate confirmation; no approval or import is enabled.</div>
      </div>}
    </section>}
    {bodyEligible && <section className="panel">
      <div className="panel-heading"><div><h2>Scanned body OCR</h2><p>Review every proposed header mapping against the original PDF. The system repeats header analysis and refuses a changed or unresolved mapping.</p></div></div>
      <label className="checkbox"><input type="checkbox" checked={headersConfirmed} disabled={processing || busy}
        onChange={e=>{setHeadersConfirmed(e.target.checked);setBodyResult(null);setBodyError("");}}/>
        <span>I inspected the original PDF and verified every page's registration, subject-code, credit, points, grade, GP, SGPA and CGPA column mapping. Extracted values remain provisional.</span></label>
      <div className="actions"><button className="primary" type="button" disabled={!headersConfirmed || processing || busy} onClick={processScanBody}>{bodyProcessing?"Processing scanned cells…":"Extract scanned results"}</button></div>
      {bodyProcessing && <p role="status" className="muted">OCR can take up to 4 minutes. Protected cells are not read. Keep this page open.</p>}
      {bodyError && <div role="alert" className="notice error">{bodyError}</div>}
      {bodyResult && <div aria-live="polite">
        <div className="notice">Scanned extraction staged — not approved.</div>
        <div className="upload-stats"><div><small>Assembled rows</small><strong>{bodyResult.extracted_rows}</strong></div>
          <div><small>Body cells</small><strong>{bodyResult.body_cells}</strong></div><div><small>Academic records modified</small><strong>No</strong></div></div>
        <h3>OCR cell outcomes</h3><div className="extract-grid">
          <div><small>Read candidates</small><strong>{bodyResult.ocr_counts.OCR_READ_CANDIDATE}</strong></div>
          <div><small>OCR review required</small><strong>{bodyResult.ocr_counts.OCR_REVIEW_REQUIRED}</strong></div>
          <div><small>Blocked from OCR</small><strong>{bodyResult.ocr_counts.OCR_BLOCKED}</strong></div>
          <div><small>Masked / blank candidates</small><strong>{bodyResult.masked_cells} / {bodyResult.blank_candidate_cells}</strong></div>
        </div>
        <h3>Staged row dispositions</h3><div className="extract-grid">{[
          ["FULLY_CONSISTENT_CANDIDATE","Fully consistent candidate"],["VISIBLE_GRADES_ONLY_REVIEW","Visible grades only — review"],
          ["REVIEW_REQUIRED","Review required"],["HELD_BEFORE_VALIDATION","Held before validation"]].map(([key,label])=><div key={key}><small>{label}</small><strong>{bodyResult.dispositions[key]}</strong></div>)}</div>
        <div className="extract-issue-grid">{[["Prevalidation issues",bodyResult.prevalidation_issue_counts],["Validation issues",bodyResult.validation_issue_counts]].map(([label,counts])=><div key={label}><h3>{label}</h3>{Object.keys(counts).length?<dl className="extract-issues">{Object.entries(counts).map(([code,count])=><div key={code}><dt>{pretty(code)}</dt><dd>{count}</dd></div>)}</dl>:<p className="muted">None reported</p>}</div>)}</div>
        <div className="upload-hash"><small>Body processing run ID</small><code>{bodyResult.run_id}</code></div>
        <div className="notice warning">All results require human review. Blank cells are not proof of non-enrollment. Masked values stay unavailable. No official import, enrollment verification or CGPA recomputation has occurred.</div>
      </div>}
    </section>}
    {status?.preflight_enabled && (bodyResult ?
      <PreflightPanel key={bodyResult.run_id} request={request} source={bodyResult} kind="SCANNED" busy={processing || busy} collisionsEnabled={status.collisions_enabled === true} sandboxEnabled={status.sandbox_enabled === true}/> :
      analysisResult?.status === "DIGITAL_STAGED" &&
      <PreflightPanel key={analysisResult.run_id} request={request} source={analysisResult} kind="DIGITAL" busy={processing || busy} collisionsEnabled={status.collisions_enabled === true} sandboxEnabled={status.sandbox_enabled === true}/>)}
    <section className="panel">
      <div className="panel-heading"><h2>Staging safeguards</h2></div>
      <ul className="upload-safeguards"><li>Administrator access and institution scope required.</li><li>Content-based deduplication; original filenames are not retained by the server.</li><li>Files retained outside the project repository, within this computer's user directory.</li><li>Pending and accepted academic records are untouched.</li></ul>
    </section>
  </>;
}

# AcademiQ v2

**Reliable, evidence-led academic result processing**

AcademiQ is an academic records automation prototype built with Python, FastAPI,
React and MySQL. Its aim is to extract semester results from digital and scanned
PDFs, validate the extracted records, and route uncertain evidence for human
review instead of guessing missing grades.

The project was designed around a single institution, with gradual expansion
to other institutions as a future goal. It is a local-development prototype,
not an official academic records service.

## Problem

Institutional result PDFs may contain complex tables, optional-subject blanks,
masked or withheld grades, scanning artifacts and inconsistent layouts.
Simply converting a PDF to a table can produce incorrect academic records.
AcademiQ separates source evidence from validated results, so an uncertain
extraction does not silently become a confirmed grade.

## Features

- Digital PDF parsing and scanned-table OCR; page classification and table
  reconstruction.
- Human inspection of proposed scanned-header mappings before body extraction.
- Explicit treatment of blank, masked and unconfirmed values.
- Grade-point and credit-weighted SGPA consistency validation.
- MySQL-backed accepted results, source evidence, review queue and audit history.
- Authenticated administrator workspace with student search, semester result
  views, aggregate coverage, review evidence and PDF staging.
- Content-hash staging and duplicate/collision preflight.
- A separate persistent synthetic import database supporting automatic acceptance
  of fully verified fictional results, controlled manual approval, exact
  duplicate closure, idempotent replay and transactional audit history.

## Architecture

```mermaid
flowchart TD
    A[Result PDF] --> B[Staging and content hashing]
    B --> C{Document type}
    C -->|Digital| D[Digital extraction]
    C -->|Scanned| E[Header mapping and OCR]
    C -->|Mixed or unresolved| F[Hold for layout review]
    D --> G[Provisional structured evidence]
    E --> G
    G --> H[Academic validation]
    H --> I[Read-only identity and collision preflight]
    I --> J{Supported fictional source verified?}
    J -->|No| F2[No import]
    J -->|Yes| Q{Enrollment and result proof; no collision?}
    Q -->|Eligible and not held| K[Synthetic accepted results]
    Q -->|Uncertain, held or collision| L[Synthetic review queue]
    L --> M[Controlled review decision]
    M -->|Verified approval| K
    M -->|Exact duplicate| N[Close duplicate evidence]
    K --> O[Separate demo MySQL database and audit]
    N --> O
```

The historical academic dataset is accessed through separate authenticated,
institution-scoped read views. New real-world imports and academic approvals
are deliberately disabled. Synthetic demo data never becomes part of the
historical academic dataset.

## Technology

| Layer | Technology |
| --- | --- |
| Backend | Python, FastAPI, Uvicorn |
| PDF processing | Digital parsing, table reconstruction, OpenCV, OCR |
| Data layer | MySQL, mysql-connector-python |
| Frontend | React, Vite |
| Verification | Synthetic fixtures, isolated transaction tests, API and UI checks |

## Local operation (existing configured workspace)

Prerequisites: the configured Python virtual environment, project dependencies,
local MySQL schemas and least-privilege accounts, and Node.js/npm. Vite in the
current frontend declares Node.js ^20.19.0 or >=22.12.0.

Run the backend from the project root in Windows PowerShell:

```powershell
.\.venv\Scripts\python.exe -m backend.api.main --enable-upload-staging --enable-upload-extraction --enable-scan-headers --enable-scan-body --enable-upload-preflight --enable-upload-collisions --enable-import-demo
```

Enter the existing API, authentication, review and demo database passwords
only at local prompts. Do not use root for routine service connections.

Run the frontend in a second terminal:

```powershell
cd frontend
npm.cmd run dev
```

Local frontend: http://127.0.0.1:5173  
Local API documentation: http://127.0.0.1:8000/docs

These instructions resume a configured development environment. A fresh
installation requires documented database migrations/provisioning and a
source-only dependency manifest; the complete clean-machine setup has not
been validated independently.

## Demonstration

Use generated fictional PDFs only for the import and approval demonstration.

1. Generate a supported synthetic test publication with the reference fixture
   generator.
2. Stage the PDF and select its semester.
3. Process the digital publication, or inspect and confirm the scanned header
   mapping before extracting the body.
4. Review validation and read-only import preflight.
5. Import only an eligible synthetic source into the isolated demo database.
6. Inspect a review row; approve only independently verified fictional evidence,
   or close an exact duplicate without changing accepted grades.

## Verification

The development process exercised PDF extraction and staged evidence,
grade-point/SGPA checks, authorization guards, missing enrollment blocking,
duplicate handling, same-source replay, transactional rollback, audit events,
manual approval, and duplicate closure. The React production build was also
checked. The local MySQL and browser integration checks were reported as
successful by the project operator.

Record coverage is not extraction accuracy. Arithmetic agreement does not
prove enrollment, identity, publication authenticity or OCR correctness.
The project does not claim universal PDF compatibility or independent
production security certification.

## Data safety

No institutional PDFs, identifiable student records, database dumps,
credentials, session tokens, upload artifacts, or real-result screenshots
belong in a public project repository. Use synthetic fixtures for demonstrations.

## Current scope and future direction

The local prototype is feature-complete for the demonstrated staged ingestion,
review and fictional import flow. Production operation requires authorized
official data and enrollment references, verified cohort-specific academic
policies, controlled review/approval processes, privacy and security review,
and operational safeguards. General real-data imports and official result
approval remain disabled.

Future enhancements include grade cards, revised grade cards, backlog-aware
CGPA updates, broader layout support and multi-institution deployment.

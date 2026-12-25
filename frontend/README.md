# AcademiQ v2 — Local React frontend

Step 88 extends the existing AcademiQ backend with a local React interface.
It does not install or modify the Python backend, database schema, or academic records.

## Run on Windows

1. Install a supported Node.js version if needed (Node 22.12+ or a supported newer LTS; the package engine also permits Node 20.19+ within the 20 release line).
2. Extract the ZIP into the project root `C:\AcademiQ-v2` so that `frontend\package.json` exists. If a frontend directory already exists, back it up first.
3. Keep the current FastAPI server running at `http://127.0.0.1:8000`. If it is stopped, run `.\.venv\Scripts\python.exe -m backend.api.main` from the project root and enter the requested database passwords in the terminal.
4. In a separate VS Code PowerShell terminal:
   ```powershell
   cd C:\AcademiQ-v2\frontend
   node --version
   npm.cmd ci
   npm.cmd run dev
   ```
5. Open `http://127.0.0.1:5173/` and sign in with your **application** account, not a database account.

The Vite development server proxies API requests to the loopback-only FastAPI server. No CORS changes or database secrets in browser code are necessary.

## What is included

- Admin dashboard, student directory search and accepted semester/subject results.
- Student sign-in and own accepted results.
- Review queue, filters, source metadata, extraction evidence and history.
- Provisional correction editor and preview. Hidden/unknown rows cannot be classified as enrolled or non-enrolled. Source inspection must be performed independently with the original PDF. The UI does not provide PDF viewing.
- Provisional save is disabled unless the backend explicitly enables draft writes; saved drafts do not become academic grades. Approval remains disabled.
- No upload, grade-card export, revised/backlog grade processing, or CGPA recalculation yet.

The interface displays reported CGPA values; it does not reconstruct missing grades or independently verify all academic policies. Access to records is still controlled by the existing FastAPI backend. Sessions are held in memory; a refresh requires sign-in. Do not expose this local prototype on the network or use actual student data without institutional authorization. Keep passwords and student records out of commits and screenshots.

## Production build check

```powershell
npm.cmd run build
```

Use the development server above for this step. The generated build alone is not a hardened deployment.

## Stop

Press Ctrl+C in the frontend terminal to stop only Vite. The backend runs separately.

# Deadlines E2B templates

`nyc-eval.Dockerfile` supplies the runtime for verification and synthetic replay.
`nyc-pdf.Dockerfile` adds DejaVu Sans for English and Spanish and Noto Sans CJK
for simplified and traditional Chinese. Both pin the official Linux amd64
Python 3.12.16 image by digest. The PDF build checks the Debian font downloads
against published SHA-256 hashes and keeps the license files. The current
packet renderer and approved copy support English. Installing the fonts makes
them available for future multilingual rendering and content review.

The templates run jobs as `deadlines` (UID 10001) and check that Python's
resource limits and writable `/tmp` are available. They copy no build-context
files and start no application service. The host uploads its fixed source and
bounded inputs to each fresh job. Keep the E2B templates private and configure
no attached secrets, IAM identities, MCP servers, or shared volumes. The
runtime adapter sets outbound internet and public ingress off on every job.
Only the image and dependencies need to be fetched during template builds.

## Offline check

Install the pinned host SDK with `python -m pip install e2b==2.67.1`.
Run this Python snippet from the repository root. Parsing the definitions
requires no E2B key, creates no templates, and starts no sandboxes.

```python
from pathlib import Path
from e2b import Template

root = Path("modules/deadlines/e2b_templates").resolve()
for role in ("nyc-eval", "nyc-pdf"):
    source = (root / f"{role}.Dockerfile").read_text(encoding="ascii")
    Template(file_context_path=str(root)).from_dockerfile(source)
    print(f"Parsed {role}")
```

## Build and smoke test after owner approval

Use the approved E2B project and budget. On Windows, start a new shell after
saving `E2B_API_KEY` as a user variable, or load it into the current process
with `$env:E2B_API_KEY = [Environment]::GetEnvironmentVariable('E2B_API_KEY', 'User')`.
The SDK reads the key on the host. Build each role once under `deadlines-v1`
using the same imports and `root` from the offline check.

```python
for role in ("nyc-eval", "nyc-pdf"):
    name = f"{role}:deadlines-v1"
    source = (root / f"{role}.Dockerfile").read_text(encoding="ascii")
    template = Template(file_context_path=str(root)).from_dockerfile(source)
    result = Template.build(template, name, cpu_count=2, memory_mb=1024)
    print(name, result.template_id, result.build_id)
```

Record each build ID with the reviewed source revision. Use a new version tag
for later builds so the recorded tag keeps pointing to the approved build.
Set the runtime selectors to the versioned names and run the existing smoke
test only when cost and project scope are approved.

```powershell
$env:NYC_DEADLINES_E2B_EVAL_TEMPLATE = 'nyc-eval:deadlines-v1'
$env:NYC_DEADLINES_E2B_PDF_TEMPLATE = 'nyc-pdf:deadlines-v1'
python modules/deadlines/sandbox_adapter.py --live-smoke
```

The four-job smoke test checks a synthetic verification, the labelled
synthetic replay, and exact bytes for both English PDFs. Review the lifecycle
log for the expected templates, sandbox IDs, cleanup timestamps, and results
before enabling the integration.

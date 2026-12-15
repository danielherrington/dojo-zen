"""DAN-478: a deploy that can't run must fail visibly, never pass as a green skip."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"
RUNTIME_SA = "dojo-zen-run@herrington-ai-site.iam.gserviceaccount.com"


def _step(src: str, name: str) -> str:
    start = src.index(f"- name: {name}")
    nxt = src.find("\n      - name:", start + 1)
    return src[start:nxt if nxt != -1 else len(src)]


def test_missing_wif_config_fails_the_job():
    check = _step(WORKFLOW.read_text(), "Check for Workload Identity config")
    assert "exit 1" in check and "::error" in check
    assert "has_creds" not in WORKFLOW.read_text()  # no step may quietly skip on missing config


def test_deploy_stays_keyless_and_gated():
    src = WORKFLOW.read_text()
    assert "workload_identity_provider: ${{ vars.GCP_WIF_PROVIDER }}" in src
    assert not re.search(r"credentials_json|GCP_SA_KEY", src)
    assert "environment: production" in src and "needs: test" in src


def test_deploy_never_touches_scheduler_or_the_cron_secret():
    src = WORKFLOW.read_text()
    assert "gcloud scheduler" not in src and "secrets.CRON_SECRET" not in src


def test_every_deploy_path_uses_the_least_privilege_runtime_account():
    """DAN-697: the default compute account has project-wide Editor; no deploy may fall back to it."""
    for path in (WORKFLOW, ROOT / "scripts" / "deploy.sh"):
        src = path.read_text()
        assert re.search(rf'^\s*RUNTIME_SA[:=]\s*"?{re.escape(RUNTIME_SA)}"?$', src, re.M), path.name
        deploys = re.findall(r"gcloud run deploy (?:.*\\\n)+.*", src)
        assert deploys and all('--service-account "$RUNTIME_SA"' in d for d in deploys), path.name
    for doc in (ROOT / "HANDOFF.md", ROOT / ".agents/skills/dojo-cloud-deploy-and-dns/SKILL.md"):
        deploys = re.findall(r"gcloud run deploy dojo-zen (?:.*\\\n)+.*", doc.read_text())
        assert deploys and all(f"--service-account {RUNTIME_SA}" in d for d in deploys), doc.name


def test_no_script_grants_secrets_to_the_default_compute_account():
    for path in (ROOT / "scripts").iterdir():
        if path.suffix in {".py", ".sh"}:
            assert "compute@developer" not in path.read_text(), path.name

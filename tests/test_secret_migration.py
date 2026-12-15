"""Plan/transform logic for scripts/move_secrets_to_secret_manager.py (no gcloud calls)."""

import importlib.util
import json
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "move_secrets_to_secret_manager.py"
spec = importlib.util.spec_from_file_location("move_secrets", SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def _service():
    return {
        "spec": {"template": {
            "metadata": {"name": "dojo-zen-00032-qx8"},
            "spec": {"serviceAccountName": "sa@test", "containers": [{"env": [
                {"name": "DOJO_ACCESS_TOKEN", "value": "tok-value"},
                {"name": "CRON_SECRET", "valueFrom": {"secretKeyRef": {"name": "dojo-zen-cron-secret", "key": "latest"}}},
                {"name": "REQUIRE_AUTH", "value": "true"},
                {"name": "GEMINI_API_KEY", "value": "gem-value"},
            ]}]},
        }},
        "status": {"url": "https://x"},
    }


def test_plan_lists_only_plain_secret_values():
    assert mod.plan(_service()) == ["DOJO_ACCESS_TOKEN", "GEMINI_API_KEY"]


def test_swap_is_one_spec_with_refs_and_no_values():
    out = mod.to_secret_refs(_service(), ["DOJO_ACCESS_TOKEN", "GEMINI_API_KEY"])
    env = {e["name"]: e for e in out["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["DOJO_ACCESS_TOKEN"] == {"name": "DOJO_ACCESS_TOKEN", "valueFrom": {
        "secretKeyRef": {"name": "dojo-access-token", "key": "latest"}}}
    assert env["REQUIRE_AUTH"]["value"] == "true"  # non-secret config untouched
    text = json.dumps(out)
    assert "tok-value" not in text and "gem-value" not in text
    assert "status" not in out and "name" not in out["spec"]["template"]["metadata"]
    assert mod.plan(out) == []


def test_original_is_not_mutated():
    svc = _service()
    mod.to_secret_refs(svc, ["DOJO_ACCESS_TOKEN"])
    assert svc["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"] == "tok-value"


def test_new_secret_ids_follow_service_prefix():
    assert mod.secret_id("GEMINI_API_KEY") == "dojo-zen-gemini-api-key"


PERSONAL = {
    "FAMILY_PHONE_NUMBERS": "dojo-zen-family-phone-numbers",
    "EMAIL_TO": "dojo-zen-email-to",
    "EMAIL_FROM": "dojo-zen-email-from",
    "DOJO_EMAIL": "dojo-zen-dojo-email",
    "SMTP_USER": "dojo-zen-smtp-user",
    "FAMILY_SCHOOLS": "dojo-zen-family-schools",
}


def test_personal_settings_move_to_secrets():
    """DAN-699: contact details and schools must not be readable from the service config."""
    svc = _service()
    env = svc["spec"]["template"]["spec"]["containers"][0]["env"]
    env[:] = [{"name": n, "value": f"private-{n}"} for n in PERSONAL] + [{"name": "SMTP_HOST", "value": "smtp.test"}]
    names = mod.plan(svc)
    assert names == list(PERSONAL)
    out = mod.to_secret_refs(svc, names)
    refs = {e["name"]: e.get("valueFrom", {}).get("secretKeyRef", {}).get("name")
            for e in out["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert refs == {**PERSONAL, "SMTP_HOST": None}
    assert "private-" not in json.dumps(out)


def _run_main(monkeypatch, capsys, *argv):
    """Run main() against a fake gcloud; returns (exit code, stdout, calls)."""
    svc = _service()
    svc["spec"]["template"]["spec"]["containers"][0]["env"] = [{"name": n, "value": f"private-{n}"} for n in PERSONAL]
    live, calls = {"svc": svc}, []

    def fake(*args, data=None, check=True):
        calls.append((args, data))
        if args[:3] == ("run", "services", "replace"):
            live["svc"] = json.loads(Path(args[3]).read_text())
        return mod.subprocess.CompletedProcess(args, 1 if args[1] == "describe" else 0, json.dumps(live["svc"]), "")

    monkeypatch.setattr(mod, "_gcloud", fake)
    monkeypatch.setattr(mod.sys, "argv", ["move", *argv])
    return mod.main(), capsys.readouterr().out, calls


def test_dry_run_changes_nothing_and_prints_no_values(monkeypatch, capsys):
    code, out, calls = _run_main(monkeypatch, capsys)
    assert code == 0 and "private-" not in out and "dojo-zen-email-to" in out
    assert [args[:3] for args, _ in calls] == [("run", "services", "describe")]


def test_apply_grants_the_live_runtime_account_and_never_prints_values(monkeypatch, capsys):
    code, out, calls = _run_main(monkeypatch, capsys, "--apply")
    assert code == 0 and "private-" not in out
    granted = {args[2] for args, _ in calls if args[1] == "add-iam-policy-binding" and "serviceAccount:sa@test" in args}
    assert granted == set(PERSONAL.values())
    assert all("private-" not in " ".join(args) for args, _ in calls)  # values go by stdin only
    stored = {args[3]: data for args, data in calls if args[1:3] == ("versions", "add")}
    assert stored == {sid: f"private-{n}" for n, sid in PERSONAL.items()}
    assert sum(args[:3] == ("run", "services", "replace") for args, _ in calls) == 1

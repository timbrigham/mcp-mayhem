"""`backup-export`: the registry and its audit log leave the machine only as a CONSISTENT pair.

Added 2026-12-15: a restore drill found the registry had no off-machine copy at all.
"""
import hashlib
import json

from core import cli


def _pair(tmp_path, registry=b'{"declarations": []}\n', resulting=None):
    data = tmp_path / "registry.json"
    data.write_bytes(registry)
    sha = resulting or hashlib.sha256(registry).hexdigest()
    (tmp_path / "registry.json.audit.jsonl").write_text(
        json.dumps({"op": "seal", "resulting_sha256": sha}) + "\n", encoding="utf-8")
    return data


def test_a_consistent_pair_is_copied_and_reported(tmp_path, capsys):
    data = _pair(tmp_path)
    dest = tmp_path / "backup"
    assert cli.main(["--data", str(data), "backup-export", "--dest", str(dest)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["sha256"] == hashlib.sha256(data.read_bytes()).hexdigest()
    assert out["records"] == 1
    assert (dest / "registry.json").read_bytes() == data.read_bytes()
    assert (dest / "registry.json.audit.jsonl").read_bytes() == \
        (tmp_path / "registry.json.audit.jsonl").read_bytes()


def test_a_registry_the_audit_does_not_describe_is_not_copied(tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    data = _pair(tmp_path, resulting="0" * 64)
    dest = tmp_path / "backup"
    assert cli.main(["--data", str(data), "backup-export", "--dest", str(dest)]) == 3
    assert not (dest / "registry.json").exists()


def test_an_unmanaged_registry_is_refused(tmp_path):
    data = tmp_path / "registry.json"
    data.write_bytes(b"{}")
    (tmp_path / "registry.json.audit.jsonl").write_bytes(b"")
    assert cli.main(["--data", str(data), "backup-export", "--dest", str(tmp_path / "b")]) == 1

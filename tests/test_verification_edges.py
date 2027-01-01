"""Signature, tamper, checkpoint, and export verification across valid and invalid ledgers."""

# Pytest injects fixtures by matching test argument names to fixture names.
# pylint: disable=redefined-outer-name

import copy
import hashlib
import json
import stat
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

from epistemic_ledger import cli
from epistemic_ledger.bundle import build_bundle, export_path, load_bundle, verify_bundle_document
from epistemic_ledger.ledger import (
    GENESIS_HASH,
    Ledger,
    LedgerError,
    canonical_bytes,
    entry_hash,
    read_entries,
)
from epistemic_ledger.merkle import merkle_root
from epistemic_ledger.protocol import (
    append_error,
    checkpoint_payload,
    verify_entries,
    verify_protocol,
)
from epistemic_ledger.signing import (
    load_signer,
    signable_bytes,
    signature_error,
    signer_from_seed,
    write_signer,
)
from tests.support import ticking_clock

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "why-is-the-sky-blue.jsonl"
# Public, deterministic test material only.
ALICE = signer_from_seed(b"\x03" * 32)
BOB = signer_from_seed(b"\x04" * 32)


def checkpoint(ledger, session):
    """Append a checkpoint over every earlier entry of one session."""
    own = [entry for entry in read_entries(ledger.path) if entry["session_id"] == session]
    return ledger.append(step="checkpoint", session_id=session, payload=checkpoint_payload(own))


def make_ledger(path, signer=ALICE):
    """Copy the public sample into a new ledger and add a checkpoint."""
    ledger = Ledger(path, clock=ticking_clock(), signer=signer, checker=append_error)
    for entry in read_entries(EXAMPLE):
        ledger.append(step=entry["step"], session_id="s", payload=copy.deepcopy(entry["payload"]))
    checkpoint(ledger, "s")
    return ledger


@pytest.fixture
def ledger(tmp_path):
    """A signed, checkpointed ledger."""
    return make_ledger(tmp_path / "signed.jsonl")


@pytest.fixture
def entries(ledger):
    """Signed entries including the checkpoint."""
    return read_entries(ledger.path)


def save(path, items):
    """Write entries without changing them."""
    path.write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in items),
        encoding="utf-8",
    )
    return str(path)


def rechain(items, *, resign=None, renumber=False):
    """Rebuild every link and hash, keeping or replacing signatures as requested."""
    result = copy.deepcopy(items)
    previous = GENESIS_HASH
    for index, item in enumerate(result):
        if renumber:
            item["index"] = index
        item["prev_hash"] = previous
        if resign is not None and "signer" in item:
            item["signer"] = resign.public_hex
            item["signature"] = resign.sign(signable_bytes(item))
        item["hash"] = entry_hash(item)
        previous = item["hash"]
    return result


def assert_rejected(tmp_path, items, *, index=None, reason=None):
    """Both file and in-memory verification reject the same entries."""
    path = save(tmp_path / "modified.jsonl", items)
    for report in (verify_protocol(path), verify_entries(items, label="memory")):
        assert not report.ok
        if index is not None:
            assert report.failure_index == index, report
        if reason is not None:
            assert report.reason is not None and reason in report.reason, report
    assert not verify_bundle_document(build_bundle(items)).ok
    with pytest.raises(LedgerError):
        export_path(path)


def test_signatures_verify_with_independent_ed25519(entries):
    """Every signature is independently verifiable and excludes only hash and signature."""
    public = ed25519.Ed25519PublicKey.from_public_bytes(bytes.fromhex(ALICE.public_hex))
    for entry in entries:
        body = {key: value for key, value in entry.items() if key not in ("hash", "signature")}
        public.verify(bytes.fromhex(entry["signature"]), canonical_bytes(body))
        assert signature_error(entry) is None
    reordered = dict(reversed(list(entries[0].items())))
    assert signature_error(reordered) is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("timestamp", "2026-11-22T12:00:00+00:00"),
        ("session_id", "another-session"),
        ("version", "2.0"),
        ("index", 3),
        ("prev_hash", "11" * 32),
        ("hash_alg", "sha512"),
        ("step", "answer"),
        ("payload", {"question": "changed", "provider": "mock", "model": "mock"}),
    ],
)
def test_every_signed_field_is_bound(entries, field, value):
    """Changing any signed field invalidates the signature itself."""
    entry = copy.deepcopy(entries[0])
    entry[field] = value
    assert signature_error(entry) == "signature does not verify for the stated signer"


@pytest.mark.parametrize("field", ["signer", "signature"])
@pytest.mark.parametrize(
    "value",
    [
        None, "", "zz", 12, [], {},
        "00" * 31, "00" * 63, "00" * 65, "AB" * 64, "00" * 64,
    ],
)
def test_malformed_signature_fields_are_rejected(tmp_path, entries, field, value):
    """Malformed or incorrect cryptographic fields fail even with valid replacement hashes."""
    entries = copy.deepcopy(entries)
    entries[-1][field] = value
    assert_rejected(tmp_path, rechain(entries), index=len(entries) - 1)
    assert signature_error(entries[-1]) is not None


@pytest.mark.parametrize("missing", ["signer", "signature"])
def test_partial_signature_pair_is_rejected(tmp_path, entries, missing):
    """A signer without a signature, or a signature without a signer, is invalid."""
    entries = copy.deepcopy(entries)
    del entries[-1][missing]
    assert_rejected(tmp_path, rechain(entries), index=len(entries) - 1, reason="schema")


@pytest.mark.parametrize("position", [0, 2, 5, 6])
def test_wrong_key_and_copied_signature_are_rejected(tmp_path, entries, position):
    """Neither another public key nor a signature copied from another entry verifies."""
    wrong_key = copy.deepcopy(entries)
    wrong_key[position]["signer"] = BOB.public_hex
    assert_rejected(tmp_path, rechain(wrong_key), index=position, reason="signature does not")

    other_signature = copy.deepcopy(entries)
    other_signature[position]["signature"] = entries[(position + 1) % len(entries)]["signature"]
    assert_rejected(
        tmp_path, rechain(other_signature), index=position, reason="signature does not"
    )

    forged = copy.deepcopy(entries)
    body = {key: value for key, value in forged[position].items()
            if key not in ("hash", "signature")}
    body["signer"] = BOB.public_hex
    forged[position]["signature"] = BOB.sign(canonical_bytes(body))
    assert_rejected(tmp_path, rechain(forged), index=position, reason="signature does not")


@pytest.mark.parametrize("position", [0, 1, 2, 3, 4, 5, 6])
def test_stripped_signature_changes_hash_and_breaks_following_link(tmp_path, entries, position):
    """Removing both signature fields is visible in the original hash chain."""
    altered = copy.deepcopy(entries)
    del altered[position]["signer"]
    del altered[position]["signature"]
    assert_rejected(tmp_path, altered, index=position, reason="stored hash")
    altered[position]["hash"] = entry_hash(altered[position])
    if position + 1 < len(entries):
        assert_rejected(tmp_path, altered, index=position + 1, reason="prev_hash")


def test_unsigned_and_mixed_signers_remain_supported(tmp_path):
    """Protocol 1.0 permits unsigned entries and records multiple signers in order."""
    path = tmp_path / "mixed.jsonl"
    make_ledger(path, signer=None)
    clock = ticking_clock()
    for signer in (BOB, ALICE, BOB, None):
        checkpoint(Ledger(path, clock=clock, signer=signer, checker=append_error), "s")
    assert verify_protocol(str(path)).ok
    bundle = export_path(str(path))
    assert bundle["signers"] == [BOB.public_hex, ALICE.public_hex]
    assert len(bundle["merkle_roots"]) == 5
    assert verify_bundle_document(bundle).ok


@pytest.mark.parametrize("position", [0, 1, 2, 3, 4, 5, 6])
def test_content_tampering_at_every_position(tmp_path, entries, position):
    """A content change fails its hash, and recomputing the whole chain cannot fix signatures."""
    altered = copy.deepcopy(entries)
    altered[position]["timestamp"] = "2027-01-01T00:00:00+00:00"
    assert_rejected(tmp_path, altered, index=position, reason="stored hash")
    assert_rejected(
        tmp_path, rechain(altered), index=position, reason="signature does not verify"
    )


@pytest.mark.parametrize("operation", ["delete-first", "delete-middle", "swap", "duplicate"])
def test_structural_tampering(tmp_path, entries, operation):
    """Deleting, reordering, and duplicating records breaks the chain."""
    altered = copy.deepcopy(entries)
    if operation == "delete-first":
        del altered[0]
    elif operation == "delete-middle":
        del altered[2]
    elif operation == "swap":
        altered[2], altered[3] = altered[3], altered[2]
    else:
        altered.insert(2, copy.deepcopy(altered[2]))
    assert_rejected(tmp_path, altered)
    assert_rejected(tmp_path, rechain(altered, renumber=True))


def test_truncated_bundle_keeps_original_head(entries):
    """Removing the tail is detected while the bundle retains the original head."""
    for length in range(len(entries)):
        document = build_bundle(entries)
        document["entries"] = document["entries"][:length]
        report = verify_bundle_document(document)
        assert not report.ok


def test_key_files_round_trip_and_reject_bad_keys(tmp_path):
    """Stored keys are owner-only and unusable key files raise a ledger error."""
    path = tmp_path / "nested" / "signing.key"
    write_signer(path, ALICE)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert load_signer(path).public_hex == ALICE.public_hex
    path.chmod(0o644)
    write_signer(path, BOB)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert load_signer(path).public_hex == BOB.public_hex

    other = tmp_path / "other.key"
    other.write_bytes(
        ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    bad = tmp_path / "bad.key"
    bad.write_text("not a key", encoding="utf-8")
    for candidate in (other, bad, tmp_path / "missing.key"):
        with pytest.raises(LedgerError):
            load_signer(candidate)
    for size in (0, 31, 33):
        with pytest.raises(LedgerError):
            signer_from_seed(b"\x00" * size)


@pytest.mark.parametrize("count", list(range(1, 18)))
def test_merkle_trees_of_different_sizes(count):
    """Iterative roots agree with a small level-by-level reference, and order matters."""
    leaves = [hashlib.sha256(str(index).encode()).hexdigest() for index in range(count)]
    level = [bytes.fromhex(item) for item in leaves]
    while len(level) > 1:
        following = []
        for index in range(0, len(level), 2):
            right = level[index + 1] if index + 1 < len(level) else level[index]
            following.append(hashlib.sha256(level[index] + right).digest())
        level = following
    assert merkle_root(leaves) == level[0].hex()
    changed = list(leaves)
    changed[-1] = hashlib.sha256(b"changed").hexdigest()
    assert merkle_root(changed) != merkle_root(leaves)
    if count > 1:
        swapped = list(leaves)
        swapped[0], swapped[1] = swapped[1], swapped[0]
        assert merkle_root(swapped) != merkle_root(leaves)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("algorithm", "merkle-sha512-v1"),
        ("root", "ab" * 32),
        ("root", "AB" * 32),
        ("leaf_count", 0),
        ("leaf_count", 5),
        ("leaf_count", 7),
        ("leaf_count", -1),
        ("leaf_count", True),
        ("first_index", 1),
        ("last_index", 4),
        ("last_index", 6),
        ("last_index", None),
    ],
)
def test_checkpoint_fields_must_match(tmp_path, entries, field, value):
    """A correctly signed checkpoint is still rejected when its contents are wrong."""
    altered = copy.deepcopy(entries)
    altered[-1]["payload"][field] = value
    assert_rejected(tmp_path, rechain(altered, resign=ALICE), index=len(entries) - 1)


@pytest.mark.parametrize("field", ["algorithm", "root", "leaf_count", "first_index", "last_index"])
def test_checkpoint_requires_every_field(tmp_path, entries, field):
    """No checkpoint field may be omitted."""
    altered = copy.deepcopy(entries)
    del altered[-1]["payload"][field]
    assert_rejected(
        tmp_path, rechain(altered, resign=ALICE), index=len(entries) - 1, reason="schema"
    )


@pytest.mark.parametrize("prefix", [0, 1, 2, 3, 5])
def test_checkpoint_before_answer_is_rejected(tmp_path, entries, prefix):
    """Checkpoints are allowed only after the session has an answer."""
    altered = copy.deepcopy(entries[:prefix])
    candidate = copy.deepcopy(entries[-1])
    if altered:
        candidate["payload"] = checkpoint_payload(altered)
    altered.append(candidate)
    assert_rejected(
        tmp_path, rechain(altered, resign=ALICE, renumber=True),
        index=prefix, reason="not allowed",
    )
    with pytest.raises(ValueError):
        checkpoint_payload([])


def test_interleaved_sessions_and_repeated_checkpoints(tmp_path):
    """Each checkpoint covers only its own session and includes witnesses and prior checkpoints."""
    path = tmp_path / "interleaved.jsonl"
    clock = ticking_clock()
    ledger = Ledger(path, clock=clock, signer=ALICE, checker=append_error)
    for entry in read_entries(EXAMPLE):
        for session in ("prefix", "prefix-long"):
            ledger.append(
                step=entry["step"], session_id=session, payload=copy.deepcopy(entry["payload"])
            )
    first = checkpoint(ledger, "prefix-long")
    assert first["payload"]["first_index"] == 1
    assert first["payload"]["last_index"] == 11
    assert first["payload"]["leaf_count"] == 6

    witness = Ledger(path, clock=clock, signer=BOB, checker=append_error).append(
        step="witness",
        session_id="prefix",
        payload={"claim_id": "c1", "stance": "dispute", "note": "Check again", "witness_name": "A"},
    )
    second = checkpoint(ledger, "prefix")
    third = checkpoint(ledger, "prefix-long")
    fourth = checkpoint(ledger, "prefix")
    items = read_entries(path)
    for item in (first, second, third, fourth):
        prior = [
            earlier for earlier in items[:item["index"]]
            if earlier["session_id"] == item["session_id"]
        ]
        assert item["payload"] == checkpoint_payload(prior)
    assert second["payload"]["last_index"] == witness["index"]
    assert third["payload"]["leaf_count"] == 7
    assert fourth["payload"]["last_index"] == second["index"]
    assert verify_protocol(str(path)).ok
    assert verify_bundle_document(export_path(str(path))).ok

    # A checkpoint copied from another session must not verify.
    copied = copy.deepcopy(items)
    copied[second["index"]]["payload"] = copy.deepcopy(first["payload"])
    assert_rejected(tmp_path, rechain(copied, resign=ALICE), index=second["index"],
                    reason="checkpoint")


def test_checkpoint_detects_unsigned_history_rewrite(tmp_path):
    """Rewriting an unsigned entry and its chain still disagrees with a later checkpoint."""
    path = tmp_path / "unsigned.jsonl"
    make_ledger(path, signer=None)
    altered = read_entries(path)
    altered[0]["payload"]["question"] = "A different question"
    assert_rejected(
        tmp_path, rechain(altered), index=len(altered) - 1, reason="checkpoint Merkle root"
    )


def test_rejected_checkpoint_append_leaves_file_unchanged(ledger, entries):
    """An invalid checkpoint is not written to the ledger."""
    before = ledger.path.read_bytes()
    payload = checkpoint_payload(entries)
    payload["root"] = "00" * 32
    with pytest.raises(LedgerError, match="checkpoint Merkle root"):
        ledger.append(step="checkpoint", session_id="s", payload=payload)
    assert ledger.path.read_bytes() == before


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("protocol", "other", "protocol"),
        ("version", "2.0", "version"),
        ("entries", None, "entries"),
        ("entries", [None], "entries"),
        ("head", None, "head"),
        ("head", "00" * 32, "head"),
        ("merkle_roots", [], "merkle_roots"),
        ("merkle_roots", "invalid", "merkle_roots"),
        ("signers", [], "signers"),
        ("signers", [BOB.public_hex], "signers"),
        ("signers", None, "signers"),
    ],
)
def test_bundle_metadata_tampering(entries, field, value, reason):
    """Exported metadata must agree with the entries it describes."""
    document = build_bundle(entries)
    document[field] = value
    report = verify_bundle_document(document)
    assert not report.ok
    assert report.reason is not None and reason in report.reason


def test_bundle_summary_fields_remain_optional(entries):
    """Older bundles containing only the entries and head remain verifiable."""
    document = build_bundle(entries)
    del document["signers"]
    del document["merkle_roots"]
    assert verify_bundle_document(document).ok
    assert verify_bundle_document(build_bundle([])).ok


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"\xff\xfe\n", "UTF-8"),
        (b"{broken\n", "invalid JSON"),
        (b"[]\n", "not a JSON object"),
        (b"null\n", "not a JSON object"),
        ((json.dumps({"index": 0, "prev_hash": GENESIS_HASH, "x": float('nan')})
         + "\n").encode(), "strict JSON"),
        ((json.dumps({"index": 0, "prev_hash": GENESIS_HASH, "x": float('inf')})
         + "\n").encode(), "strict JSON"),
        ((json.dumps({"index": 0, "prev_hash": GENESIS_HASH, "x": '\ud800'})
         + "\n").encode(), "strict JSON"),
        (b"[" * 20000 + b"]" * 20000, "invalid JSON"),
    ],
)
def test_malformed_ledger_fails_without_crashing(tmp_path, content, reason, capsys):
    """Malformed ledger files produce a failed verification and a nonzero CLI status."""
    path = tmp_path / "bad.jsonl"
    path.write_bytes(content)
    report = verify_protocol(str(path))
    assert not report.ok
    assert report.reason is not None and reason in report.reason, report
    assert cli.main(["verify", "--ledger", str(path)]) == 1
    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), "\ud800"])
def test_bundle_entries_must_be_strict_json(entries, value):
    """Bundles reject values that cannot be encoded as canonical JSON."""
    altered = copy.deepcopy(entries)
    altered[0]["payload"]["question"] = value
    report = verify_entries(altered, label="bundle")
    assert not report.ok
    assert report.failure_index == 0
    assert report.reason is not None and "strict JSON" in report.reason


def test_blank_lines_and_directory(tmp_path, ledger):
    """Internal blank lines and directories are verification failures."""
    data = ledger.path.read_bytes()
    first, rest = data.split(b"\n", 1)
    path = tmp_path / "blank.jsonl"
    path.write_bytes(first + b"\n\n" + rest)
    report = verify_protocol(str(path))
    assert not report.ok
    assert report.failure_index == 1
    assert not verify_protocol(str(tmp_path)).ok
    with pytest.raises(LedgerError):
        read_entries(tmp_path)


@pytest.mark.parametrize(
    "content",
    [None, b"", b"{", b"\xff", b"[]", b"[" * 20000 + b"]" * 20000],
)
def test_cli_reports_unreadable_bundles(tmp_path, content, capsys):
    """The CLI reports missing and malformed bundle files without a traceback."""
    path = tmp_path / "bundle.json"
    if content is not None:
        path.write_bytes(content)
    assert cli.main(["verify-bundle", str(path)]) == 1
    assert capsys.readouterr().err.startswith("error: ")


def test_cli_signed_export_and_tamper_round_trip(tmp_path, monkeypatch, capsys):
    """Create a signed key, ask, witness, checkpoint, export, and detect a later edit."""
    monkeypatch.chdir(tmp_path)
    for name in ("LEDGER_SIGNING_KEY", "LEDGER_PATH"):
        monkeypatch.delenv(name, raising=False)
    key = tmp_path / "test.key"
    path = tmp_path / "signed.jsonl"
    output = tmp_path / "export.json"
    assert cli.main(["keygen", "--out", str(key)]) == 0
    assert cli.main([
        "ask", "Why is the sky blue? \u2603", "--provider", "mock",
        "--ledger", str(path), "--session", "cli", "--key", str(key),
    ]) == 0
    assert cli.main([
        "witness", "--session", "cli", "--claim", "c1", "--stance", "attest",
        "--name", "Ada", "--ledger", str(path), "--key", str(key),
    ]) == 0
    assert cli.main([
        "checkpoint", "--session", "cli", "--ledger", str(path), "--key", str(key),
    ]) == 0
    assert cli.main(["export", "--ledger", str(path), "--out", str(output)]) == 0
    assert cli.main(["verify-bundle", str(output)]) == 0
    document = load_bundle(str(output))
    assert document["signers"] == [load_signer(key).public_hex]
    assert len(document["merkle_roots"]) == 2

    document["entries"][0]["payload"]["question"] = "changed"
    output.write_text(json.dumps(document), encoding="utf-8")
    assert cli.main(["verify-bundle", str(output)]) == 1

    save(path, document["entries"])
    refused = tmp_path / "refused.json"
    assert cli.main(["export", "--ledger", str(path), "--out", str(refused)]) == 1
    assert not refused.exists()
    assert "error:" in capsys.readouterr().err

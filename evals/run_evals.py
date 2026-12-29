#!/usr/bin/env python3
"""Axora eval runner — joue un jeu de questions contre l'API et note les réponses.

Usage:
    python evals/run_evals.py --domain pos
    python evals/run_evals.py --domain eglise --base-url http://127.0.0.1:8001
    python evals/run_evals.py --domain pos --limit 4 --delay 65

Options:
    --domain       pos | eglise | all        (default: all)
    --base-url     override l'URL de l'API   (default: celle du YAML)
    --limit N      ne joue que les N premières questions
    --delay SEC    pause entre questions (utile pour les quotas LLM, défaut 5)
    --timeout SEC  timeout par question       (défaut 180)
    --verbose      affiche les réponses complètes

Critères de notation (champ `expect` de chaque question) :
    contains_any    : au moins une chaîne présente (normalisation espaces/casse)
    contains_all    : toutes les chaînes présentes
    not_contains    : aucune de ces chaînes présente
    regex           : pattern cherché dans la réponse
    min_response_length : longueur minimale de la réponse
    degraded_must_be_false : échec si le flag degraded est vrai (défaut true)

Le code de sortie vaut le nombre d'échecs (0 = tout passe), pratique en CI.
"""

import argparse
import json
import re
import sys
import time
import unicodedata
import urllib.request
import urllib.error
from pathlib import Path

import yaml

EVALS_DIR = Path(__file__).resolve().parent


def normalize(text: str) -> str:
    """Lowercase + collapse all whitespace (incl. insécables) for matching."""
    text = unicodedata.normalize("NFKC", text or "").lower()
    return re.sub(r"\s+", " ", text).strip()


def match_expect(response: str, expect: dict, degraded: bool) -> tuple[bool, list[str]]:
    """Returns (passed, list_of_failure_reasons)."""
    failures = []
    norm = normalize(response)
    raw = response or ""

    if expect.get("degraded_must_be_false", True) and degraded:
        failures.append("degraded=true (mode dégradé)")

    any_needles = expect.get("contains_any") or []
    if any_needles and not any(normalize(str(n)) in norm for n in any_needles):
        failures.append(f"contains_any: aucune chaîne trouvée parmi {any_needles}")

    for needle in expect.get("contains_all") or []:
        if normalize(str(needle)) not in norm:
            failures.append(f"contains_all manquant: {needle!r}")

    for needle in expect.get("not_contains") or []:
        if normalize(str(needle)) in norm:
            failures.append(f"not_contains présent: {needle!r}")

    pattern = expect.get("regex")
    if pattern and not re.search(pattern, raw, flags=re.IGNORECASE):
        failures.append(f"regex manquant: {pattern!r}")

    min_len = expect.get("min_response_length")
    if min_len and len(raw.strip()) < min_len:
        failures.append(f"réponse trop courte ({len(raw.strip())} < {min_len})")

    return (len(failures) == 0, failures)


def ask(base_url: str, message: str, conversation_id: str, timeout: int) -> dict:
    payload = json.dumps({"message": message, "conversation_id": conversation_id}).encode()
    req = urllib.request.Request(
        f"{base_url}/api/v1/chat",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def load_suite(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def main() -> int:
    parser = argparse.ArgumentParser(description="Axora eval runner")
    parser.add_argument("--domain", default="all", choices=["pos", "eglise", "all"])
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--delay", type=float, default=5.0)
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    files = []
    if args.domain in ("pos", "all"):
        files.append(EVALS_DIR / "evals_pos.yaml")
    if args.domain in ("eglise", "all"):
        files.append(EVALS_DIR / "evals_eglise.yaml")

    total = passed = failed = errors = 0
    t0 = time.time()

    for path in files:
        suite = load_suite(path)
        base_url = (args.base_url or suite.get("default_base_url", "")).rstrip("/")
        questions = suite.get("questions") or []
        if args.limit:
            questions = questions[: args.limit]
        print(f"\n=== {suite.get('domain')} — {suite.get('description', '')} ===")
        print(f"API: {base_url} | {len(questions)} questions | délai {args.delay}s")

        for q in questions:
            total += 1
            qid = q.get("id", f"q{total}")
            session = q.get("session") or f"eval-{qid}"
            conv_id = f"eval-{suite.get('domain')}-{session}"
            try:
                result = ask(base_url, q["question"], conv_id, args.timeout)
                response = result.get("response", "")
                degraded = bool(result.get("degraded"))
                ok, reasons = match_expect(response, q.get("expect") or {}, degraded)
            except Exception as exc:
                ok, reasons, response, degraded = False, [f"erreur API: {exc}"], "", False

            status = "PASS" if ok else "FAIL"
            if ok:
                passed += 1
            else:
                failed += 1
            print(f"[{status}] {qid}: {q['question'][:70]}")
            for r in reasons:
                print(f"       ↳ {r}")
            if args.verbose or not ok:
                snippet = normalize(response)[:300]
                print(f"       réponse: {snippet!r} (degraded={degraded})")
            if q.get("note"):
                print(f"       note: {q['note']}")
            time.sleep(args.delay)

    elapsed = time.time() - t0
    print(f"\n=== Bilan ===")
    print(f"{passed}/{total} PASS — {failed} FAIL — {elapsed:.0f}s")
    return failed


if __name__ == "__main__":
    sys.exit(main())

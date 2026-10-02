#!/usr/bin/env python3
"""MapaRadar partner client (test harness) — covers every /partners/v1 endpoint.

Endpoints (from https://maparadar.com/empresas/doc-para-agentes-ia.md):

  GET  /partners/v1/status           free   token/quota status
  GET  /partners/v1/exports/formats  free   authoritative 13-field contract
  GET  /partners/v1/meta/last-update free   feed timestamp (5 min cache)
  POST /partners/v1/exports          quota  download points (Accept: json|csv)
  GET  /partners/v1/usage/summary     free   usage report (?range=7d|30d|90d)

Every export is validated against GET /exports/formats: field names, order,
arity, nullability, types and enums — in both dialects.

Usage:
    python3 client.py                                  # both dialects, 1 download
    python3 client.py --format json                    # JSON only
    python3 client.py --format csv --count 10          # CSV x10 in sequence
    python3 client.py --endpoint usage --range 90d     # only usage, wide range
    python3 client.py --endpoint last-update           # only feed timestamp
    python3 client.py --changed-only                   # skip download if feed unchanged
    python3 client.py --save                           # write download(s) to disk
    python3 client.py --no-validate                    # skip contract validation

Token: --token flag or MAPARADAR_TOKEN env var.
Exit codes: 0 ok, 1 error, 2 quota (429), 3 auth (401), 4 validation failed.
"""

import argparse
import csv
import io
import os
import sys
import time
from typing import NoReturn

import requests

BASE_URL = "https://api.maparadar.com"
STATUS_URL = f"{BASE_URL}/partners/v1/status"
FORMATS_URL = f"{BASE_URL}/partners/v1/exports/formats"
LAST_UPDATE_URL = f"{BASE_URL}/partners/v1/meta/last-update"
EXPORTS_URL = f"{BASE_URL}/partners/v1/exports"
USAGE_URL = f"{BASE_URL}/partners/v1/usage/summary"

ENDPOINTS = ("status", "formats", "last-update", "export", "usage")
ACCEPT = {"json": "application/json", "csv": "text/csv"}
FORMAT_CHOICES = ("both", "json", "csv")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_QUOTA = 2
EXIT_AUTH = 3
EXIT_VALIDATE = 4

LAST_UPDATE_CACHE = ".last-update-cache"
MAX_REPORTED_ERRORS = 10


def die(msg: str, code: int = EXIT_ERROR) -> NoReturn:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def handle_common_errors(res: requests.Response, where: str) -> None:
    if res.status_code == 401:
        die(f"{where}: token invalido ou revogado (401) — peca um novo token", EXIT_AUTH)
    if res.status_code == 403:
        die(f"{where}: origem nao permitida (403) — Origin fora da lista permitida")
    if res.status_code == 411:
        die(f"{where}: POST sem corpo (411) — envie um corpo vazio ('')")
    if res.status_code == 429:
        if res.headers.get("x-reason") == "quota":
            die(f"{where}: cota diaria esgotada (429 x-reason: quota) — rode apos meia-noite UTC", EXIT_QUOTA)
        die(f"{where}: rate limit (429) — Retry-After: {res.headers.get('Retry-After') or 'ausente'}", EXIT_QUOTA)
    if res.status_code >= 500:
        die(f"{where}: HTTP {res.status_code} (ProblemDetails): {res.text[:500]}")


def get_token(args: argparse.Namespace) -> str:
    token = args.token or os.environ.get("MAPARADAR_TOKEN")
    if not token:
        die("no token: pass --token or set MAPARADAR_TOKEN")
    return str(token)


# --------------------------------------------------------------------------
# Free endpoints
# --------------------------------------------------------------------------

def get_status(sess: requests.Session) -> dict:
    """GET /partners/v1/status (gratuito)."""
    res = sess.get(STATUS_URL, timeout=30)
    handle_common_errors(res, "status")
    if res.status_code == 400:
        die(f"status: 400 {res.text[:300]}")
    res.raise_for_status()
    status = res.json()
    print(
        "status: company={companyName} plan={planName} license={licenseType} "
        "remainingToday={remainingToday}/{dailyLimit} expiresAt={expiresAt} "
        "commercialUseAllowed={commercialUseAllowed} lastUsedAt={lastUsedAt}".format(**status)
    )
    if not status.get("commercialUseAllowed", True):
        print("warning: uso comercial nao liberado neste plano", file=sys.stderr)
    return status


def fetch_formats(sess: requests.Session) -> dict:
    """GET /partners/v1/exports/formats (gratuito) — contrato autoritativo."""
    res = sess.get(FORMATS_URL, timeout=30)
    handle_common_errors(res, "formats")
    res.raise_for_status()
    return res.json()


def print_formats(data: dict) -> None:
    fields = data.get("record", {}).get("fields", [])
    names = ", ".join(f.get("name", "?") for f in fields)
    fmts = ",".join(f.get("key", "?") for f in data.get("formats", []))
    print(f"formats: range=[{fmts}] fields({len(fields)})={names}")


def get_last_update(sess: requests.Session) -> str | None:
    """GET /partners/v1/meta/last-update (gratuito, cache 5 min)."""
    res = sess.get(LAST_UPDATE_URL, timeout=30)
    handle_common_errors(res, "last-update")
    res.raise_for_status()
    last = res.json().get("lastUpdate")
    print(f"last-update: {last or 'null (feed sem linhas)'}")
    return last


def get_usage(sess: requests.Session, range_: str) -> dict:
    """GET /partners/v1/usage/summary?range=7d|30d|90d (gratuito)."""
    res = sess.get(USAGE_URL, params={"range": range_}, timeout=30)
    handle_common_errors(res, "usage")
    if res.status_code == 400:
        die(f"usage: 400 — {res.json().get('error', res.text[:300])}")
    res.raise_for_status()
    data = res.json()
    quota = data.get("quota", {})
    totals = data.get("totals", {})
    print(
        f"usage: range={range_} usedToday={quota.get('usedToday')}"
        f"/{quota.get('dailyLimit')} totals={totals}"
    )
    for day in data.get("days", []):
        if any(day.get(k) for k in ("exports", "points", "throttled")):
            print(
                f"  {day.get('date')}: exports={day.get('exports')} "
                f"points={day.get('points')} bytes={day.get('bytes')} "
                f"throttled={day.get('throttled')}"
            )
    return data


# --------------------------------------------------------------------------
# Contract validation
# --------------------------------------------------------------------------

def extract_records(payload) -> list:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("points", "data", "items", "records"):
            if isinstance(payload.get(key), list):
                return payload[key]
        for value in payload.values():
            if isinstance(value, list):
                return value
    die(f"formato de resposta inesperado: {type(payload).__name__}")


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def json_value_problem(field: dict, val) -> str | None:
    name, kind = field.get("name"), field.get("type")
    if kind == "integer" and not _is_int(val):
        return f"'{name}' deveria ser {kind}, veio {type(val).__name__} ({val!r})"
    if kind == "number" and not _is_num(val):
        return f"'{name}' deveria ser {kind}, veio {type(val).__name__} ({val!r})"
    if kind == "string" and not isinstance(val, str):
        return f"'{name}' deveria ser {kind}, veio {type(val).__name__} ({val!r})"
    values = field.get("values")
    if values and str(val) not in values:
        return f"'{name}'={val!r} fora do enumerado {sorted(values)}"
    return None


def csv_value_problem(field: dict, cell: str) -> str | None:
    name, kind = field.get("name"), field.get("type")
    if cell == "":
        if not field.get("nullable", False):
            return f"'{name}' e nao-nulo mas a celula esta vazia"
        return None
    if kind in ("integer", "number"):
        try:
            float(cell) if kind == "number" else int(cell)
        except ValueError:
            return f"'{name}' deveria ser {kind}, celula={cell!r}"
    values = field.get("values")
    if values and cell not in values:
        return f"'{name}'={cell!r} fora do enumerado {sorted(values)}"
    return None


def validate_json(records: list, fields: list) -> list[str]:
    expected = [f.get("name") for f in fields]
    errors: list[str] = []
    for idx, rec in enumerate(records):
        if not isinstance(rec, dict):
            errors.append(f"registro {idx}: esperado objeto, veio {type(rec).__name__}")
        elif list(rec.keys()) != expected:
            errors.append(
                f"registro {idx}: chaves/ordem {list(rec.keys())} != contrato {expected}"
            )
        else:
            for field in fields:
                val = rec[field["name"]]
                if val is None:
                    if not field.get("nullable", False):
                        errors.append(f"registro {idx}: '{field['name']}' e nao-nulo mas veio null")
                    continue
                problem = json_value_problem(field, val)
                if problem:
                    errors.append(f"registro {idx}: {problem}")
        if len(errors) >= MAX_REPORTED_ERRORS:
            errors.append("... erros omitidos")
            break
    return errors


def validate_csv(rows: list[list[str]], fields: list) -> list[str]:
    expected = [f.get("name") for f in fields]
    errors: list[str] = []
    if not rows:
        return ["CSV sem linhas (nem cabecalho)"]
    header = rows[0]
    if header != expected:
        errors.append(f"cabecalho {header} != contrato {expected}")
        return errors
    for lineno, row in enumerate(rows[1:], start=2):
        if len(row) != len(expected):
            errors.append(f"linha {lineno}: {len(row)} colunas != {len(expected)}")
            continue
        for field, cell in zip(fields, row):
            problem = csv_value_problem(field, cell)
            if problem:
                errors.append(f"linha {lineno}: {problem}")
        if len(errors) >= MAX_REPORTED_ERRORS:
            errors.append("... erros omitidos")
            break
    return errors


# --------------------------------------------------------------------------
# Quota endpoint
# --------------------------------------------------------------------------

def download_once(
    sess: requests.Session,
    index: int,
    count: int,
    fmt: str,
    save: bool,
    contract_fields: list | None,
) -> tuple[int, list[str]]:
    """POST /partners/v1/exports — consome cota apenas em 200.

    Formato vem do header Accept (Content-Type e reserva). Sem corpo a IIS
    responde 411, entao enviamos b\"\" (o corpo nao e lido pelo endpoint).
    """
    res = sess.post(
        EXPORTS_URL,
        headers={"Accept": ACCEPT[fmt]},
        data=b"",
        timeout=180,
    )
    label = f"export [{index}/{count}] {fmt}"

    if res.status_code == 204:
        print(f"{label}: 204 — nenhum ponto encontrado (nao consome cota)")
        return 0, []
    handle_common_errors(res, label)
    if not res.ok:
        die(f"{label}: HTTP {res.status_code}: {res.text[:500]}")

    body = res.text
    rows: list[list[str]] = []
    records: list = []
    if fmt == "csv":
        rows = list(csv.reader(io.StringIO(body, newline="")))
        points = max(0, len(rows) - 1)
    else:
        records = extract_records(res.json())
        points = len(records)

    problems: list[str] = []
    if contract_fields:
        if fmt == "csv":
            problems = validate_csv(rows, contract_fields)
        else:
            problems = validate_json(records, contract_fields)

    if save:
        filename = f"maparadar-{index:02d}.{fmt}"
        with open(filename, "w", encoding="utf-8", newline="") as fh:
            fh.write(body)
        saved = f" salvo em {filename}"
    else:
        saved = ""

    verdict = "OK" if not problems else f"FALHOU ({len(problems)} problema(s))"
    print(f"{label}: 200 — {points} pontos{saved} — validacao {verdict}")
    return points, problems


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def selected_endpoints(args: argparse.Namespace) -> list[str]:
    chosen: list[str] = list(dict.fromkeys(args.endpoint)) if args.endpoint else list(ENDPOINTS)
    if args.changed_only and "last-update" in chosen:
        # precisa do timestamp antes do download pra decidir
        chosen.remove("last-update")
        chosen.insert(0, "last-update")
    elif args.changed_only and "last-update" not in chosen and "export" in chosen:
        chosen.insert(0, "last-update")
    return chosen


def feed_changed(last: str | None) -> bool:
    try:
        with open(LAST_UPDATE_CACHE, encoding="utf-8") as fh:
            cached = fh.read().strip() or None
    except OSError:
        cached = None
    if last and last == cached:
        print(f"export: pulado — feed nao mudou desde a ultima execucao ({cached})")
        return False
    return True


def store_feed(last: str | None) -> None:
    with open(LAST_UPDATE_CACHE, "w", encoding="utf-8") as fh:
        fh.write(last or "")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="MapaRadar partner client — all /partners/v1 endpoints",
        epilog="endpoints: " + ", ".join(ENDPOINTS),
    )
    parser.add_argument("--token", help="partner token (or MAPARADAR_TOKEN env var)")
    parser.add_argument(
        "--endpoint",
        action="append",
        choices=ENDPOINTS,
        help="endpoint to hit (repeatable; default: all)",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=1,
        help="sequential downloads for POST /exports (default: 1)",
    )
    parser.add_argument(
        "--format",
        choices=FORMAT_CHOICES,
        default="both",
        help="export dialect(s) via Accept header: json, csv or both (default: both)",
    )
    parser.add_argument(
        "--range",
        choices=("7d", "30d", "90d"),
        default="30d",
        help="range for GET /usage/summary (default: 30d)",
    )
    parser.add_argument(
        "--save",
        action="store_true",
        help="write each download to maparadar-NN.json/.csv",
    )
    parser.add_argument(
        "--changed-only",
        action="store_true",
        help="skip download when meta/last-update equals the cached value",
    )
    parser.add_argument(
        "--no-validate",
        action="store_true",
        help="skip validation of exports against the /exports/formats contract",
    )
    args = parser.parse_args()

    if args.count < 1:
        die("--count must be >= 1")

    chosen = selected_endpoints(args)
    fmts = sorted(ACCEPT) if args.format == "both" else [args.format]
    token = get_token(args)
    sess = requests.Session()
    sess.headers.update({"Authorization": f"Bearer {token}"})
    # Nao enviar Origin: chamada sem Origin e aceita; navegador fora da lista leva 403.

    run_export = "export" in chosen
    validate_on = run_export and not args.no_validate

    # O contrato e gratuito: busca uma vez, imprime quando /formats for pedido.
    contract_fields: list | None = None
    formats_data = None
    if "formats" in chosen or validate_on:
        formats_data = fetch_formats(sess)
        contract_fields = formats_data.get("record", {}).get("fields") or None

    last_update: str | None = None
    skip_downloads = False
    totals: dict[str, int] = {}
    validation_errors: list[tuple[str, str]] = []
    start = time.monotonic()

    for name in chosen:
        if name == "status":
            get_status(sess)
        elif name == "formats":
            print_formats(formats_data or {})
        elif name == "last-update":
            last_update = get_last_update(sess)
            if args.changed_only and run_export and not feed_changed(last_update):
                skip_downloads = True
        elif name == "usage":
            get_usage(sess, args.range)
        elif name == "export":
            if skip_downloads:
                continue
            for i in range(1, args.count + 1):
                for fmt in fmts:
                    points, problems = download_once(
                        sess, i, args.count, fmt, args.save, contract_fields
                    )
                    totals[fmt] = totals.get(fmt, 0) + points
                    validation_errors.extend((f"{fmt} [{i}/{args.count}]", p) for p in problems)

    if run_export and totals and args.changed_only:
        store_feed(last_update)

    if validation_errors:
        print(f"validate: FALHOU — {len(validation_errors)} problema(s):", file=sys.stderr)
        for where, problem in validation_errors:
            print(f"  [{where}] {problem}", file=sys.stderr)

    if totals:
        elapsed = time.monotonic() - start
        per_fmt = " ".join(f"{f}={t}" for f, t in totals.items())
        n_posts = len(totals) * args.count
        print(
            f"done: {n_posts} POST /exports, {per_fmt} pontos, "
            f"validacao {'OK' if not validation_errors else 'FALHOU'} "
            f"em {elapsed:.1f}s"
        )
        if not args.save:
            print("hint: use --save para gravar os arquivos em disco")

    return EXIT_VALIDATE if validation_errors else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())

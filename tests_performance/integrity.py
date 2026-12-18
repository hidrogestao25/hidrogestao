from collections import Counter
from decimal import Decimal
from hashlib import sha256
import json
import sqlite3


def cents(value):
    return int(Decimal(str(value or 0)) * 100)


def snapshot(path):
    def select(db, suffix):
        return db.execute(suffix).fetchall()

    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
        schema = select(db, "SELECT type,name,sql FROM sqlite_schema ORDER BY type,name")
        record = {
            "integrity": [r[0] for r in select(db, "PRAGMA integrity_check")],
            "fk_errors": len(select(db, "PRAGMA foreign_key_check")),
            "journal": select(db, "PRAGMA journal_mode")[0][0],
            "schema": sha256(repr(schema).encode()).hexdigest(),
            "triggers": sum(row[0] == "trigger" for row in schema),
            "counts": {},
        }
        for table in ("contrato", "contratoterceiros", "os", "bm", "nf", "pagamentonf",
                      "programacaopagamento", "reprogramacaopagamento", "ciclopagamentobm",
                      "decisaociclobm", "revisaodiretoriaciclobm", "registroauditoria",
                      "solicitacaoordemservico", "calendariopagamento"):
            record["counts"][table] = select(db, f"SELECT count(*) FROM gestao_contratos_{table}")[0][0]
        for table, column in (("contratoterceiros", "valor_total"), ("bm", "valor_pago"),
                              ("nf", "valor_pago"), ("nf", "valor_pago_liquido"), ("os", "valor")):
            rows = select(db, f"SELECT {column} FROM gestao_contratos_{table}")
            record[f"{table}.{column}"] = sum(cents(row[0]) for row in rows)
        invoices = dict(select(db, "SELECT id, valor_pago FROM gestao_contratos_nf WHERE cancelada_em IS NULL"))
        ledger = select(db, "SELECT id,nf_id,tipo,centavos,referencia_estorno_id FROM gestao_contratos_pagamentonf ORDER BY id")
        record["ledger"] = ledger
        signed = Counter()
        for _, nf_id, kind, amount, _ in ledger:
            signed[nf_id] += -amount if kind == "estorno" else amount
        record["cash_cents"] = sum(signed.values())
        record["active_balance_cents"] = sum(cents(amount) - signed[nf] for nf, amount in invoices.items())
        record["out_of_range_invoice_balances"] = sum(
            value < 0 or value > cents(invoices.get(nf)) for nf, value in signed.items()
        )
        record["duplicate_heads"] = select(db, """SELECT c.bm_id FROM gestao_contratos_ciclopagamentobm c
            WHERE NOT EXISTS(SELECT 1 FROM gestao_contratos_ciclopagamentobm s WHERE s.anterior_id=c.id)
            GROUP BY c.bm_id HAVING count(*)>1""")
        record["invalid_invoice_origins"] = select(db, """SELECT n.id FROM gestao_contratos_nf n
            JOIN gestao_contratos_bm b ON n.bm_id=b.id
            LEFT JOIN gestao_contratos_evento e ON b.evento_id=e.id
            LEFT JOIN gestao_contratos_os o ON b.os_id=o.id
            WHERE n.evento_id IS NOT b.evento_id OR n.os_id IS NOT b.os_id
            OR n.contrato_id IS NOT coalesce(e.contrato_terceiro_id,o.contrato_id)""")
        by_scope = select(db, """SELECT n.id,n.contrato_id,coalesce(o.cod_projeto_id,c.cod_projeto_id),n.os_id,
                                      n.valor_pago,n.valor_pago_liquido
            FROM gestao_contratos_nf n JOIN gestao_contratos_contratoterceiros c ON c.id=n.contrato_id
            LEFT JOIN gestao_contratos_os o ON o.id=n.os_id WHERE n.cancelada_em IS NULL""")
        allocation = {}
        for ident, contract, project, order, gross, net in by_scope:
            key = f"{project}/{contract}/{order}"
            total = allocation.setdefault(key, [0, 0, 0, 0])
            total[0] += cents(gross)
            total[1] += cents(net)
            total[2] += signed[ident]
            total[3] += cents(gross) - signed[ident]
        record["allocation_gross_net_cash_balance"] = dict(sorted(allocation.items()))
    return record


def reconcile(before, after, http_rows):
    previous = {row[0]: row[1:] for row in before["ledger"]}
    current = {row[0]: row[1:] for row in after["ledger"]}
    adds = {key: row for key, row in current.items() if key not in previous}
    confirmations = Counter(row["movement_id"] for row in http_rows if row.get("created") is True)
    issues = []
    if set(adds) != set(confirmations) or any(count != 1 for count in confirmations.values()):
        issues.append("Movimentos gravados e confirmações HTTP divergem.")
    if any(row[1] != "pagamento" or row[2] != 25 or row[3] is not None for row in adds.values()):
        issues.append("Há movimento inserido que não corresponde ao pagamento sintético de 25 centavos.")
    if any(current.get(key) != row for key, row in previous.items()):
        issues.append("Movimento preexistente mudou ou desapareceu.")
    for key in ("fk_errors", "out_of_range_invoice_balances", "duplicate_heads", "invalid_invoice_origins"):
        if after[key]:
            issues.append(f"Invariante falhou: {key}.")
    if after["integrity"] != ["ok"] or before["schema"] != after["schema"]:
        issues.append("Integridade física ou DDL mudou.")
    if after["cash_cents"] - before["cash_cents"] != len(adds) * 25:
        issues.append("A diferença em caixa não corresponde às confirmações.")
    if before["active_balance_cents"] - after["active_balance_cents"] != len(adds) * 25:
        issues.append("O saldo em aberto não corresponde às confirmações.")
    for col in ("contratoterceiros.valor_total", "bm.valor_pago", "nf.valor_pago", "nf.valor_pago_liquido", "os.valor"):
        if before[col] != after[col]:
            issues.append(f"Total inesperadamente modificado: {col}.")
    for table in ("contrato", "contratoterceiros", "os", "bm", "nf", "programacaopagamento",
                  "reprogramacaopagamento", "ciclopagamentobm", "decisaociclobm",
                  "solicitacaoordemservico", "calendariopagamento"):
        if before["counts"][table] != after["counts"][table]:
            issues.append(f"Contagem inesperadamente modificada: {table}.")
    return {"confirmed_movements": len(confirmations), "new_movements": len(adds),
            "cash_delta_cents": after["cash_cents"] - before["cash_cents"],
            "ledger_lost_or_changed": sum(current.get(key) != row for key, row in previous.items()),
            "duplicate_confirmations": sum(count - 1 for count in confirmations.values()),
            "issues": issues}


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

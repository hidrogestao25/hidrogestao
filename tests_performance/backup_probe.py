"""Backup SQLite online e checkpoint WAL em cópia sintética descartável."""
import argparse
import sqlite3

from .integrity import save, snapshot
from .run import prepare
from .sandbox import run_directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root')
    opts = parser.parse_args()
    root = run_directory(opts.root)
    box, source, _ = prepare(root, 384, 'BACKUP-POS-WAL', 'WAL')
    target = box/'restauracao.sqlite3'
    table = 'gestao_contratos_calendariopagamento'
    before = snapshot(source)
    with sqlite3.connect(source, isolation_level=None) as reader, sqlite3.connect(source, isolation_level=None) as writer:
        reader.execute('BEGIN')
        original = reader.execute(f'SELECT observacao FROM {table} WHERE id=1').fetchone()[0]
        writer.execute('BEGIN IMMEDIATE')
        writer.execute(f'UPDATE {table} SET observacao=? WHERE id=1', ('Backup sintético confirmado',))
        writer.execute('COMMIT')
        old_reader = reader.execute(f'SELECT observacao FROM {table} WHERE id=1').fetchone()[0]
        sidecar = source.with_name(source.name+'-wal')
        wal_bytes = sidecar.stat().st_size if sidecar.exists() else 0
        with sqlite3.connect(source) as backup_connection, sqlite3.connect(target) as destination:
            backup_connection.backup(destination)
            restored = destination.execute(f'SELECT observacao FROM {table} WHERE id=1').fetchone()[0]
        passive = writer.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
        reader.execute('COMMIT')
        truncated = writer.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        after_wal_bytes = sidecar.stat().st_size if sidecar.exists() else 0
    after = snapshot(source)
    restored_snapshot = snapshot(target)
    result = {'reader_snapshot_stable': original == old_reader, 'backup_includes_commit': restored=='Backup sintético confirmado',
              'wal_bytes_before_checkpoint':wal_bytes, 'wal_bytes_after_checkpoint':after_wal_bytes,
              'passive_checkpoint':passive, 'truncate_checkpoint':truncated,
              'integrity':restored_snapshot['integrity'], 'fk_errors':restored_snapshot['fk_errors'],
              'schema_unchanged':before['schema']==after['schema']==restored_snapshot['schema'],
              'ledger_unchanged':before['ledger']==after['ledger']==restored_snapshot['ledger'],
              'financial_allocation_equal':before['allocation_gross_net_cash_balance']==after['allocation_gross_net_cash_balance']==restored_snapshot['allocation_gross_net_cash_balance']}
    save(box/'results.json',result)
    print(result,flush=True)
    return not all((result['reader_snapshot_stable'],result['backup_includes_commit'],result['schema_unchanged'],
                   result['ledger_unchanged'],result['financial_allocation_equal'],result['integrity']==['ok'],not result['fk_errors']))


if __name__ == '__main__':
    raise SystemExit(main())

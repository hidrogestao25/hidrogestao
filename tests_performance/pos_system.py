"""Checks finais do Django, templates, JS e renderização em ambiente descartável."""
import argparse
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from .integrity import save, snapshot
from .run import prepare
from .sandbox import ROOT, configure, run_directory


def browser_smoke(box, page):
    results={}
    candidates={
        'Chrome':Path(os.environ.get('ProgramFiles','C:/Program Files'))/'Google/Chrome/Application/chrome.exe',
        'Edge':Path(os.environ.get('ProgramFiles(x86)','C:/Program Files (x86)'))/'Microsoft/Edge/Application/msedge.exe',
    }
    for name, executable in candidates.items():
        if not executable.is_file():
            results[name]={'status':'ausente'}
            continue
        with TemporaryDirectory(prefix='browser-',dir=box,ignore_cleanup_errors=True) as profile:
            command=[str(executable),'--headless=new','--disable-gpu','--no-first-run','--no-default-browser-check',
                     '--disable-background-networking','--disable-extensions','--host-resolver-rules=MAP * ~NOTFOUND',
                     '--virtual-time-budget=10000','--dump-dom','--user-data-dir='+profile,page.as_uri()]
            try:
                proc=subprocess.run(command,capture_output=True,timeout=35,
                                    creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
                results[name]={'exit':proc.returncode,'graph_dom':b'main-svg' in proc.stdout,
                               'html_loaded':b'plotly-graph-div' in proc.stdout,
                               'diagnostic':proc.stderr.decode('utf-8','replace').splitlines()[:7]}
            except subprocess.TimeoutExpired:
                results[name]={'status':'timeout ao tentar renderizar a página sintética'}
            except OSError as error:
                results[name]={'status':'execução indisponível','error':str(error)}
    return results


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root')
    parser.add_argument('--out',required=True)
    opts=parser.parse_args()
    root=run_directory(opts.root)
    box,database,data=prepare(root,384,'SYSTEM-POS','DELETE')
    configure(root,database)
    import django
    django.setup()
    from django.core.management import call_command
    from django.db import connection, connections
    from django.db.migrations.executor import MigrationExecutor
    from django.template.loader import get_template
    from django.test import Client
    from gestao_contratos.models import User

    before=snapshot(database)
    buffer=StringIO()
    call_command('check',stdout=buffer,stderr=buffer)
    result={'django_check':buffer.getvalue().strip()}
    buffer=StringIO()
    try:
        call_command('makemigrations',dry_run=True,check=True,interactive=False,stdout=buffer,stderr=buffer)
        result['migration_check']={'ok':True,'output':buffer.getvalue().strip()}
    except SystemExit as error:
        result['migration_check']={'ok':False,'exit':error.code,'output':buffer.getvalue().strip()}
    executor=MigrationExecutor(connection)
    result['pending_migrations']=len(executor.migration_plan(executor.loader.graph.leaf_nodes()))
    templates=ROOT/'gestao_contratos/templates'
    errors=[]
    names=[path.relative_to(templates).as_posix() for path in templates.rglob('*.html')]
    for name in names:
        try:
            get_template(name)
        except Exception as error:
            errors.append({'template':name,'error':str(error)})
    result['templates']={'count':len(names),'errors':errors}
    js=sorted({p for folder in (ROOT/'gestao_contratos/static',ROOT/'static') for p in folder.rglob('*.js')})
    node=shutil.which('node')
    failures=[]
    if node:
        for file in js:
            proc=subprocess.run([node,'--check',str(file)],capture_output=True,text=True)
            if proc.returncode:
                failures.append({'path':file.relative_to(ROOT).as_posix(),'error':proc.stderr})
    result['javascript']={'available':bool(node),'count':len(js) if node else 0,'errors':failures}
    client=Client(HTTP_HOST='127.0.0.1')
    client.force_login(User.objects.filter(grupo='suprimento').first())
    response=client.get(f'/contratos_fornecedores/{data["contracts"][0]}/')
    if response.status_code==200:
        page=box/'contrato-sintetico.html'
        page.write_bytes(response.content)
        result['browser']=browser_smoke(box,page)
    else:
        result['browser']={'status':f'Página sintética retornou {response.status_code}.'}
    connections.close_all()
    after=snapshot(database)
    result['integrity']=after['integrity']
    result['fk_errors']=after['fk_errors']
    result['ledger_unchanged']=before['ledger']==after['ledger']
    result['schema_unchanged']=before['schema']==after['schema']
    save(Path(opts.out),result)
    print(json.dumps(result,ensure_ascii=False),flush=True)


if __name__=='__main__':
    main()

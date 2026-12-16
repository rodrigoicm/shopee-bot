"""Cadastro persistente, importação única dos destinos legados."""
import os, sqlite3, re
from contextlib import closing
from database import DB_NAME
from dotenv import load_dotenv
load_dotenv()

def valid_group(jid):
    return bool(re.fullmatch(r'[0-9]+(?:-[0-9]+)?@g\.us', jid or ''))

def db():
    c=sqlite3.connect(DB_NAME, timeout=10)
    c.row_factory=sqlite3.Row
    with c:
        c.execute("BEGIN IMMEDIATE")
        c.execute('CREATE TABLE IF NOT EXISTS whatsapp_groups (jid TEXT PRIMARY KEY, name TEXT NOT NULL, instance TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL, position INTEGER NOT NULL)')
        c.execute('CREATE TABLE IF NOT EXISTS whatsapp_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        flag=c.execute("SELECT value FROM whatsapp_settings WHERE key='imported'").fetchone()
        if not flag:
            instance=os.getenv('EVOLUTION_INSTANCE','chip_01')
            for role, env, default in [('principal','WHATSAPP_GROUP_PRINCIPAL','120363421300618666@g.us'),('parceria','WHATSAPP_GROUP_PARCERIA','556596440424-1585878265@g.us')]:
                jid=os.getenv(env,default)
                if valid_group(jid):
                    c.execute('INSERT OR IGNORE INTO whatsapp_groups VALUES (?,?,?,?,?,?)',(jid,role.title(),instance,role,1,10 if role=='principal' else 20))
            c.execute("INSERT INTO whatsapp_settings VALUES ('imported','1')")
            c.execute("INSERT INTO whatsapp_settings VALUES ('active_instance',?)",(instance,))
    return c

def active_instance():
    with closing(db()) as c:
        return c.execute("SELECT value FROM whatsapp_settings WHERE key='active_instance'").fetchone()[0]

def set_active(name):
    with closing(db()) as c, c:
        c.execute("UPDATE whatsapp_settings SET value=? WHERE key='active_instance'",(name,))

def groups():
    with closing(db()) as c:
        return [dict(r) for r in c.execute('SELECT * FROM whatsapp_groups ORDER BY position,jid')]

def save(jid,name,instance,role,enabled,position):
    if not valid_group(jid) or role not in ('principal','parceria','extra','test') or not name.strip() or not 0<=position<=9999:
        raise ValueError('Cadastro inválido')
    with closing(db()) as c,c:
        c.execute('INSERT OR REPLACE INTO whatsapp_groups VALUES (?,?,?,?,?,?)',(jid,name.strip()[:150],instance,role,int(enabled),position))

def remove(jid):
    with closing(db()) as c,c:
        c.execute('DELETE FROM whatsapp_groups WHERE jid=?',(jid,))

def production(target='all'):
    return [g for g in groups() if g['enabled'] and g['role']!='test' and (target=='all' or g['role']==target)]

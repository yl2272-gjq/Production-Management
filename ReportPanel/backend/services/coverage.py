"""Coverage is report authority, never a side effect of a QC transaction."""
import json
from datetime import datetime, timezone, timedelta
from backend.protocol_time import protocol_time

UNITS=('JJ','HGX','PQ','CG','ZL')

def reconcile(conn, unit, evidence, collect=False):
    before=conn.total_changes
    channels=('direct',) if unit in ('CG','ZL') else ('production','quality')
    enabled={s['mode'] for row in conn.execute('SELECT scopes_json FROM accounts WHERE enabled=1')
             for s in json.loads(row[0]) if s['unit_code']==unit}
    row=conn.execute('SELECT status_json FROM task_sources WHERE unit_code=?',(unit,)).fetchone()
    source=json.loads(row[0]) if row else {}
    stamp=protocol_time(datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='microseconds'))
    for channel in channels:
        old=conn.execute('SELECT enabled FROM ChannelState WHERE unit_code=? AND channel=?',(unit,channel)).fetchone()
        changed=old is None or old[0]!=int(channel in enabled)
        if changed:
            conn.execute('INSERT OR REPLACE INTO ChannelState VALUES (?,?,?,?)',(unit,channel,int(channel in enabled),stamp))
        if channel in enabled and source.get('version') and source.get('state')=='ok' and not source.get('error') and (collect or changed):
            # Only successful adoption or explicit account transition establishes new members.
            for mapping in conn.execute("SELECT card_op_id FROM op_mapping WHERE unit_code=? AND source_kind='card' AND active=1",(unit,)):
                conn.execute('INSERT OR IGNORE INTO channel_coverage VALUES (?,?,?,?,?)',
                    (unit,channel,mapping[0],evidence,stamp))
            # A legacy anchor may advance only after this explicit successful check,
            # never merely because startup/export can see accounts or mappings.
            from backend.services.coverage_migration import setting, save
            if setting(conn,'coverage_migration:'+unit):
                refreshed=setting(conn,'coverage_migration_refresh:'+unit) or {}
                refreshed[channel]=evidence
                save(conn,'coverage_migration_refresh:'+unit,refreshed)
    return conn.total_changes>before


"""Offline synthetic DB tests. Pinned legacy fixture/binary is local, offline and immutable."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from threading import Barrier
from unittest.mock import patch

from ai_budget_guard import AIBudgetGuard, BudgetGuardError, BudgetProfile, RateCard, SubrequestPlan, Usage

BASE = Path(__file__).resolve().parent / 'fixtures'
APP = Path(__file__).resolve().parents[1]
RATES = RateCard(2_000_000, 10_000_000, 2_000_000, 4500, 100)
PHOTO = BudgetProfile('synthetic-small', 50000, 4, 3, 1)
TEXT = BudgetProfile('synthetic-text', 50000, 3, 1, 1, 1)
FIXTURE = '''
import json,sys
from dataclasses import asdict
from pathlib import Path
import sqlite3
if len(sys.argv)>2:
 class SpacedConnection(sqlite3.Connection):
  def executescript(self,sql):
   return super().executescript(sql.replace("('vision', 'transcription')",sys.argv[2]))
 original_connect=sqlite3.connect
 sqlite3.connect=lambda *a,**kw:original_connect(*a,factory=SpacedConnection,**kw)
from legacy_budget_guard import *
g=AIBudgetGuard(Path(sys.argv[1]),rates=RateCard(2000000,10000000,2000000,4500,100),profile=BudgetProfile('synthetic-small',50000,4,3,1))
result={}
for job in ('photo','video'):
 g.start_job(job)
 result[job]=[]
 for ordinal in (1,2,3):
  kind='transcription' if ordinal==3 else 'vision'
  r=g.reserve(job,SubrequestPlan(kind,ordinal,'a'*64,Usage(1000,100,500,1000)),persist_recovery=True)
  if ordinal==1:
   g.begin_dispatch(r);g.settle(r,job+'-receipt',Usage(1))
  if ordinal==2: g.recover_for_reconciliation(r.subrequest_id)
  result[job].append(asdict(r))
print(json.dumps(result))
'''

def plan(kind='text', ordinal=1):
    return SubrequestPlan(kind, ordinal, 'b'*64, Usage(100))


def dump(path):
    with sqlite3.connect(path) as db:
        return list(db.iterdump())


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.assertEqual(hashlib.sha256((BASE / "legacy_budget_guard.py").read_bytes()).hexdigest(), "fd4d672cd791d169fd68c6a22e9e43d68e8d787a46e55242b1383681cc320be2")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'private' / 'ledger.db'
        result = subprocess.run([sys.executable,'-B','-c',FIXTURE,str(self.path)], cwd=BASE, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        from ai_budget_guard import Reservation
        self.reservations = {k:[Reservation(**r) for r in v] for k,v in json.loads(result.stdout).items()}
        self.g = AIBudgetGuard(self.path, rates=RATES, profile=PHOTO)

    def error(self, code, action):
        with self.assertRaises(BudgetGuardError) as caught:
            action()
        self.assertEqual(caught.exception.code, code)

    def migrate(self):
        self.g.migrate_text_schema(workers_quiescent=True)

    def test_default_legacy_unchanged_and_text_requires_migration(self):
        before=dump(self.path)
        self.error('budget_text_schema_required', lambda:self.g.start_job('text',profile=TEXT))
        self.error('budget_text_schema_required', lambda:self.g.reserve('photo',plan()))
        self.assertEqual(dump(self.path),before)
        self.assertNotIn('text', asdict(self.g.snapshot('photo')))

    def test_zero_text_fingerprint_matches_legacy(self):
        values=asdict(PHOTO);values.pop('max_text')
        digest=hashlib.sha256(json.dumps(values,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        self.assertEqual(PHOTO.fingerprint,digest)
        self.assertEqual(PHOTO.persisted_values(),values)
        self.assertNotEqual(TEXT.fingerprint,replace(TEXT,max_text=0,max_vision=2).fingerprint)

    def test_quiescence_requires_strict_true(self):
        before=dump(self.path)
        for flag in (False,1,None,'yes'):
            self.error('budget_migration_quiescence_required',lambda:self.g.migrate_text_schema(workers_quiescent=flag))
        self.assertEqual(dump(self.path),before)

    def test_migration_preserves_all_legacy_rows_and_reopen_idempotent(self):
        with sqlite3.connect(self.path) as db:
            old={t:db.execute('SELECT * FROM '+t+' ORDER BY 1').fetchall() for t in ('budget_jobs','budget_subrequests','budget_recovery')}
        snapshots={j:asdict(self.g.snapshot(j)) for j in ('photo','video')}
        self.migrate()
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(),[])
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchall(),[('ok',)])
            for t,rows in old.items():
                actual=db.execute('SELECT * FROM '+t+' ORDER BY 1').fetchall()
                self.assertEqual([r[:-1] for r in actual] if t=='budget_jobs' else actual,rows)
        reopened=AIBudgetGuard(self.path,rates=RATES,profile=PHOTO)
        for job,previous in snapshots.items():
            current=asdict(reopened.start_job(job));self.assertEqual(current.pop('text'),0);self.assertEqual(current,previous)
        before=dump(self.path);reopened.migrate_text_schema(workers_quiescent=True);self.assertEqual(dump(self.path),before)

    def test_legacy_kind_check_whitespace_migrates_to_working_text_check(self):
        for i,check in enumerate(("('vision',  'transcription')", "('vision',\n 'transcription')")):
            with self.subTest(check=check):
                path=Path(self.tmp.name)/('spaced-'+str(i))/'ledger.db'
                result=subprocess.run([sys.executable,'-B','-c',FIXTURE,str(path),check],cwd=BASE,capture_output=True,text=True)
                self.assertEqual(result.returncode,0,result.stderr)
                with sqlite3.connect(path) as db:
                    self.assertIn(check,db.execute("SELECT sql FROM sqlite_master WHERE name='budget_subrequests'").fetchone()[0])
                    before={t:db.execute('SELECT * FROM '+t+' ORDER BY 1').fetchall() for t in ('budget_jobs','budget_subrequests','budget_recovery')}
                guard=AIBudgetGuard(path,rates=RATES,profile=PHOTO)
                guard.migrate_text_schema(workers_quiescent=True)
                with sqlite3.connect(path) as db:
                    for table,rows in before.items():
                        after=db.execute('SELECT * FROM '+table+' ORDER BY 1').fetchall()
                        self.assertEqual([r[:-1] for r in after] if table=='budget_jobs' else after,rows)
                    self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(),[])
                guard.start_job('text',profile=TEXT)
                reservation=guard.reserve('text',plan(),persist_recovery=True)
                self.assertEqual(guard.snapshot('text').text,1)
                with sqlite3.connect(path) as db:
                    self.assertIn("CHECK (kind IN ('vision', 'transcription', 'text'))",db.execute("SELECT sql FROM sqlite_master WHERE name='budget_subrequests'").fetchone()[0])
                    with self.assertRaises(sqlite3.IntegrityError):
                        db.execute("UPDATE budget_subrequests SET kind='invalid' WHERE subrequest_id=?",(reservation.subrequest_id,))

    def test_exception_after_ddl_rolls_back_everything(self):
        before=dump(self.path);original=self.g._validate_migration;calls=[]
        def stop(db):
            calls.append(1);original(db)
            if len(calls)==2: raise RuntimeError('interrupted')
        with patch.object(self.g,'_validate_migration',side_effect=stop),self.assertRaises(RuntimeError):self.migrate()
        self.assertEqual(len(calls),2);self.assertEqual(dump(self.path),before)
        self.migrate()

    def test_process_exit_after_ddl_recovers_atomic_legacy_schema(self):
        before=dump(self.path)
        script='''
import os,sys
from pathlib import Path
from ai_budget_guard import *
class Crash(AIBudgetGuard):
 def _validate_migration(self,c):
  super()._validate_migration(c)
  if c.execute('SELECT schema_version FROM budget_meta').fetchone()[0]==3: os._exit(73)
g=Crash(Path(sys.argv[1]),rates=RateCard(2000000,10000000,2000000,4500,100),profile=BudgetProfile('synthetic-small',50000,4,3,1))
g.migrate_text_schema(workers_quiescent=True)
'''
        result=subprocess.run([sys.executable,'-B','-c',script,str(self.path)],cwd=APP,capture_output=True)
        self.assertEqual(result.returncode,73,result.stderr)
        self.assertEqual(dump(self.path),before)
        with sqlite3.connect(self.path) as db:self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(),[])
        self.migrate()

    def test_old_binary_rejects_new_schema_without_writes(self):
        self.migrate();before=dump(self.path)
        script='''
import sys
from pathlib import Path
from legacy_budget_guard import *
try:
 g=AIBudgetGuard(Path(sys.argv[1]),rates=RateCard(2000000,10000000,2000000,4500,100),profile=BudgetProfile('synthetic-small',50000,4,3,1));g.start_job('forbidden')
except BudgetGuardError as e:
 assert e.code=='budget_configuration_conflict';sys.exit(27)
sys.exit(99)
'''
        result=subprocess.run([sys.executable,'-B','-c',script,str(self.path)],cwd=BASE,capture_output=True)
        self.assertEqual(result.returncode,27,result.stderr);self.assertEqual(dump(self.path),before)

    def test_recovery_quarantine_proof_and_receipt_replay_survive(self):
        self.migrate();r=self.reservations['photo'][1]
        recovered=self.g.recover_for_reconciliation(r.subrequest_id);self.assertEqual(recovered,r)
        self.error('budget_state_conflict',lambda:self.g.begin_dispatch(r))
        self.error('budget_state_conflict',lambda:self.g.release_before_dispatch(r,'cancelled_before_dispatch'))
        self.error('budget_receipt_unverified',lambda:self.g.reconcile_uncertain(r,'new',Usage(1)))
        verify=lambda *a:True
        self.error('budget_receipt_conflict',lambda:self.g.reconcile_uncertain(r,'photo-receipt',Usage(1),verify_receipt=verify))
        receipt=self.g.reconcile_uncertain(r,'new',Usage(1),verify_receipt=verify)
        self.assertEqual(receipt,self.g.reconcile_uncertain(r,'new',Usage(1),verify_receipt=verify))
        first=self.reservations['photo'][0]
        self.assertEqual(self.g.settle(first,'photo-receipt',Usage(1)),self.g.receipt(first.subrequest_id))

    def test_text_vision_transcription_limits_total_and_released_attempts(self):
        self.migrate();self.g.start_job('mixed',profile=TEXT)
        for kind in ('text','vision','transcription'):
            r=self.g.reserve('mixed',plan(kind));self.g.release_before_dispatch(r,'cancelled_before_dispatch')
            self.error('budget_call_limit_reached',lambda:self.g.reserve('mixed',plan(kind,2)))
        s=self.g.snapshot('mixed');self.assertEqual((s.text,s.vision,s.transcription,s.subrequests,s.liability),(1,1,1,3,0))
        self.error('budget_call_limit_reached',lambda:self.g.reserve('photo',plan('text')))
        self.error('budget_profile_conflict',lambda:self.g.start_job('photo',profile=replace(PHOTO,max_text=1)))

    def test_text_ceiling_capability_overage_and_reopen(self):
        self.migrate();small=BudgetProfile('small',300,2,0,0,2);self.g.start_job('small',profile=small)
        r=self.g.reserve('small',plan());self.error('budget_ceiling_exceeded',lambda:self.g.reserve('small',plan(ordinal=2)))
        self.error('budget_capability_invalid',lambda:self.g.begin_dispatch(replace(r,capability='forged')))
        self.g.begin_dispatch(r);self.assertEqual(self.g.settle(r,'text-over',Usage(101)).state,'overage')
        reopened=AIBudgetGuard(self.path,rates=RATES,profile=PHOTO)
        self.assertEqual(reopened.snapshot('small').text,1)
        self.error('budget_job_blocked',lambda:reopened.reserve('small',plan(ordinal=2)))

    def test_parallel_text_reservations_limit_once(self):
        self.migrate();self.g.start_job('mixed',profile=TEXT)
        other=AIBudgetGuard(self.path,rates=RATES,profile=PHOTO);barrier=Barrier(2)
        def reserve(args):
            g,i=args;barrier.wait(5)
            try:g.reserve('mixed',plan(ordinal=i));return 'ok'
            except BudgetGuardError as e:return e.code
        with ThreadPoolExecutor(2) as pool:results=list(pool.map(reserve,((self.g,1),(other,2))))
        self.assertEqual(sorted(results),['budget_call_limit_reached','ok']);self.assertEqual(other.snapshot('mixed').text,1)

    def test_concurrent_migrations_are_idempotent(self):
        other=AIBudgetGuard(self.path,rates=RATES,profile=PHOTO);barrier=Barrier(2)
        def migrate(g):barrier.wait(5);g.migrate_text_schema(workers_quiescent=True)
        with ThreadPoolExecutor(2) as pool:list(pool.map(migrate,(self.g,other)))
        self.assertEqual(self.g.snapshot('photo').text,0)

    def test_external_trigger_index_and_table_refused_without_loss(self):
        for ddl in ('CREATE TABLE extension(x)', 'CREATE INDEX extension ON budget_jobs(status)', "CREATE TRIGGER extension AFTER INSERT ON budget_jobs BEGIN SELECT 1; END"):
            with self.subTest(ddl=ddl):
                with sqlite3.connect(self.path) as db:db.execute(ddl)
                before=dump(self.path);self.error('budget_migration_invalid',self.migrate);self.assertEqual(dump(self.path),before)
                with sqlite3.connect(self.path) as db:db.execute('DROP '+ddl.split()[1]+' extension')

    def test_corrupt_invariants_refuse_migration_atomically(self):
        mutations=("UPDATE budget_jobs SET profile_fingerprint='bad'", "UPDATE budget_jobs SET ceiling=1", "UPDATE budget_subrequests SET reserved_cost=1", "UPDATE budget_recovery SET capability='forged'", "UPDATE budget_jobs SET max_vision=0", "UPDATE budget_subrequests SET actual_cost=1 WHERE state='settled'", "UPDATE budget_subrequests SET receipt_id_digest=(SELECT receipt_id_digest FROM budget_subrequests WHERE job_id='photo' AND state='settled') WHERE state='settled'", "DELETE FROM budget_jobs WHERE job_id='photo'")
        for sql in mutations:
            with self.subTest(sql=sql):
                original=self.path.read_bytes()
                with sqlite3.connect(self.path) as db:db.execute(sql)
                before=dump(self.path);self.error('budget_migration_invalid',self.migrate);self.assertEqual(dump(self.path),before)
                self.path.write_bytes(original)

    def test_text_rejects_media_usage_and_kind_is_bound(self):
        for usage in (Usage(image_units=1),Usage(audio_milliseconds=1)):
            self.error('budget_configuration_invalid',lambda:SubrequestPlan('text',1,'b'*64,usage))
        self.assertNotEqual(plan('text').stable_id('job'),plan('vision').stable_id('job'))

    def test_text_recovery_and_receipt_uniqueness_across_kinds(self):
        self.migrate();self.g.start_job('mixed',profile=TEXT)
        r=self.g.reserve('mixed',plan(),persist_recovery=True)
        recovered=self.g.recover_for_reconciliation(r.subrequest_id)
        self.error('budget_receipt_unverified',lambda:self.g.reconcile_uncertain(recovered,'text-proof',Usage(1)))
        self.error('budget_receipt_conflict',lambda:self.g.reconcile_uncertain(recovered,'photo-receipt',Usage(1),verify_receipt=lambda *a:True))
        receipt=self.g.reconcile_uncertain(recovered,'text-proof',Usage(1),verify_receipt=lambda *a:True)
        with sqlite3.connect(self.path) as db:db.execute('DELETE FROM budget_recovery WHERE subrequest_id=?',(r.subrequest_id,))
        reopened=AIBudgetGuard(self.path,rates=RATES,profile=PHOTO)
        self.error('budget_receipt_unverified',lambda:reopened.reconcile_uncertain(r,'text-proof',Usage(1)))
        self.assertEqual(receipt,reopened.reconcile_uncertain(r,'text-proof',Usage(1),verify_receipt=lambda *a:True))
        self.error('budget_capability_invalid',lambda:reopened.reconcile_uncertain(replace(r,capability='forged'),'text-proof',Usage(1),verify_receipt=lambda *a:True))

    def test_text_and_vision_concurrent_receipt_claim_once(self):
        self.migrate();self.g.start_job('mixed',profile=TEXT)
        reservations=[self.g.reserve('mixed',plan(k)) for k in ('text','vision')]
        for r in reservations:self.g.begin_dispatch(r)
        other=AIBudgetGuard(self.path,rates=RATES,profile=PHOTO);barrier=Barrier(2)
        def settle(args):
            g,r=args;barrier.wait(5)
            try:g.settle(r,'race',Usage(1));return 'ok'
            except BudgetGuardError as e:return e.code
        with ThreadPoolExecutor(2) as pool:result=list(pool.map(settle,zip((self.g,other),reservations)))
        self.assertEqual(sorted(result),['budget_receipt_conflict','ok'])
        self.assertEqual(self.g.snapshot('mixed').unresolved,1)

    def test_total_limit_and_each_kind_limit_are_independent(self):
        self.migrate();profile=BudgetProfile('independent',50000,2,1,1,1)
        self.g.start_job('total',profile=profile)
        self.g.reserve('total',plan('text'))
        self.error('budget_call_limit_reached',lambda:self.g.reserve('total',plan('text',2)))
        self.g.reserve('total',plan('vision'))
        self.error('budget_call_limit_reached',lambda:self.g.reserve('total',plan('transcription')))
        self.assertEqual(self.g.snapshot('total').transcription,0)

    def test_invalid_text_profile_values(self):
        for value in (True,-1,4,'1'):
            self.error('budget_configuration_invalid',lambda:replace(TEXT,max_text=value))


if __name__=='__main__':unittest.main()
